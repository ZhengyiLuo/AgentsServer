"""Per-chat provider boundaries using production AST and owned synthetic state."""
from __future__ import annotations
import ast
import asyncio
from contextlib import suppress
import copy
import json
import re
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
from typing import Any, Literal
import unittest
from unittest.mock import AsyncMock, Mock
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
import codex_provider
import local_session_ownership
import session_unread
from tests import test_codex_subagent_config_isolated as config_fixture

SOURCE = (Path(__file__).resolve().parents[1] / "agent_server.py")
FUNCTIONS = {"preview_session_runtime_update", "session_backend_locked", "public_session", "title_runtime_key",
    "effective_opencode_permission_mode", "ensure_opencode_permission_mode_update_allowed",
    "session_subagent_limit_control", "validate_session_subagent_limit",
    "record_codex_subagent_limit_application", "broadcast_codex_subagent_limit", "codex_requested_subagent_limit", "codex_applied_subagent_limit",
    "apply_codex_provider_when_idle", "broadcast_codex_provider_changed", "create_session", "create_session_with_history", "update_session", "_update_session", "ensure_backend_update_allowed", "codex_runtime_settings", "_fork_session_locked"}
MODELS = {"CreateSessionRequest", "UpdateSessionRequest"}
tree = ast.parse(SOURCE.read_text())
nodes = []
for node in tree.body:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in FUNCTIONS:
        node.decorator_list = []
        nodes.append(node)
    elif isinstance(node, ast.ClassDef) and node.name in MODELS:
        nodes.append(node)
    elif isinstance(node, ast.ClassDef) and node.name == "SessionStore":
        node.body = [method for method in node.body if isinstance(method, ast.AsyncFunctionDef) and method.name in {"create", "update"}]
        nodes.append(node)
assert {node.name for node in nodes} == FUNCTIONS | MODELS | {"SessionStore"}
CODE = compile(ast.fix_missing_locations(ast.Module(body=[ast.ImportFrom(module="__future__",
    names=[ast.alias(name="annotations")], level=0), *nodes], type_ignores=[])), str(SOURCE), "exec")


def make_namespace(root: Path):
    """Reusable native UI fixture: real routes/store methods, synthetic helpers."""
    locks = {}
    registry = local_session_ownership.Registry(root)
    ns = {"Any": Any, "Literal": Literal, "BaseModel": BaseModel, "Field": Field,
        "HISTORY_MAINTENANCE_STATE": {}, "native_history_root": lambda session, backend: root,
        "session_unread": session_unread, "NON_JOB_AGENT_RECOVERY_PENDING": set(),
        "cancel_generated_session_title": Mock(),
        "local_session_ownership": local_session_ownership,
        "local_history_import_guard": lambda: local_session_ownership.history_import_lock(registry=registry),
        "other_local_instance_provider_keys": lambda: local_session_ownership.other_instance_provider_keys(root, registry=registry),
        "read_native_session_title": Mock(return_value=None),
        "Path": Path, "asyncio": asyncio, "suppress": suppress, "uuid": uuid, "json": json, "re": re,
        "RUNTIME_DIAGNOSTICS": {"claude": {"version": "2.1.277"}},
        "RUNTIME_DIAGNOSTICS_LOCK": threading.RLock(),
        "SERVER_INSTANCE_ID": "owned-server-instance",
        "existing_codex_app_server_manager": lambda session: None,
        "SERVER_MAINTENANCE_SESSIONS": set(), "SIDE_QUESTIONS": SimpleNamespace(active_session_ids=lambda: set()),
        "codex_session_has_live_subagents": Mock(return_value=False), "CODEX_GOAL_SYNC_GENERATIONS": {},
        "release_idle_codex_manager_session": AsyncMock(return_value=True), "release_codex_provider_writers": AsyncMock(),
        "prepare_codex_provider_context": AsyncMock(return_value=True),
        "CODEX_SUBAGENT_INDEX_LOCK": threading.RLock(), "CODEX_SUBAGENT_STATE": {}, "CODEX_NATIVE_ACTION_TASKS": {}, "codex_normal_model_provider": lambda: "openai",
        "schedule_codex_subagent_limit_application": Mock(), "broadcast_provider_runtime_changed": AsyncMock(),
        "HTTPException": HTTPException, "codex_provider": codex_provider,
        "MAX_SESSION_SYSTEM_PROMPT_CHARS": 10000, "DEFAULT_BACKEND": "codex",
        "BACKEND_CODEX": "codex", "BACKEND_CLAUDE": "claude", "BACKEND_CURSOR": "cursor",
        "BACKEND_OPENCODE": "opencode", "BACKEND_GEMINI": "gemini",
        "VALID_BACKENDS": {"codex", "claude", "cursor", "opencode"}, "DEFAULT_CWD": str(root),
        "CODEX_TRANSPORT": "app-server", "CODEX_TRANSPORT_EXEC": "exec",
        "CODEX_PROVIDER_STORE": codex_provider.ProviderStore(root / "providers"),
        "normalize_runtime_effort_for_model": lambda backend, model, effort, **kwargs: effort,
        "normalize_runtime_effort": lambda backend, effort, **kwargs: effort,
        "ensure_codex_thread_not_pending_fork_cleanup": lambda value: None,
        "ensure_dirs": lambda session: None, "now_iso": lambda: "2026-09-18T00:00:00Z",
        "clean_session_system_prompt": lambda value: value, "append_event": AsyncMock(),
        "CLAUDE_DEFAULT_PERMISSION_MODE": "default", "CLAUDE_PERMISSION_MODES": {"default"},
        "CURSOR_DEFAULT_PERMISSION_MODE": "default", "CURSOR_PERMISSION_MODES": ["default"],
        "OPENCODE_DEFAULT_PERMISSION_MODE": "default", "OPENCODE_PERMISSION_MODES": ["default", "full_access", "plan"],
        "CODEX_DEFAULT_APPROVAL_POLICY": "never", "CODEX_APPROVAL_POLICIES": {"never"},
        "CODEX_DEFAULT_SANDBOX_MODE": "read-only", "CODEX_SANDBOX_MODES": {"read-only"},
        "CODEX_DEFAULT_PERMISSION_PROFILE": None, "CODEX_DEFAULT_APPROVALS_REVIEWER": "user",
        "CODEX_APPROVAL_REVIEWERS": {"user"}, "PROVIDER_JOBS_ACCESS_DEFAULT": "full",
        "PROVIDER_JOBS_ACCESS_MODE_SET": {"full", "read_only", "blocked"},
        "session_section_key": lambda session: ("folder", session.get("folder", "General")),
        "emergency_summary": lambda session: (None, 0), "effective_provider_jobs_access": lambda session: "full",
        "CLAUDE_STOP_FENCE_SESSIONS": set(), "codex_goal_time_budget_is_exhausted": lambda session: False,
        "HISTORY_SEARCH_DIRTY": set(), "logger": Mock(), "concise_error_message": lambda value: "safe fixture error",
        "session_provider_id": lambda session: session.get("session_id"), "import_session_history": AsyncMock(),
        "ensure_session_not_initializing": lambda session: None,
        "SESSION_LIFECYCLE_UPDATE_FIELDS": {"backend", "codex_provider", "model", "effort", "archived"},
        "session_lifecycle_lock": lambda session: locks.setdefault(session, asyncio.Lock()),
        "ensure_claude_permission_mode_update_allowed": AsyncMock(),
        "ACTIVE_LOCK": asyncio.Lock(), "ACTIVE": {}, "BUSY_SESSIONS": set(), "SESSION_TURN_TASKS": {},
        "session_codex_thread_id": lambda session: session.get("codex_thread_id") or session.get("session_id") or "",
        "codex_user_config_defaults": lambda: ("normal-model", "high", "fast"),
        "CODEX_DEFAULT_MODEL": "normal-model", "CODEX_DEFAULT_EFFORT": "high",
        "clamp_codex_runtime_effort": lambda model, effort: effort,
        "codex_available_model": lambda model: model,
        "codex_default_service_tier": lambda model: "fast",
        "CODEX_SETTINGS_FILE": root / "codex-settings.json", "CODEX_NONINTERACTIVE_APPROVAL_POLICY": "never",
        "CODEX_PROVIDER_MCP_NAME": "fixture", "codex_provider_mcp_config": lambda: {},
        "codex_app_server_service_tier": lambda value: value,
        "codex_thread_instructions": lambda *args: "synthetic instructions", "codex_goals_cli_args": lambda: [],
        "CODEX_BIN": "unused-codex"}
    exec(config_fixture.code, ns)
    exec(CODE, ns)
    for name in MODELS:
        ns[name].model_rebuild(_types_namespace=ns)
    for name, model in (("create_session", "CreateSessionRequest"), ("update_session", "UpdateSessionRequest")):
        ns[name].__annotations__["req"] = ns[model]
    store = ns["SessionStore"]()
    store.sessions = {}
    store._lock = asyncio.Lock()
    store.top_order_for_section = lambda *args, **kwargs: 1000
    async def save(**kwargs):
        (root / "sessions.json").write_text(json.dumps(store.sessions))
    store.save = AsyncMock(side_effect=save)
    async def persist_restored_state(**kwargs):
        await save()
    store.persist_restored_state = AsyncMock(side_effect=persist_restored_state)
    ns["STORE"] = store
    return ns


class PerChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="provider-sessions-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ns = make_namespace(self.root)
        self.selection = {"base_url": "https://gateway.example.invalid/v1", "model": "openai/openai/gpt-6-astra", "api_key": "synthetic-key"}
        self.ns["CODEX_PROVIDER_STORE"].save(self.selection)

    async def create(self, **kwargs):
        return (await self.ns["create_session"](self.ns["CreateSessionRequest"](**kwargs)))["session"]

    def advertise_efforts(self, model, *efforts):
        self.ns["CODEX_PROVIDER_STORE"].cache_catalog(self.selection, {
            "models": [{"value": model, "label": model}],
            "model_capabilities": {model: {"reasoning_efforts": list(efforts)}}})

    async def test_creates_persists_and_exposes_both_providers_without_replacing_normal_model(self):
        normal = await self.create(backend="codex", model="ordinary-model")
        custom = await self.create(backend="codex", codex_provider="custom")
        self.assertEqual(normal["codex_provider"], "default")
        self.assertEqual(normal["model"], "ordinary-model")
        self.assertEqual(custom["codex_provider"], "custom")
        self.assertEqual(custom["model"], self.selection["model"])
        persisted = json.loads((self.root / "sessions.json").read_text())
        self.assertEqual(persisted[custom["id"]]["codex_provider"], "custom")
        self.assertEqual(self.ns["public_session"](persisted[custom["id"]], summary=True)["codex_provider"], "custom")

    async def test_resume_uses_isolated_ownership_guard_and_releases_it_after_rejection(self):
        peer = local_session_ownership.Instance("peer", self.root)
        peer.config.mkdir(parents=True)
        (peer.config / "env").write_text("")
        peer.state.mkdir(parents=True)
        (peer.state / "sessions.json").write_text(json.dumps({
            "peer-chat": {"backend": "codex", "codex_thread_id": "owned-thread"},
        }))
        with self.assertRaises(HTTPException) as caught:
            await self.create(codex_thread_id="owned-thread", import_history=False)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.ns["STORE"].sessions, {})
        self.ns["STORE"].save.assert_not_awaited()
        resumed = await self.create(codex_thread_id="available-thread", import_history=False)
        self.assertEqual(resumed["codex_thread_id"], "available-thread")
        self.ns["read_native_session_title"].assert_called_once()
        self.ns["import_session_history"].assert_not_awaited()

    async def test_changes_provider_preserve_started_chat_and_reset_implicit_model(self):
        normal = await self.create(model="normal-model", effort="high")
        request = self.ns["UpdateSessionRequest"](codex_provider="custom")
        custom = (await self.ns["update_session"](normal["id"], request))["session"]
        self.assertEqual(custom["model"], self.selection["model"])
        self.assertIsNone(custom["effort"])
        switched = (await self.ns["update_session"](normal["id"], self.ns["UpdateSessionRequest"](codex_provider="default")))["session"]
        self.assertEqual(switched["codex_provider"], "default")
        self.assertIsNone(switched["model"])
        await self.ns["update_session"](normal["id"], request)
        self.ns["STORE"].sessions[normal["id"]]["backend_locked"] = True
        await self.ns["update_session"](normal["id"], self.ns["UpdateSessionRequest"](codex_provider="default"))
        self.assertEqual(self.ns["STORE"].sessions[normal["id"]]["codex_provider"], "default")

    async def test_explicit_route_and_model_edit_on_existing_connection_retains_live_owner(self):
        for provider in ("default", "custom"):
            with self.subTest(provider=provider):
                session = await self.ns["STORE"].create(self.ns["CreateSessionRequest"](codex_provider=provider))
                sid = session["id"]
                if provider == "default":
                    session.pop("codex_provider")  # Before explicit per-chat providers.
                self.ns["BUSY_SESSIONS"].add(sid)
                request = self.ns["UpdateSessionRequest"](codex_provider=provider, model="next-model")
                for _ in range(2):
                    public = (await self.ns["update_session"](sid, request))["session"]
                    self.assertEqual(public["model"], "next-model")
                    self.assertFalse(public["codex_provider_control"]["pending"])
                self.assertNotIn("_codex_provider_pending", session)
                self.assertNotIn("_codex_provider_switched", session)
                self.ns["release_idle_codex_manager_session"].assert_not_awaited()
                self.ns["prepare_codex_provider_context"].assert_not_awaited()

    async def test_active_first_turn_reservation_fences_provider_change_before_native_id(self):
        normal = await self.create()
        self.ns["BUSY_SESSIONS"].add(normal["id"])
        result = await self.ns["update_session"](normal["id"], self.ns["UpdateSessionRequest"](codex_provider="custom"))
        self.assertEqual(result["session"]["codex_provider"], "default")
        self.assertEqual(result["session"]["codex_provider_control"]["requested_provider"], "custom")
        self.assertTrue(result["session"]["codex_provider_control"]["pending"])

    async def test_live_children_keep_active_runtime_while_pending_custom_choices_are_visible(self):
        self.advertise_efforts(self.selection["model"], "low", "high")
        created = await self.create(model="normal-model", effort="high")
        sid = created["id"]
        session = self.ns["STORE"].sessions[sid]
        session.update(codex_thread_id="native-parent", session_id="native-parent")
        self.ns["CODEX_PROVIDER_STORE"].record_thread("native-parent", None)
        self.ns["codex_session_has_live_subagents"].return_value = True
        await self.ns["update_session"](sid, self.ns["UpdateSessionRequest"](codex_provider="custom"))
        result = (await self.ns["update_session"](sid, self.ns["UpdateSessionRequest"](effort="low")))["session"]
        self.assertEqual((result["codex_provider"], result["model"], result["effort"]),
                         ("default", "normal-model", "high"))
        control = result["codex_provider_control"]
        self.assertTrue(control["pending"])
        self.assertEqual((control["requested_provider"], control["requested_model"], control["requested_effort"]),
                         ("custom", self.selection["model"], "low"))
        requested_catalog = control["requested_catalog"]
        self.assertEqual(requested_catalog["base_url"], self.selection["base_url"])
        self.assertEqual([item["value"] for item in requested_catalog["model_efforts"][self.selection["model"]]], ["low", "high"])
        self.assertNotIn("api_key", json.dumps(result))
        self.assertNotIn("synthetic-key", json.dumps(result))
        summary = self.ns["public_session"](session, summary=True)["codex_provider_control"]
        self.assertEqual(summary["requested_effort"], "low")
        self.assertNotIn("models", summary["requested_catalog"])
        self.assertNotIn("model_efforts", summary["requested_catalog"])
        self.assertEqual(session["codex_thread_id"], "native-parent")
        self.ns["release_idle_codex_manager_session"].assert_not_awaited()
        self.ns["release_codex_provider_writers"].assert_not_awaited()
        self.ns["CODEX_PROVIDER_STORE"].require_thread("native-parent", None)
        persisted = json.loads((self.root / "sessions.json").read_text())[sid]
        self.assertEqual(persisted["_codex_provider_pending"]["effort"], "low")

    async def test_pending_normal_model_and_nullable_defaults_preserve_live_custom_owner(self):
        created = await self.create(codex_provider="custom")
        sid = created["id"]
        session = self.ns["STORE"].sessions[sid]
        session.update(codex_thread_id="native-custom-parent", session_id="native-custom-parent")
        selected = self.ns["CODEX_PROVIDER_STORE"].for_session(session)
        self.ns["CODEX_PROVIDER_STORE"].record_thread("native-custom-parent", selected)
        self.ns["codex_session_has_live_subagents"].return_value = True
        await self.ns["update_session"](sid, self.ns["UpdateSessionRequest"](codex_provider="default"))
        chosen = (await self.ns["update_session"](sid, self.ns["UpdateSessionRequest"](model="chosen-normal-model", effort="low")))["session"]
        control = chosen["codex_provider_control"]
        self.assertEqual((control["requested_provider"], control["requested_model"], control["requested_effort"]),
                         ("default", "chosen-normal-model", "low"))
        self.assertIsNone(control["requested_catalog"])
        reset = (await self.ns["update_session"](sid, self.ns["UpdateSessionRequest"](model=None, effort=None)))["session"]
        self.assertIsNone(reset["codex_provider_control"]["requested_model"])
        self.assertIsNone(reset["codex_provider_control"]["requested_effort"])
        self.assertEqual(reset["codex_provider"], "custom")
        self.assertEqual(reset["model"], self.selection["model"])
        self.assertEqual(session["codex_thread_id"], "native-custom-parent")
        self.ns["CODEX_PROVIDER_STORE"].require_thread("native-custom-parent", selected)
        self.ns["release_idle_codex_manager_session"].assert_not_awaited()
        self.ns["release_codex_provider_writers"].assert_not_awaited()
        self.ns["codex_session_has_live_subagents"].return_value = False
        self.assertTrue(await self.ns["apply_codex_provider_when_idle"](sid))
        final = self.ns["public_session"](session)
        self.assertFalse(final["codex_provider_control"]["pending"])
        self.assertEqual(final["codex_provider"], "default")
        self.assertIsNone(final["model"])
        self.assertIsNone(final["effort"])
        self.ns["CODEX_PROVIDER_STORE"].require_thread("native-custom-parent", None)

    async def test_model_provider_params_and_history_binding_are_session_specific(self):
        normal = self.ns["STORE"].sessions[(await self.create())["id"]]
        custom = self.ns["STORE"].sessions[(await self.create(codex_provider="custom"))["id"]]
        normal_params = self.ns["codex_thread_params"](normal, str(self.root))
        custom_params = self.ns["codex_thread_params"](custom, str(self.root))
        self.assertNotIn("modelProvider", normal_params)
        self.assertEqual(normal_params["model"], "normal-model")
        self.assertEqual(custom_params["modelProvider"], codex_provider.PROVIDER_ID)
        self.assertEqual(custom_params["model"], self.selection["model"])
        self.assertEqual(custom_params["config"]["model_reasoning_summary"], "none")
        self.assertNotIn("model_reasoning_summary", normal_params["config"])
        store = self.ns["CODEX_PROVIDER_STORE"]
        store.cache_model_capability(store.for_session(custom, include_key=True), {"reasoning_summary_supported": True})
        self.assertEqual(self.ns["codex_thread_params"](custom, str(self.root))["config"]["model_reasoning_summary"], "auto")
        store.record_thread("custom-thread", self.selection)
        custom["codex_thread_id"] = "custom-thread"
        self.ns["codex_runtime_settings"](custom)
        with self.assertRaises(HTTPException):
            self.ns["codex_runtime_settings"]({**custom, "codex_provider": "default"})
        normal["codex_thread_id"] = "normal-thread"
        self.ns["codex_runtime_settings"](normal)
        with self.assertRaises(HTTPException):
            self.ns["codex_runtime_settings"]({**normal, "codex_provider": "custom", "model": self.selection["model"]})

    async def test_custom_unavailable_wrong_backend_and_invalid_model_fail_without_state(self):
        for kwargs in [{"backend": "claude", "codex_provider": "custom"},
                {"codex_provider": "custom", "model": "invalid model"}]:
            with self.assertRaises(HTTPException):
                await self.create(**kwargs)
        self.ns["CODEX_PROVIDER_STORE"].reset()
        with self.assertRaises(HTTPException):
            await self.create(codex_provider="custom")
        self.assertEqual(self.ns["STORE"].sessions, {})
        self.assertEqual((await self.create())["codex_provider"], "default")

    async def test_custom_effort_is_independent_of_the_normal_account_default_model(self):
        self.ns["normalize_runtime_effort_for_model"] = Mock(side_effect=AssertionError("normal account model limits must not apply"))
        self.advertise_efforts("gateway/custom", "ultra")
        custom = await self.create(codex_provider="custom", model="gateway/custom", effort="ultra")
        self.assertEqual((custom["model"], custom["effort"]), ("gateway/custom", "ultra"))

    async def test_custom_unknown_model_clears_stale_high_while_normal_keeps_its_default(self):
        normal = self.ns["STORE"].sessions[(await self.create())["id"]]
        custom = self.ns["STORE"].sessions[(await self.create(codex_provider="custom", model="unknown/model", effort="high"))["id"]]
        self.assertIsNone(custom["effort"])
        custom["effort"] = "high"  # A saved chat from the previous universal High catalog.
        self.assertEqual(self.ns["codex_runtime_settings"](custom), ("unknown/model", "", ""))
        changed = await self.ns["update_session"](custom["id"], self.ns["UpdateSessionRequest"](model="another/unknown"))
        self.assertIsNone(changed["session"]["effort"])
        self.assertIsNone(json.loads((self.root / "sessions.json").read_text())[custom["id"]]["effort"])
        self.assertEqual(self.ns["codex_runtime_settings"](normal), ("normal-model", "high", "fast"))

    def test_registration_isolates_custom_auth_and_leaves_caller_environment_unchanged(self):
        args = codex_provider.registration_args(self.selection)
        self.assertFalse(any(value.startswith(("model=", "model_provider=")) for value in args))
        self.assertNotIn(self.selection["api_key"], str(args))
        original = {"OPENAI_API_KEY": "normal-key", "CODEX_API_KEY": "normal-codex-key"}
        env = codex_provider.registration_environment(original, self.selection)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CODEX_API_KEY", env)
        self.assertEqual(original["OPENAI_API_KEY"], "normal-key")
        self.assertEqual(env[codex_provider.ENV_KEY], self.selection["api_key"])

    async def test_provider_update_save_failure_restores_prior_routing(self):
        normal = await self.create(model="normal-model")
        self.ns["STORE"].save.side_effect = OSError("synthetic disk failure")
        self.ns["STORE"].persist_restored_state = AsyncMock()
        with self.assertRaises(OSError):
            await self.ns["STORE"].update(normal["id"], {"codex_provider": "custom"})
        current = self.ns["STORE"].sessions[normal["id"]]
        self.assertEqual(current["codex_provider"], "default")
        self.assertEqual(current["model"], "normal-model")
        self.ns["STORE"].persist_restored_state.assert_awaited_once_with(durable=True)

    async def test_changed_endpoint_preserves_existing_chat_revision_and_model_controls(self):
        self.advertise_efforts("new/custom-model", "ultra")
        custom = await self.create(codex_provider="custom")
        self.ns["CODEX_PROVIDER_STORE"].save({**self.selection, "base_url": "https://other.example.invalid/v1"})
        current = self.ns["STORE"].sessions[custom["id"]]
        current["backend_locked"] = True
        self.assertIsNone(current["codex_thread_id"])
        self.assertEqual(self.ns["codex_runtime_settings"](current), (self.selection["model"], "", ""))
        self.assertEqual(self.ns["CODEX_PROVIDER_STORE"].for_session(current)["base_url"], self.selection["base_url"])
        changed = (await self.ns["update_session"](custom["id"], self.ns["UpdateSessionRequest"](model="new/custom-model", effort="ultra")))["session"]
        self.assertEqual((changed["model"], changed["effort"]), ("new/custom-model", "ultra"))
        self.assertEqual(self.ns["codex_runtime_settings"](current), ("new/custom-model", "ultra", ""))
        self.assertEqual(len(self.ns["STORE"].sessions), 1)
        self.assertNotIn("codex_provider_binding", custom)
        self.assertNotIn("codex_provider_revision", custom)

    async def test_internal_fork_cannot_resurrect_parent_provider_after_reset(self):
        self.advertise_efforts("parent-model", "ultra")
        parent = await self.create(codex_provider="custom", model="parent-model", effort="ultra")
        source = self.ns["STORE"].sessions[parent["id"]]
        original_revision = source["codex_provider_revision"]
        self.ns["CODEX_PROVIDER_STORE"].reset()
        public = self.ns["public_session"](source, summary=True)
        self.assertFalse(public["codex_provider_catalog"]["available"])
        self.assertNotIn(self.selection["api_key"], json.dumps(public))
        with self.assertRaisesRegex(HTTPException, "disconnected"):
            await self.ns["STORE"].create(self.ns["CreateSessionRequest"](
                codex_provider="custom", model="parent-model", effort="ultra"),
                parent_id=parent["id"], initializing_fork=True)
        self.assertEqual(source["codex_provider_revision"], original_revision)

    def test_custom_native_results_do_not_change_default_diagnostic_or_fall_back_to_exec(self):
        runner = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_codex_app_server")

        def diagnostic_guard(call_name):
            # Select the immediate guard by its call, not the shape of its
            # predicate: provider and login-generation checks compose here.
            candidates = [node for node in ast.walk(runner) if isinstance(node, ast.If)
                and any(isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
                    and isinstance(statement.value.func, ast.Name) and statement.value.func.id == call_name
                    for statement in node.body)]
            self.assertEqual(len(candidates), 1, call_name)
            return candidates[0]

        failure = diagnostic_guard("record_runtime_failure")
        success = diagnostic_guard("record_runtime_success")
        fallback = next(node for node in ast.walk(runner) if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "can_fallback" for target in node.targets))
        codes = {name: compile(ast.fix_missing_locations(ast.Module(body=[copy.deepcopy(node)], type_ignores=[])), str(SOURCE), "exec")
            for name, node in (("failure", failure), ("success", success), ("fallback", fallback))}
        for provider in ("default", "custom"):
            for login_state in ("unmarked", "current", "superseded"):
                manager = SimpleNamespace()
                if login_state != "unmarked":
                    manager._agentsdock_login_superseded = login_state == "superseded"
                for stopped in (False, True):
                    for outcome in ("failure", "success"):
                        with self.subTest(provider=provider, login_state=login_state, stopped=stopped, outcome=outcome):
                            ns = {"sess": {"codex_provider": provider}, "codex_provider": codex_provider, "BACKEND_CODEX": "codex",
                                "manager": manager, "terminal_error": "synthetic", "stopped": stopped,
                                "record_runtime_failure": Mock(), "record_runtime_success": Mock()}
                            exec(codes[outcome], ns)
                            may_record = provider == "default" and login_state != "superseded"
                            if outcome == "failure" and may_record:
                                ns["record_runtime_failure"].assert_called_once_with("codex", "synthetic")
                            else:
                                ns["record_runtime_failure"].assert_not_called()
                            if outcome == "success" and may_record and not stopped:
                                ns["record_runtime_success"].assert_called_once_with("codex")
                            else:
                                ns["record_runtime_success"].assert_not_called()

            # Exec fallback is a separate boundary: only ordinary-provider
            # requests known not to have been accepted may be replayed.
            cases = (({}, True), ({"allow_exec_fallback": False}, False),
                ({"provider_command": "synthetic-command"}, False), ({"stop_requested": True}, False),
                ({"turn_start_attempted": True, "safe_pre_accept_failure": True}, True),
                ({"turn_start_attempted": True, "safe_pre_accept_failure": False}, False))
            for overrides, safe in cases:
                with self.subTest(provider=provider, fallback=overrides):
                    ns = {"sess": {"codex_provider": provider}, "codex_provider": codex_provider,
                        "codex_native_archive_rejection": lambda exc, thread_id: False,
                        "session_provider_id": lambda session: "thread", "exc": RuntimeError("fixture"),
                        "allow_exec_fallback": True, "provider_command": None, "stop_requested": False,
                        "turn_start_attempted": False, "safe_pre_accept_failure": True, **overrides}
                    exec(codes["fallback"], ns)
                    self.assertEqual(ns["can_fallback"], provider == "default" and safe)
