"""Named account credentials, catalogs and sign-in are private to the chosen profile."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import other_account_runtime as runtime
import provider_accounts
import provider_connections
import title_generation


class OtherProviderAccounts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = provider_accounts.AccountStore(self.root / "accounts")
        def custom_home(backend, account_id):
            if self.registry.get(backend, account_id)["mode"] != "custom":
                raise HTTPException(409, "Custom API account required.")
            return self.registry.home_for_session({"backend": backend, "provider_account_id": account_id})
        self.store = provider_connections.ConnectionStore(self.root / "default", account_home=custom_home)
        self.check = AsyncMock(return_value="verified")
        self.sessions = {}
        self.app = FastAPI()
        self.app.include_router(provider_connections.create_router(authorize=lambda request: None, store=self.store,
            check=self.check, session_lookup=self.sessions.get))
        self.client = self.enterContext(TestClient(self.app))

    def test_independent_endpoint_settings_inventories_and_chat_bindings_survive_reload(self):
        def setup_account(name):
            account = self.registry.create("opencode", name, "custom")
            chat = {"backend": "opencode", "provider_account_id": account["id"], "provider_connection": "custom"}
            query = {"provider_account_id": account["id"]}
            endpoint = {"base_url": "https://example.invalid/api", "api_key": "synthetic-key-" + name,
                        "model": "model-" + name, "protocol": "chat_completions", "auth_header": "bearer", "expected_revision": 0}
            path = "/api/admin/provider-connections/opencode"
            response = self.client.put(path, params=query, json=endpoint)
            self.assertTrue(response.json()["ok"], response.text)
            self.assertNotIn(endpoint["api_key"], response.text)
            chat["provider_connection_revision"] = self.store.bind(chat)["credential_id"]
            self.sessions[name] = chat
            with patch("provider_connections.endpoint_model_catalog", return_value={"models": [{"value": name, "label": name}],
                                                                                     "discovery_status": "ready"}):
                models = self.client.get("/api/admin/provider-models/opencode", params=query)
                self.assertEqual(models.json()["models"][0]["value"], name, models.text)
            return query, chat
        q_a, a = setup_account("A")
        q_b, b = setup_account("B")
        self.assertFalse(self.store.public("opencode")["configured"])
        for name, chat in (("A", a), ("B", b)):
            env = self.store.opencode_overrides(chat, {})
            self.assertEqual(env["AGENTSDOCK_CUSTOM_API_KEY"], "synthetic-key-" + name)
            self.assertEqual(self.store.catalog("opencode", session=chat)["models"][0]["value"], name)
            self.assertNotIn("synthetic-key-" + name, self.store.redact(chat, env["AGENTSDOCK_CUSTOM_API_KEY"]))
        self.assertEqual(self.client.get("/api/admin/provider-models/opencode", params={**q_a, "session_id": "B"}).status_code, 409)
        result = self.client.request("DELETE", "/api/admin/provider-connections/opencode", params=q_a, json={"expected_revision": 1})
        self.assertFalse(result.json()["configured"])
        reloaded = provider_connections.ConnectionStore(self.store.root, account_home=self.store.account_home)
        with self.assertRaises(HTTPException):
            reloaded.opencode_overrides(a, {})
        self.assertEqual(reloaded.opencode_overrides(b, {})["AGENTSDOCK_CUSTOM_API_KEY"], "synthetic-key-B")
        self.assertTrue(self.client.get("/api/admin/provider-connections/opencode", params=q_b).json()["configured"])
        for invalid in ("", "missing", self.registry.create("opencode", "CLI", "native")["id"],
                        self.registry.create("gemini", "Gemini", "custom")["id"]):
            self.assertGreaterEqual(self.client.get("/api/admin/provider-connections/opencode",
                                                   params={"provider_account_id": invalid}).status_code, 400)

    def test_file_login_never_uses_system_keychain_or_another_profile(self):
        for name in ("first", "second"):
            home = self.root / name
            home.mkdir()
            executable = self.root / ("cursor-" + name)
            executable.write_text("""#!/bin/sh
test -z "$CURSOR_AUTH_TOKEN" && test -z "$CURSOR_API_KEY" && test "$AGENT_CLI_CREDENTIAL_STORE" = file || exit 1
case "$1" in
--version) echo 2026.09.26-fixture ;;
status) echo "Logged in as $(basename "$HOME")@example.test" ;;
about) echo 'Subscription Tier    Pro' ;;
*) exit 1 ;;
esac
""")
            executable.chmod(0o700)
            env = {"PATH": "/bin:/usr/bin", "CURSOR_AUTH_TOKEN": "wrong-account", "CURSOR_API_KEY": "wrong-key",
                   "OPENAI_API_KEY": "wrong", "XDG_DATA_HOME": "/wrong", "OPENCODE_CONFIG_CONTENT": "{}"}
            self.assertEqual(runtime.native_status("cursor", home, str(executable), env)["email"], name + "@example.test")
            self.assertEqual(runtime.login_command("cursor", home, str(executable), env), [str(executable), "login"])
            isolated = runtime.account_runtime_env("opencode", home, env)
            self.assertEqual(Path(isolated["XDG_DATA_HOME"]), home / ".local/share")
            self.assertNotIn("OPENAI_API_KEY", isolated)
            self.assertNotIn("OPENCODE_CONFIG_CONTENT", isolated)
            selected = runtime.account_runtime_env("cursor", home, env)
            title_root = self.root / ("title-" + name)
            title_root.mkdir()
            with self.assertRaises(title_generation.TitleGenerationError):
                title_generation.cursor_profile(title_root, selected)
            executable.write_text("#!/bin/sh\necho 2025.03.01-fixture\n")
            self.assertIsNone(runtime.login_command("cursor", home, str(executable), env))

    def test_api_auth_methods_use_selected_key_for_all_supported_non_codex_runtimes(self):
        options = {
            "claude": ("https://claude.invalid", "anthropic", "bearer"),
            "cursor": ("https://api2.cursor.sh", "cursor", "bearer"),
            "opencode": ("https://opencode.invalid", "responses", "bearer"),
            "gemini": ("https://generativelanguage.googleapis.com", "gemini", "x-goog-api-key"),
        }
        for backend, (base, protocol, auth) in options.items():
            for label in ("one", "two"):
                with self.subTest(backend=backend, label=label):
                    account = self.registry.create(backend, label, "custom")
                    session = {"backend": backend, "provider_account_id": account["id"], "provider_connection": "custom"}
                    key = "fixture-" + label
                    value = {"base_url": base, "api_key": key, "model": "test", "protocol": protocol, "auth_header": auth,
                             "expected_revision": 0}
                    self.store.scoped(session).write(backend, 0, value, "verified")
                    session["provider_connection_revision"] = self.store.bind(session)["credential_id"]
                    if backend == "claude":
                        env, settings = self.store.claude_overrides(session)
                        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], key)
                        self.assertEqual(Path(settings).parent, self.store.scoped(session).root)
                    elif backend == "cursor":
                        self.assertEqual(self.store.cursor_overrides(session)["CURSOR_API_KEY"], key)
                    elif backend == "opencode":
                        self.assertEqual(self.store.opencode_overrides(session, {})["AGENTSDOCK_CUSTOM_API_KEY"], key)
                    else:
                        from gemini_runtime import build_environment
                        stored = self.store.for_session(session)
                        env = build_environment({}, cwd=str(self.root), api_home=self.store.scoped(session).root / "runtime",
                                                api_key=stored["api_key"], base_url=stored["base_url"])
                        self.assertEqual(env["GEMINI_API_KEY"], key)
