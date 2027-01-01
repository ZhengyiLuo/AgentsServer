import asyncio
from pathlib import Path
import tempfile
import unittest

import httpx
from fastapi import FastAPI, HTTPException

import provider_accounts as profiles


class ProviderAccountsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = profiles.AccountStore(Path(self.temp.name) / "accounts")
        self.sessions = []

        async def remove(account_id):
            self.store.remove_unused(account_id, self.sessions)

        async def catalog(item, *, refresh):
            return {"models": [{"value": item["id"]}], "efforts": []}

        def authorize(request):
            if request.headers.get("x-owner") != "yes":
                raise HTTPException(403)

        app = FastAPI()
        app.include_router(profiles.create_router(store=lambda: self.store, authorize=authorize,
            catalog=catalog, remove=remove, executable=lambda _: None, modes=lambda: profiles.MODES))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def test_two_accounts_same_backend_concurrent_distinct_homes(self):
        path = "/api/admin/provider-accounts"
        self.assertEqual((await self.client.post(path, json={"name": "A", "backend": "codex"})).status_code, 403)
        owner = {"x-owner": "yes"}
        a, b = await asyncio.gather(*(
            self.client.post(path, json={"name": name, "backend": "codex"}, headers=owner)
            for name in ("Work", "Personal")
        ))
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        work, personal = (r.json()["account"] for r in (a, b))
        restored = profiles.AccountStore(self.store.root)
        self.assertEqual(len(restored.accounts()), 2)
        homes = [restored.home_for_session({"backend": "codex", "provider_account_id": r["id"]}) for r in (work, personal)]
        self.assertNotEqual(*homes)
        self.assertEqual(restored.home_for_session({"backend": "codex"}), None)
        for item, home in zip((work, personal), homes):
            self.assertEqual(home.stat().st_mode & 0o777, 0o700)
            self.assertIn('= "file"', (home / ".codex/config.toml").read_text())
            self.assertEqual((await self.client.get(f"/api/provider-accounts/{item['id']}/catalog")).json()["backends"]["codex"]["models"][0]["value"], item["id"])
        with self.assertRaises(HTTPException):
            restored.get("claude", work["id"])
        self.sessions.append({"provider_account_id": work["id"], "archived": True})
        self.assertEqual((await self.client.delete(path + "/" + work["id"], headers=owner)).status_code, 409)
        self.assertEqual((await self.client.delete(path + "/" + personal["id"], headers=owner)).status_code, 200)
        self.assertEqual(restored.accounts(), [work])

    async def test_profile_name_is_display_data_and_api_gemini_has_no_native_signin(self):
        item = self.store.create("gemini", "Research / 日本語", "custom")
        self.assertIsNone(profiles.login_command(self.store, item, None))
        self.assertEqual(set(item), {"id", "backend", "mode", "name"})
        with self.assertRaises(HTTPException):
            self.store.create("gemini", "second", "native")
        with self.assertRaises(HTTPException):
            self.store.get("codex", "../")

    async def test_corrupted_profile_does_not_hide_other_accounts_or_fall_back(self):
        good = self.store.create("claude", "Good", "native")
        broken = self.store.create("claude", "Broken", "native")
        (self.store.root / broken["id"] / "account.json").write_bytes(b"truncated")
        self.assertEqual(self.store.accounts(), [good])
        with self.assertRaises(HTTPException) as error:
            self.store.home_for_session({"backend": "claude", "provider_account_id": broken["id"]})
        self.assertEqual(error.exception.status_code, 503)
