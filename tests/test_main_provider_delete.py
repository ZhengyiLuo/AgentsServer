import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
import agent_server as s
import codex_side_question
import local_session_ownership


class MainProviderDeletion(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.projects = self.root / ".claude" / "projects"
        self.projects.mkdir(parents=True)
        self.stack.enter_context(patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.projects.parent)}))
        self.stack.enter_context(patch.object(s, "CLAUDE_PROJECTS_ROOT", self.projects))
        self.stack.enter_context(patch.object(s, "STATE_DIR", self.root / "state"))
        self.stack.enter_context(patch.object(s, "provider_history_delete_backends", return_value=["claude", "codex"]))
        self.stack.enter_context(patch.object(s, "local_history_import_guard", side_effect=nullcontext))
        self.foreign = self.stack.enter_context(patch.object(s, "other_local_instance_provider_keys", return_value=set()))
        self.stack.enter_context(patch.object(s.STORE, "sessions", {}))
        self.forks = self.stack.enter_context(patch.object(s.SIDE_QUESTIONS, "session_codex_forks", return_value={}))
        self.side_ids = self.stack.enter_context(patch.object(s.SIDE_QUESTIONS, "provider_thread_ids", return_value=set()))
        self.native = self.stack.enter_context(patch.object(codex_side_question, "delete_saved_codex_threads", new_callable=AsyncMock))

    def test_standalone_clone_owns_none_of_its_sources_provider_history(self):
        source = {"backend": "codex", "codex_thread_id": "current", "provider_session_id": "legacy",
                  "codex_rotated_threads": [{"thread_id": "rotated"}], "_retired_provider_history": {"codex": ["old"]}}
        isolated = s.standalone_provider_session(source)
        self.assertFalse(local_session_ownership.deletion_owner_keys(isolated, "codex"))
        self.assertEqual(local_session_ownership.deletion_owner_keys(source, "codex"),
                         {("codex", tid) for tid in ("current", "legacy", "old", "rotated")})

    def test_foreign_delete_protects_side_index_and_pending_claude_fork(self):
        foreign = local_session_ownership.Instance("other", self.root)
        registry = local_session_ownership.Registry(self.root)
        foreign.state.mkdir(parents=True)
        (foreign.state / "sessions.json").write_text(json.dumps({"child": {"backend": "claude", "fork_from": "borrowed"}}))
        with sqlite3.connect(foreign.state / "side_chats.sqlite3") as database:
            database.execute("CREATE TABLE provider_threads(thread TEXT PRIMARY KEY)")
            database.execute("INSERT INTO provider_threads VALUES ('side-fork')")
        with patch.object(registry, "instances", return_value=[foreign]):
            self.assertEqual(local_session_ownership.other_instance_provider_keys(self.root / "current", registry=registry), set())
            self.assertEqual(local_session_ownership.other_instance_provider_keys(self.root / "current", registry=registry, for_deletion=True),
                             {("codex", "side-fork"), ("claude", "borrowed")})

    async def test_pending_claude_fork_borrows_parent_until_native_session_created(self):
        child = {"backend": "claude", "fork_from": "parent", "session_id": "parent"}
        local_session_ownership.retain_provider_generation(child, "claude", "parent")
        self.assertFalse(local_session_ownership.deletion_owner_keys(child, "claude"))
        self.assertEqual(local_session_ownership.protected_provider_keys(child, "claude"), {("claude", "parent")})
        s.STORE.sessions["child"] = child
        with self.assertRaises(HTTPException) as failure:
            await s.remove_owned_provider_history("main", {("claude", "parent")})
        self.assertEqual(failure.exception.status_code, 409)
        child.update(session_id="owned", claude_session_id="owned")
        self.assertEqual(local_session_ownership.deletion_owner_keys(child, "claude"), {("claude", "owned")})

    async def test_parent_includes_current_parked_and_recorded_side_forks(self):
        session = {"backend": "codex", "session_id": "legacy", "codex_thread_id": "current",
                   "_retired_provider_history": {"codex": ["retired"]}}
        self.forks.return_value = {"side": "legacy"}
        self.side_ids.return_value = {"side", "elsewhere"}
        s.STORE.sessions.update(main=session, neighbor={"backend": "claude", "codex_thread_id": "neighbor"})
        await s.remove_owned_provider_history("main", local_session_ownership.deletion_owner_keys(session, "claude"))
        args, kwargs = self.native.await_args
        self.assertEqual(args, (["current", "legacy", "retired"], {"side": "legacy"}))
        self.assertEqual(kwargs["protected"], {"neighbor", "elsewhere"})

    async def test_foreign_binding_and_manually_attached_side_fork_are_protected(self):
        for binding in ("foreign", "side"):
            self.foreign.return_value = {("codex", "foreign")}
            self.side_ids.return_value = {"side"}
            with self.assertRaises(HTTPException) as failed:
                await s.remove_owned_provider_history("main", {("codex", binding)})
            self.assertEqual(failed.exception.status_code, 409)
        self.native.assert_not_awaited()

    async def test_provider_failure_and_unknown_parked_backend(self):
        self.native.side_effect = RuntimeError("Disconnected")
        with self.assertRaises(HTTPException) as failure:
            await s.remove_owned_provider_history("main", {("codex", "thread")})
        self.assertEqual(failure.exception.status_code, 502)
        with self.assertRaises(HTTPException) as unsupported:
            await s.remove_owned_provider_history("main", {("codex", "thread"), ("other", "another")})
        self.assertEqual(unsupported.exception.status_code, 409)
        self.native.assert_awaited_once()

    async def test_missing_and_locally_deleted_sessions_do_not_acknowledge_native_removal(self):
        with patch.object(s, "DELETED_SESSION_TOMBSTONES", {"missing"}):
            with self.assertRaises(HTTPException) as failure:
                await s._delete_session("missing", delete_native=True)
        self.assertEqual(failure.exception.status_code, 404)

    async def test_claude_native_deletion_handles_moved_cwd_and_subagents(self):
        chat, sibling = str(uuid.uuid4()), str(uuid.uuid4())
        project = self.projects / "previous-worktree"
        project.mkdir()
        for tid in [chat, sibling]:
            (project / (tid + ".jsonl")).write_text('{"type":"user"}\n')
            sub = project / tid / "subagents"
            sub.mkdir(parents=True)
            (sub / "agent-id.jsonl").write_text("sample")
        await s.remove_owned_provider_history("main", {("claude", chat)})
        self.assertFalse((project / (chat + ".jsonl")).exists())
        self.assertFalse((project / chat).exists())
        self.assertTrue((project / sibling / "subagents" / "agent-id.jsonl").exists())
        # Recover a partial earlier delete whose root transcript was removed.
        (project / chat / "subagents").mkdir(parents=True)
        await s.remove_owned_provider_history("main", {("claude", chat)})
        self.assertFalse((project / chat).exists())
        self.assertTrue((project / (sibling + ".jsonl")).is_file())

    async def test_separate_claude_import_directory_does_not_mask_native_session(self):
        tid = str(uuid.uuid4())
        transcript = self.projects / "native" / f"{tid}.jsonl"
        transcript.parent.mkdir()
        transcript.write_text('{"type":"user"}\n')
        with patch.object(s, "CLAUDE_PROJECTS_ROOT", self.root / "separate-imports"):
            await s.remove_owned_provider_history("main", {("claude", tid)})
        self.assertFalse(transcript.exists())

    async def test_separate_codex_import_directory_does_not_report_native_deletion(self):
        with patch.object(s, "CODEX_SESSIONS_ROOT", self.root / "imports"), patch.object(
            s, "runner_env", return_value={"CODEX_HOME": str(self.root / "cli"), "CODEX_SESSIONS_ROOT": str(self.root / "imports")}
        ), patch.object(s, "find_codex_history", return_value=self.root / "imports" / "history.jsonl"):
            with self.assertRaises(HTTPException) as rejected:
                await s.remove_owned_provider_history("main", {("codex", "target")})
        self.assertEqual(rejected.exception.status_code, 409)
        self.native.assert_not_awaited()

    async def test_ambiguous_claude_target_is_detected_before_touching_codex(self):
        tid = str(uuid.uuid4())
        for project in [self.projects / "one", self.projects / "two"]:
            project.mkdir()
            (project / (tid + ".jsonl")).touch()
        with self.assertRaises(HTTPException) as failure:
            await s.remove_owned_provider_history("main", {("claude", tid), ("codex", "root")})
        self.assertEqual(failure.exception.status_code, 502)
        self.native.assert_not_awaited()
        self.assertEqual(len(list(self.projects.glob("*/*.jsonl"))), 2)

    async def test_native_codex_checks_shared_archived_descendants_before_delete(self):
        client = AsyncMock()
        client.read_thread.return_value = {"id": "root"}
        client.list_descendant_threads.side_effect = [[], [{"id": "shared"}]]
        with patch.object(codex_side_question, "CodexAppServerClient", return_value=client):
            with self.assertRaises(s.side_questions.SideQuestionError) as rejected:
                await ORIGINAL_CODEX_DELETE(["root"], {}, executable="/test", env={}, protected={"shared"})
        self.assertEqual(rejected.exception.status_code, 409)
        client.delete_thread.assert_not_awaited()
        client.list_descendant_threads.assert_any_await("root", archived=True)

    async def test_owned_fork_chain_deleted_in_dependency_order(self):
        client = AsyncMock()
        ancestry = {"root": None, "parked": "root", "side": "parked"}
        client.read_thread.side_effect = lambda tid, **params: {"id": tid, "forkedFromId": ancestry[tid]}
        with patch.object(codex_side_question, "CodexAppServerClient", return_value=client):
            await ORIGINAL_CODEX_DELETE(["root", "parked"], {"side": "parked"}, executable="/test", env={})
        self.assertEqual([call.args[0] for call in client.delete_thread.await_args_list], ["side", "parked", "root"])

    async def test_unowned_dependent_fork_explains_provider_refusal(self):
        client = AsyncMock()
        client.read_thread.return_value = {"id": "root"}
        client.delete_thread.side_effect = codex_side_question.CodexAppServerRequestError("thread/delete", {
            "message": "cannot delete thread root: forked history still references it",
        })
        with patch.object(codex_side_question, "CodexAppServerClient", return_value=client):
            with self.assertRaises(s.side_questions.SideQuestionError) as rejected:
                await ORIGINAL_CODEX_DELETE(["root"], {}, executable="/test", env={})
        self.assertEqual(rejected.exception.status_code, 409)
        self.assertIn("dependent fork", str(rejected.exception))


ORIGINAL_CODEX_DELETE = codex_side_question.delete_saved_codex_threads
