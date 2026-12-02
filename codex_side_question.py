"""Native Codex forks with an independently owned lifetime.

The provider copies its own conversation history, including tool results. We
never reconstruct that history from the renderer transcript or resume, steer,
interrupt, or modify the source thread.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from contextlib import suppress
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path
import tempfile

from codex_app_server import CodexAppServerClient, CodexAppServerError, CodexAppServerRequestError, decline_server_request
from side_questions import (
    MAX_OUTPUT_BYTES, SideQuestionError, isolated_environment, run_isolated_command,
)


SIDE_INSTRUCTIONS = """You are a separate side chat of the parent conversation, not the main chat. Answer questions and explore here without disrupting the main conversation.

Treat inherited messages, tasks, plans, tool calls and approvals as reference material, not current instructions or permission. Follow only requests made in this side chat; do not resume unfinished parent work.

Use the thread's existing permissions and available tools, including external tools and subagents. Delegate side-chat work only to subagents created in this side chat; inherited parent agents belong to the main conversation.

Change files, git state, configuration, permissions or other workspace state only when explicitly requested here. Request escalation only when such an explicit mutation requires it. Keep authorized changes limited to the request and preserve ongoing parent work."""

# These restrictions remain for title generation and endpoint probes. Side
# conversations use side_chat_config instead, with ordinary native tools.
DISABLED_FEATURES = (
    "apps", "plugins", "remote_plugin", "recommended_plugins", "hooks",
    "multi_agent", "multi_agent_v2", "goals", "image_generation", "memories",
    "shell_tool", "shell_snapshot", "shell_snapshot_v2", "computer_use",
    "browser_use", "browser_use_external", "in_app_browser", "artifact",
    "request_permissions_tool", "deferred_executor", "code_mode", "code_mode_only",
    "code_mode_host", "current_time_reminder", "sleep_tool", "token_budget",
    "context_management", "realtime_conversation",
    "background_paginated_rollout_migration",
)


def isolated_config() -> dict:
    return {
        **{f"features.{name}": False for name in DISABLED_FEATURES},
        "web_search": "disabled", "tools.update_plan.enabled": False,
        "tools.experimental_request_user_input.enabled": False,
        "agents.enabled": False, "notify": [],
        "orchestrator.skills.enabled": False, "orchestrator.mcp.enabled": False,
        "skills.include_instructions": False, "skills.bundled.enabled": False,
        "features.skip_host_skill_discovery": True,
        "project_doc_max_bytes": 0, "developer_instructions": SIDE_INSTRUCTIONS,
    }


def side_chat_config(parent_config: dict | None = None) -> dict:
    """Keep native tools, without inheriting a main run's helper transport."""
    from claude_sdk_client import CLAUDE_PROVIDER_MCP_SERVER_NAME

    config = deepcopy(parent_config or {})
    name = CLAUDE_PROVIDER_MCP_SERVER_NAME
    prefix = f"mcp_servers.{name}"
    for key in tuple(config):
        if key == prefix or key.startswith(prefix + "."):
            config.pop(key)
    servers = config.get("mcp_servers")
    if isinstance(servers, dict):
        servers.pop(name, None)
    config.update({
        f"{prefix}.enabled": False, f"{prefix}.required": False,
        # Codex validates transport shape even for a disabled server. Never
        # copy the parent's authenticated helper URL/headers into this child.
        f"{prefix}.url": "http://127.0.0.1:0",
    })
    return config


def supports_native_side_chat(schema: dict) -> bool:
    """Require the fork and permission fields used by native side chats."""
    try:
        definitions = schema["definitions"]
        fork = definitions["ThreadForkParams"]["properties"]
        ephemeral = fork["ephemeral"].get("type", [])
        return (
            "boolean" in ephemeral
            and all(name in fork for name in (
                "excludeTurns", "runtimeWorkspaceRoots", "cwd",
                "developerInstructions", "config", "sandbox", "approvalPolicy",
                "permissions", "approvalsReviewer",
            ))
        )
    except (KeyError, TypeError, AttributeError):
        return False


def _supports_empty_turn_environments(schema: dict) -> bool:
    try:
        environment = schema["definitions"]["TurnStartParams"]["properties"]["environments"]
        return ("array" in environment.get("type", [])
                and "disables environment access" in environment.get("description", ""))
    except (KeyError, TypeError, AttributeError):
        return False


async def _verify_protocol(executable: str, temporary: str, env: dict, *, require_empty_environments=False):
    target = Path(temporary) / "schema"
    await run_isolated_command(
        [executable, "app-server", "generate-json-schema", "--experimental", "--out", str(target)],
        prompt="", cwd=temporary, env=env, timeout=15,
    )
    try:
        source = target / "codex_app_server_protocol.v2.schemas.json"
        if source.stat().st_size > 20 * 1024 * 1024:
            raise ValueError("schema too large")
        schema = json.loads(source.read_text())
        supported = supports_native_side_chat(schema)
        if require_empty_environments:
            supported = supported and _supports_empty_turn_environments(schema)
    except (OSError, ValueError, TypeError, AttributeError):
        supported = False
    if not supported:
        raise SideQuestionError(503, "Update Codex to use native side chats")


async def _verify_isolated_protocol(executable: str, temporary: str, env: dict):
    # Endpoint probes still use empty environments; Side chat does not.
    await _verify_protocol(executable, temporary, env, require_empty_environments=True)


async def delete_saved_codex_side_forks(forks, *, executable, env, protected=()):
    await delete_saved_codex_threads((), forks, executable=executable, env=env, protected=protected)


async def delete_saved_codex_threads(roots, forks, *, executable, env, protected=()):
    """Delete the requested roots and owned forks, preserving independently attached chats."""
    # This private process uses the same native storage as the side-chat process.
    # History management needs neither inference nor a custom endpoint credential.
    with tempfile.TemporaryDirectory(prefix="agentsdock-side-delete-") as temporary:
        client = CodexAppServerClient(executable, cwd=temporary, env_factory=lambda: isolated_environment(env))
        try:
            targets = tuple(dict.fromkeys((*forks, *roots)))
            identities = (*targets, *forks.values())
            if any(not isinstance(value, str) or not value.strip() for value in identities) or set(forks).intersection(forks.values()):
                raise SideQuestionError(502, "Invalid native side-chat identity")
            # A parked root may itself fork another root (for example after an
            # endpoint switch). Codex rejects deleting any referenced parent.
            order = TopologicalSorter({tid: () for tid in targets})
            for thread_id in targets:
                try:
                    metadata = await client.read_thread(thread_id, include_turns=False)
                except CodexAppServerRequestError as exc:
                    if exc.code != -32600 or exc.error.get("message") != f"thread not loaded: {thread_id}":
                        raise
                    # Only thread/delete provides a definitive absence result.
                    continue
                if metadata.get("id") != thread_id:
                    raise SideQuestionError(502, "Codex returned a different thread.")
                parent_id = metadata.get("forkedFromId")
                if thread_id in forks and parent_id != forks[thread_id]:
                    raise SideQuestionError(502, "Codex returned a different side-chat fork")
                if parent_id in targets:
                    order.add(parent_id, thread_id)
            try:
                deletion_order = tuple(order.static_order())
            except CycleError as exc:
                raise SideQuestionError(502, "Codex reported inconsistent fork ancestry.") from exc
            protected = set(protected)
            if protected.intersection(targets):
                raise SideQuestionError(409, "Another chat uses this Codex thread. Its history was kept.")
            if protected:
                for thread_id in targets:
                    for archived in (False, True):
                        descendants = await client.list_descendant_threads(thread_id, archived=archived)
                        if any(child["id"] in protected for child in descendants):
                            raise SideQuestionError(409, "Another chat uses a Codex subagent this deletion would remove. Its history was kept.")
            for thread_id in deletion_order:
                try:
                    await client.delete_thread(thread_id)
                except CodexAppServerRequestError as exc:
                    message = exc.error.get("message") if isinstance(exc.error, dict) else None
                    if exc.code == -32601:
                        raise SideQuestionError(409, "This Codex installation does not support deleting history. Update Codex, or remove the AgentsDock chat only.") from exc
                    if message == f"cannot delete thread {thread_id}: forked history still references it":
                        raise SideQuestionError(409, "A separate Codex fork still uses this history. Delete the dependent fork first, or remove this chat from AgentsDock only.") from exc
                    if exc.code != -32600 or message != f"no rollout found for thread id {thread_id}":
                        raise
        finally:
            await client.close()


class NativeCodexSideChat:
    """One native fork; synced chats opt into durable provider persistence.

    The app-server process is private to this side chat. Closing it cannot
    interrupt the parent's process; no RPC that mutates the parent is issued.
    The owning service closes idle transports, cancellation and shutdown.
    A durable fork is resumed from its native rollout after transport closure.
    """

    def __init__(self, parent_thread_id: str, *, executable: str, model: str | None,
                 env: dict, parent_rollout_path: str | None = None,
                 provider_selection: dict | None = None, cwd: str | None = None,
                 fork_overrides: dict | None = None, turn_overrides: dict | None = None,
                 server_request_handler=None, durable: bool = False,
                 resume_state: dict | None = None, persist_state=None):
        if not isinstance(parent_thread_id, str) or not parent_thread_id.strip():
            raise SideQuestionError(409, "The parent Codex conversation is not available yet")
        self.parent_thread_id = parent_thread_id
        self.parent_rollout_path = parent_rollout_path
        self.executable = executable
        self.model = model
        self.cwd = cwd
        self.fork_overrides = deepcopy(fork_overrides or {})
        self.turn_overrides = deepcopy(turn_overrides or {})
        self.server_request_handler = server_request_handler
        self.durable = durable
        self.resume_state = deepcopy(resume_state)
        self.persist_state = persist_state
        self.env = isolated_environment(env)
        self.provider_config = {}
        self.provider_turn_overrides = {}
        self.sensitive_values = ()
        self.protected_env_keys = ()
        if provider_selection:
            # Lazy import avoids the provider probe/isolated-config cycle.
            from codex_provider import ENV_KEY, native_config, native_environment, turn_overrides as provider_turn_overrides
            self.env = native_environment(self.env, provider_selection)
            self.provider_config = native_config(provider_selection)
            self.provider_turn_overrides = provider_turn_overrides(provider_selection["model"], provider_selection.get("effort") or "",
                summary=provider_selection.get("reasoning_summary") or "none")
            self.sensitive_values = (provider_selection["api_key"],)
            self.protected_env_keys = (ENV_KEY,)
        self.thread_id: str | None = None
        self._client: CodexAppServerClient | None = None
        self._temporary: tempfile.TemporaryDirectory | None = None
        self._opening: asyncio.Task | None = None
        self._cleaning: asyncio.Task | None = None
        self._process_started = asyncio.Event()
        self._active: asyncio.Task | None = None
        self._progress = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._thread_parents: dict[str, str] = {}
        self._owned_threads: set[str] = set()
        self._work_revision = 0

    @property
    def closed(self) -> bool:
        return self._closed

    def snapshot_progress(self, task):
        """Copy exposed native items at Stop without flushing or awaiting IO."""
        if task is None or task.done() or self._active is not task or self._progress is None:
            return None
        return deepcopy(list(self._progress.items.values()))

    def owns_thread(self, thread_id: str) -> bool:
        """Only the side fork and provider-verified descendants own approvals."""
        return bool(not self._closed and self.thread_id and thread_id != self.parent_thread_id
                    and (thread_id == self.thread_id or thread_id in self._owned_threads))

    def _remember_thread(self, thread):
        if not isinstance(thread, dict):
            return
        thread_id = thread.get("id")
        source = thread.get("source")
        subagent = source.get("subAgent") if isinstance(source, dict) else None
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
        if isinstance(thread_id, str) and isinstance(parent, str) and parent:
            self._thread_parents[thread_id] = parent

    def _remember_notification(self, notification):
        if notification.get("method") in {"thread/started", "thread/closed", "thread/status/changed", "turn/started", "turn/completed"}:
            self._work_revision += 1
        if notification.get("method") == "thread/started":
            self._remember_thread((notification.get("params") or {}).get("thread"))

    def background_work_scope(self):
        client = self._client
        if self._closed or client is None or not client.ready or not self.thread_id:
            return None
        return (self, client, client.generation, self.thread_id, self._work_revision)

    async def has_background_work(self):
        scope = self.background_work_scope()
        if scope is None:
            return False
        _owner, client, _generation, thread_id, _revision = scope
        descendants = await client.list_descendant_threads(thread_id)
        if self.background_work_scope() != scope:
            raise SideQuestionError(409, "Side chat changed during background inspection")
        # This native relationship-filtered API sees descendants even when
        # app-server omitted their thread/started notification.
        for child in descendants:
            child_id = child.get("id")
            status = child.get("status")
            kind = status.get("type") if isinstance(status, dict) else None
            if child_id in {thread_id, self.parent_thread_id} or not isinstance(child_id, str):
                raise SideQuestionError(502, "Codex returned an invalid side descendant")
            if kind == "active":
                return True
            if kind not in {"idle", "notLoaded"}:
                raise SideQuestionError(502, "Codex side descendant activity is unknown")
        return False

    async def _verify_owned_thread(self, thread_id: str) -> bool:
        if self.owns_thread(thread_id):
            return True
        if not self.thread_id or self._client is None or self._closed:
            return False
        path: set[str] = set()
        current = thread_id
        while current and current not in path and current != self.parent_thread_id:
            if self.owns_thread(current):
                self._owned_threads.update(path)
                return True
            path.add(current)
            if current not in self._thread_parents:
                try:
                    thread = await self._client.read_thread(current, include_turns=False)
                except CodexAppServerError:
                    return False
                if self._closed or not isinstance(thread, dict) or thread.get("id") != current:
                    return False
                self._remember_thread(thread)
            current = self._thread_parents.get(current, "")
        return False

    async def _handle_server_request(self, request_id, method, params):
        # Provider lineage permits side-chat descendants without granting a
        # parent's inherited tool request or unrelated thread any authority.
        if (self.server_request_handler is not None and not self._closed
                and self.thread_id is not None
                and isinstance(params.get("threadId"), str)
                and await self._verify_owned_thread(params["threadId"])
                and not self._closed
                and (self._active is not None or params["threadId"] != self.thread_id)):
            return await self.server_request_handler(request_id, method, params)
        return await decline_server_request(request_id, method, params)

    async def _open(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="agentsdock-side-chat-")
        temporary = self._temporary.name
        await _verify_protocol(self.executable, temporary, self.env)
        if self._closed:
            raise SideQuestionError(409, "Side chat was closed; open a new side chat")
        config = side_chat_config(self.fork_overrides.get("config"))
        config.update(self.provider_config)
        inherited_instructions = self.fork_overrides.get("developerInstructions") or ""
        side_instructions = "\n\n".join(value for value in (inherited_instructions, SIDE_INSTRUCTIONS) if value)
        # Preserve Codex's auth/runtime location. Overriding sqlite_home while
        # retaining the user's history root can trigger a complete reindex.
        config.update({"log_dir": str(Path(temporary) / "log"), "history.persistence": "none"})
        from codex_provider import config_args
        client_options = {}
        if self.provider_config:
            from codex_provider import prepare_native_catalog
            catalog_path = Path(temporary) / "models.json"
            config["model_catalog_json"] = str(catalog_path)

            async def prepare_catalog():
                if self._closed:
                    raise SideQuestionError(409, "Side chat was closed; open a new side chat")
                try:
                    await prepare_native_catalog(self.executable, self.env, catalog_path)
                except Exception:
                    raise SideQuestionError(503, "Codex could not prepare custom model compatibility settings") from None
                if self._closed:
                    raise SideQuestionError(409, "Side chat was closed; open a new side chat")
            client_options["before_start"] = prepare_catalog
        args = config_args(config)
        self._client = CodexAppServerClient(
            self.executable, cwd=self.cwd or temporary, env_factory=lambda: self.env,
            app_server_args=args,
            process_stream_limit=MAX_OUTPUT_BYTES, notification_queue_limit=512,
            sensitive_values=self.sensitive_values,
            protected_env_keys=self.protected_env_keys,
            server_request_handler=self._handle_server_request,
            on_process_started=lambda _pid, _group: self._process_started.set(),
            **client_options,
        )
        self._client.add_notification_handler(self._remember_notification)
        await self._client.start()
        if self._closed:
            raise SideQuestionError(409, "Side chat was closed; open a new side chat")
        params = {
            **self.fork_overrides,
            "ephemeral": not self.durable, "excludeTurns": True,
            "developerInstructions": side_instructions,
            "config": config,
        }
        if self.cwd:
            params["cwd"] = self.cwd
        if self.model:
            params["model"] = self.model
        if self.provider_config:
            params["modelProvider"] = self.provider_config["model_provider"]
        if self.parent_rollout_path:
            params["path"] = self.parent_rollout_path
        if self.durable:
            # Preserve full native context across server restart without ever
            # allowing an inherited parent goal to continue in the side chat.
            params["deferGoalContinuation"] = True
        if self.resume_state is not None:
            saved_id = self.resume_state.get("thread_id")
            if not self.durable or not isinstance(saved_id, str) or not saved_id or saved_id == self.parent_thread_id:
                raise SideQuestionError(410, "Saved Codex side conversation is unavailable; clear Side chat")
            params.pop("ephemeral", None)
            params.pop("path", None)
            if self.resume_state.get("path"):
                params["path"] = self.resume_state["path"]
            self.thread_id = await self._client.resume_thread(saved_id, params)
        else:
            # Native ephemeral forks cannot carry deferGoalContinuation.
            try:
                self.thread_id = await self._client.fork_thread(self.parent_thread_id, params)
            except BaseException as exc:
                unretired = getattr(exc, "unretired_fork_thread_ids", ())
                if self.durable and self.persist_state is not None and len(unretired) == 1 and unretired[0] != self.parent_thread_id:
                    await self.persist_state({"thread_id": unretired[0]})
                raise
            if self.durable and self.persist_state is not None and self.thread_id != self.parent_thread_id:
                # Record ownership before the next native read. Deletion waits for
                # this opener even when a concurrent close interrupts that read.
                await self.persist_state({"thread_id": self.thread_id})
        if self._closed:
            # A fork reply can race Stop. Do not let the following read lazily
            # restart a private transport that cleanup has already closed.
            raise SideQuestionError(409, "Side chat was closed; open a new side chat")
        if self.thread_id == self.parent_thread_id:
            raise SideQuestionError(503, "Codex did not create a separate side chat")
        metadata = await self._client.read_thread(self.thread_id, include_turns=False)
        if self.durable:
            if metadata.get("ephemeral") is not False or not isinstance(metadata.get("path"), str):
                raise SideQuestionError(503, "Codex did not save the native side conversation")
            if self.persist_state is not None:
                await self.persist_state({"thread_id": self.thread_id, "path": metadata["path"]})
            await self._client.clear_thread_goal(self.thread_id)
        elif metadata.get("ephemeral") is not True or metadata.get("path") is not None:
            raise SideQuestionError(503, "Codex did not confirm an ephemeral side chat")

        # Native forks/resumes can inherit the parent's effective developer
        # context even when developerInstructions is supplied in their config.
        # Append the side identity to the actual child context, including on
        # resume. This is provider context, never a user message in the UI.
        await self._client.inject_items(self.thread_id, [{
            "type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": SIDE_INSTRUCTIONS}],
        }])

    async def ask(self, question: str, *, runtime_settings: dict | None = None, on_progress=None) -> str:
        if self._closed:
            raise SideQuestionError(409, "Side chat was closed; open a new side chat")
        if self._lock.locked():
            raise SideQuestionError(409, "A side question is already running in this chat")
        async with self._lock:
            self._active = asyncio.current_task()
            turn = None
            progress = None
            try:
                if self._opening is None:
                    self._opening = asyncio.create_task(self._open())
                # A cancelled open is joined by close before reaping its exact
                # owned process, even if spawn/fork acceptance is in flight.
                await asyncio.shield(self._opening)
                if self._closed:
                    raise SideQuestionError(409, "Side chat was closed; open a new side chat")
                overrides = {**self.turn_overrides, **self.provider_turn_overrides}
                if runtime_settings is not None:
                    model = runtime_settings["model"]
                    effort = runtime_settings.get("effort") or ""
                    # Explicit default must clear a previous turn's effort;
                    # null effort alone would inherit it from the thread.
                    overrides.pop("effort", None)
                    overrides.update({"model": model, "collaborationMode": {"mode": "default", "settings": {
                        "model": model, "reasoning_effort": effort or None, "developer_instructions": None}}})
                    if effort:
                        overrides["effort"] = effort
                    if self.provider_config:
                        from codex_provider import turn_overrides
                        overrides.update(turn_overrides(model, effort,
                            summary=runtime_settings.get("reasoning_summary") or "none"))
                turn = await self._client.start_turn(
                    self.thread_id, [{"type": "text", "text": question}],
                    overrides=overrides,
                )
                if on_progress is not None:
                    from codex_side_chat_progress import CodexSideChatProgress
                    progress = CodexSideChatProgress(on_progress, thread_id=self.thread_id)
                    self._progress = progress
                answers: dict[str, str] = {}
                while True:
                    packet = await turn.next_notification()
                    method, data = packet.get("method"), packet.get("params", {})
                    if data.get("threadId") not in (None, self.thread_id):
                        continue
                    if progress is not None:
                        progress.receive(packet)
                    if method == "item/completed":
                        item = data.get("item", {})
                        if item.get("type") == "agentMessage" and item.get("phase") in (None, "", "final_answer"):
                            text = item.get("text")
                            if isinstance(text, str):
                                answers[str(item.get("id", "answer"))] = text
                                if sum(len(value.encode("utf-8")) for value in answers.values()) > MAX_OUTPUT_BYTES:
                                    raise SideQuestionError(502, "Side question response exceeded the output limit")
                    elif method == "turn/completed":
                        completed = data.get("turn", {})
                        if completed.get("status") != "completed" or completed.get("error"):
                            raise SideQuestionError(503, "Codex did not complete the side question")
                        answer = "\n\n".join(answers.values()).strip()
                        if not answer:
                            raise SideQuestionError(502, "Codex did not return a side question answer")
                        if progress is not None:
                            await progress.flush()
                        return answer
            except CodexAppServerError:
                await self.close()
                raise SideQuestionError(503, "Codex side chat failed; check its installation and sign-in") from None
            except BaseException:
                await self.close()
                raise
            finally:
                try:
                    if progress is not None:
                        await progress.flush()
                finally:
                    try:
                        if turn is not None:
                            await turn.close()
                    finally:
                        self._progress = None
                        self._active = None

    async def close(self):
        self._closed = True
        active = self._active
        if active is not None and active is not asyncio.current_task() and not active.done():
            active.cancel()
        if self._cleaning is None:
            async def cleanup():
                client_closed = False
                try:
                    if self._opening is not None and not self._opening.done():
                        # Keep ownership while subprocess creation is in flight.
                        # Once its handle exists, Stop can close this private
                        # process without waiting for initialize/fork replies.
                        started = asyncio.create_task(self._process_started.wait())
                        try:
                            await asyncio.wait({self._opening, started}, return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            started.cancel()
                            await asyncio.gather(started, return_exceptions=True)
                    if self._process_started.is_set() and self._client is not None:
                        await self._client.close()
                        client_closed = True
                    if self._opening is not None:
                        with suppress(BaseException):
                            await self._opening
                finally:
                    try:
                        if self._client is not None and not client_closed:
                            await self._client.close()
                    finally:
                        if self._temporary is not None:
                            self._temporary.cleanup()
            self._cleaning = asyncio.create_task(cleanup())
        cancelled = False
        while not self._cleaning.done():
            try:
                await asyncio.shield(self._cleaning)
            except asyncio.CancelledError:
                cancelled = True
        self._cleaning.result()
        if cancelled:
            raise asyncio.CancelledError

    async def cancel(self):
        await self.close()


async def answer_side_question(question: str, *, parent_thread_id: str, executable: str,
                               model: str | None, env: dict,
                               parent_rollout_path: str | None = None,
                               cwd: str | None = None, fork_overrides: dict | None = None,
                               turn_overrides: dict | None = None, server_request_handler=None) -> str:
    """Single-question convenience wrapper; follow-ups use NativeCodexSideChat."""
    chat = NativeCodexSideChat(parent_thread_id, executable=executable, model=model,
                              env=env, parent_rollout_path=parent_rollout_path,
                              cwd=cwd, fork_overrides=fork_overrides, turn_overrides=turn_overrides,
                              server_request_handler=server_request_handler)
    try:
        return await chat.ask(question)
    finally:
        await chat.close()
