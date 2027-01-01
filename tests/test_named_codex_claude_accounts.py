"""Named account bindings at the provider process, history and endpoint boundaries."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

import agent_server as server
from codex_provider import ProviderStore
from provider_accounts import AccountStore
from provider_account_runtime import account_runtime_env


class NamedRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.accounts = AccountStore(self.root / "accounts")
        self.custom = ProviderStore(self.root / "default", account_home=self.accounts.home_for_session)
        for name, value in {
            "PROVIDER_ACCOUNTS": self.accounts, "CODEX_PROVIDER_STORE": self.custom,
            "CODEX_APP_SERVER_MANAGER": None, "CODEX_CUSTOM_APP_SERVER_MANAGERS": {},
            "CODEX_SESSION_APP_SERVER_MANAGERS": {}, "CODEX_RETIRED_APP_SERVER_MANAGERS": [],
            "refresh_codex_app_server_binary": AsyncMock(), "refresh_codex_app_server_login": AsyncMock(),
            "ensure_provider_manager_factory_admission": Mock(), "schedule_codex_manager_drain": Mock(),
        }.items():
            self.enterContext(patch.object(server, name, value))

    def profile(self, backend, name, mode="native"):
        record = self.accounts.create(backend, name, mode)
        return {"id": "chat-" + name, "backend": backend, "provider_account_id": record["id"],
                "codex_provider": "custom" if backend == "codex" and mode == "custom" else "default"}

    async def test_concurrent_codex_managers_and_orphan_recovery(self):
        a, b = (self.profile("codex", name) for name in ("work", "personal"))
        self.enterContext(patch.dict(os.environ, {"CODEX_ACCESS_TOKEN": "host-fixture", "OPENAI_BASE_URL": "https://fixture.invalid"}))
        managers = await asyncio.gather(server.codex_app_server_manager(a), server.codex_app_server_manager(b))
        self.assertIsNot(managers[0], managers[1])
        for session, manager in zip((a, b), managers):
            env = manager.client.env_factory()
            self.assertEqual(Path(env["CODEX_HOME"]), self.accounts.home_for_session(session) / ".codex")
            self.assertNotIn("CODEX_ACCESS_TOKEN", env)
            self.assertNotIn("OPENAI_BASE_URL", env)
            self.assertIs(server.existing_codex_app_server_manager(session), manager)
        self.custom.scoped(a).record_thread("detached-thread", None)
        self.assertEqual(server.codex_thread_account_scope("detached-thread")["provider_account_id"], a["provider_account_id"])
        with self.assertRaises(HTTPException):
            self.custom.scoped(b).require_thread("detached-thread", None)
        self.assertIsNone(server.CODEX_APP_SERVER_MANAGER)

    async def test_removed_account_disposes_only_its_process_and_fences_waiting_admission(self):
        a, b = (self.profile("codex", name) for name in ("retiring", "active"))
        first = await server.codex_app_server_manager(a)
        second = await server.codex_app_server_manager(b)
        self.enterContext(patch.object(server.STORE, "sessions", {}))
        with patch.object(first, "close", AsyncMock()) as close_a, patch.object(second, "close", AsyncMock()) as close_b:
            async with server.CODEX_GOALS_CONFIG_LOCK:
                waiting = asyncio.create_task(server.codex_app_server_manager(a))
                await asyncio.sleep(0)
                removal = asyncio.create_task(server.remove_provider_account(a["provider_account_id"]))
                await asyncio.sleep(0)
            await removal
            with self.assertRaises(HTTPException):
                await waiting
            close_a.assert_awaited_once()
            close_b.assert_not_awaited()
            self.assertIs(server.existing_codex_app_server_manager(b), second)
            self.assertNotIn(first, server.codex_app_server_managers())

    async def test_codex_endpoint_rotation_only_changes_its_own_chats(self):
        a, b = (self.profile("codex", name, "custom") for name in ("work", "personal"))
        for session in (a, b):
            store = server.codex_provider_store_for_session(session)
            store.save({"base_url": "https://example.invalid", "model": "fixture", "api_key": session["id"]})
            session["codex_provider_revision"] = store.revision()
        self.enterContext(patch.object(server.STORE, "sessions", {s["id"]: s for s in (a, b)}))
        self.enterContext(patch.object(server.STORE, "save", AsyncMock()))
        self.enterContext(patch.object(server, "schedule_codex_subagent_limit_application", Mock()))
        self.enterContext(patch.object(server, "broadcast_codex_provider_changed", AsyncMock()))
        await server.replace_codex_provider_settings({"base_url": "https://example.invalid", "model": "new", "api_key": "rotated-fixture"},
            account_id=a["provider_account_id"])
        self.assertIn("_codex_provider_pending", a)
        self.assertNotIn("_codex_provider_pending", b)
        self.assertEqual(server.codex_provider_store_for_session(b).for_session(b, include_key=True)["api_key"], b["id"])
        self.assertIsNone(self.custom.registration())
        self.assertNotEqual(self.custom.scoped(a).revision(), self.custom.scoped(b).revision())

    async def test_claude_options_and_resume_use_only_bound_profile(self):
        a, b = (self.profile("claude", name) for name in ("work", "personal"))
        self.enterContext(patch.object(server, "claude_sdk_cli_path", return_value="/fixture/claude"))
        self.enterContext(patch.object(server, "create_claude_agent_options", side_effect=lambda **options: type("Options", (), options)()))
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "host-fixture", "CLAUDE_CONFIG_DIR": "/host/fixture",
                                                "CLAUDE_CODE_USE_BEDROCK": "1"}))
        provider_id = "47cc6898-1403-4cf2-b78a-50ea0e3cb2e3"
        for session in (a, b):
            session["claude_session_id"] = provider_id
            path = server.native_history_root(session, "claude") / "fixture" / (provider_id + ".jsonl")
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"cwd": str(self.root), "sessionId": provider_id}) + "\n")
            self.assertEqual(server.provider_history_path(session), path)
            self.assertEqual(server.resolve_claude_resume_provider(session, str(self.root)), (provider_id, None))
            options, _, _ = server.build_claude_sdk_options(session["id"], session, str(self.root), self.root / "manifest")
            self.assertEqual(Path(options.env["CLAUDE_CONFIG_DIR"]), self.accounts.home_for_session(session) / ".claude")
            self.assertFalse(options.env.get("ANTHROPIC_AUTH_TOKEN"))
            self.assertFalse(options.env.get("CLAUDE_CODE_USE_BEDROCK"))
        self.assertNotEqual(server.claude_sdk_configuration_key(a, str(self.root), "/fixture/claude", ""),
                            server.claude_sdk_configuration_key(b, str(self.root), "/fixture/claude", ""))

    def test_codex_history_cache_confines_same_id_to_each_home(self):
        sessions = [self.profile("codex", name) for name in ("work", "personal")]
        tid = "d6828768-d18f-4bf2-b316-794001c40253"
        for session in sessions:
            session["codex_thread_id"] = tid
            path = server.native_history_root(session, "codex") / f"rollout-fixture-{tid}.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"type": "session_meta", "payload": {"id": tid}}) + "\n")
        for session in (*sessions, sessions[0]):
            self.assertEqual(server.provider_history_path(session).parent, server.native_history_root(session, "codex"))

    def test_login_child_never_inherits_host_selector(self):
        env = {"PATH": "/bin", "ANTHROPIC_API_KEY": "host", "CLAUDE_CODE_OAUTH_TOKEN": "host",
               "CODEX_ACCESS_TOKEN": "host", "XDG_CONFIG_HOME": "/host", "CODEX_HOME": "/other"}
        for backend in ("codex", "claude"):
            child = account_runtime_env(backend, self.root, env)
            self.assertEqual(child["HOME"], str(self.root))
            self.assertNotIn("host", child.values())
            self.assertNotIn("/other", child.values())
