"""Server-owned provider profiles. Public records contain labels and IDs only."""
from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

MODES = {"codex": ("native", "custom"), "claude": ("native", "custom"),
         "opencode": ("native", "custom"), "cursor": ("native", "custom"),
         "gemini": ("custom",)}
ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")


class AccountStore:
    def __init__(self, root: Path):
        self.root = root

    def record(self, account_id: str) -> dict:
        if not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id):
            raise HTTPException(404, "Provider account not found on this server.")
        try:
            item = json.loads((self.root / account_id / "account.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise HTTPException(404, "Provider account not found on this server.") from None
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise HTTPException(503, "The stored provider account could not be loaded.") from None
        if (not isinstance(item, dict) or not isinstance(item.get("name"), str)
                or item.get("id") != account_id or not isinstance(item.get("backend"), str)
                or item.get("mode") not in MODES.get(item["backend"], ())):
            raise HTTPException(503, "The stored provider account could not be loaded.")
        return {key: item[key] for key in ("id", "name", "backend", "mode")}

    def get(self, backend: str, account_id: str) -> dict:
        item = self.record(account_id)
        if item["backend"] != backend:
            raise HTTPException(400, "The selected account belongs to a different agent.")
        return item

    def home_for_session(self, session: dict) -> Path | None:
        account_id = session.get("provider_account_id")
        if account_id is None:
            return None
        self.get(session.get("backend"), account_id)
        home = self.root / account_id / "home"
        if not home.is_dir():
            raise HTTPException(503, "The selected account’s provider directory is missing.")
        return home

    def accounts(self) -> list[dict]:
        if not self.root.exists():
            return []
        rows = []
        for directory in self.root.iterdir():
            if ACCOUNT_ID.fullmatch(directory.name):
                try:
                    rows.append(self.record(directory.name))
                except HTTPException as error:
                    if error.status_code == 503:
                        logging.getLogger(__name__).warning("Could not load provider account %s", directory.name)
                    elif error.status_code != 404:
                        raise
        return sorted(rows, key=lambda row: (row["backend"], row["name"].casefold(), row["id"]))

    def create(self, backend: str, name: str, mode: str) -> dict:
        name = name.strip()
        if not name or len(name) > 120 or not name.isprintable():
            raise HTTPException(400, "Enter a display name for this account.")
        if mode not in MODES.get(backend, ()):
            raise HTTPException(400, "That sign-in method is unavailable for this agent.")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        account_id = uuid.uuid4().hex
        item = {"id": account_id, "name": name, "backend": backend, "mode": mode}
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            staging = Path(tmp)
            home = staging / "home"
            home.mkdir(mode=0o700)
            if backend == "codex":
                config = home / ".codex"
                config.mkdir(mode=0o700)
                (config / "config.toml").write_text('cli_auth_credentials_store = "file"\n', encoding="utf-8")
            (staging / "account.json").write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
            staging.rename(self.root / account_id)
        return item

    def remove_unused(self, account_id: str, sessions) -> None:
        self.record(account_id)
        if any(s.get("provider_account_id") == account_id for s in sessions):
            raise HTTPException(409, "Chats still use this account, including archived chats. Removing it would break their sign-in.")
        target = self.root / account_id
        retired = self.root / (".removed-" + uuid.uuid4().hex)
        target.rename(retired)
        shutil.rmtree(retired)


class CreateAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    backend: str
    mode: str = "native"


def login_command(store, item, executable: str | None) -> str | None:
    if item["mode"] != "native":
        return None
    command = [sys.executable, str(Path(__file__).resolve()), "login", "--root", str(store.root.resolve()), "--id", item["id"]]
    if executable:
        command.extend(["--executable", executable])
    return shlex.join(command)


def create_router(*, store, authorize, executable, remove, catalog, modes) -> APIRouter:
    routes = APIRouter()
    def detail(item):
        return {"account": item, "login_command": login_command(store(), item, executable(item["backend"]))}

    @routes.get("/api/admin/provider-accounts")
    async def list_accounts(request: Request):
        authorize(request)
        return {"accounts": store().accounts(), "modes": modes()}

    @routes.post("/api/admin/provider-accounts", status_code=201)
    async def add_account(request: Request, data: CreateAccount):
        authorize(request)
        if data.mode not in modes().get(data.backend, ()):
            raise HTTPException(400, "This provider login is unavailable on the current server.")
        return detail(store().create(data.backend, data.name, data.mode))

    @routes.get("/api/admin/provider-accounts/by-id/{account_id}")
    async def read_account(request: Request, account_id: str):
        authorize(request)
        return detail(store().record(account_id))

    @routes.delete("/api/admin/provider-accounts/{account_id}")
    async def delete_account(request: Request, account_id: str):
        authorize(request)
        await remove(account_id)
        return {"ok": True}

    @routes.get("/api/provider-accounts/{account_id}/catalog")
    async def account_catalog(account_id: str, refresh: bool = False):
        item = store().record(account_id)
        return {"backends": {item["backend"]: await catalog(item, refresh=refresh)}}

    return routes


def main() -> int:
    parser = argparse.ArgumentParser(description="Sign in to a named AgentsDock provider account on this server.")
    parser.add_argument("action", choices=("login",))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--id", required=True)
    parser.add_argument("--executable")
    args = parser.parse_args()
    store = AccountStore(args.root)
    try:
        account = store.record(args.id)
        backend = account["backend"]
        if account["mode"] != "native":
            raise ValueError("Configure this API account in My Agents.")
        home = store.home_for_session({"backend": backend, "provider_account_id": account["id"]})
        exe = shutil.which(args.executable or {"cursor": "cursor-agent"}.get(backend, backend))
        if not exe:
            raise ValueError(f"Install {backend} on the server before signing in.")
        if backend in ("codex", "claude"):
            from provider_account_runtime import account_runtime_env
            env = account_runtime_env(backend, home, {
                key: value for key, value in os.environ.items()
                if key in {"PATH", "LANG", "TERM", "COLORTERM", "DISPLAY", "WAYLAND_DISPLAY",
                           "SystemRoot", "WINDIR", "TMPDIR", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR",
                           "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "BROWSER",
                           "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                           "https_proxy", "http_proxy", "all_proxy", "no_proxy"} or key.startswith("LC_")
            })
            argv = [exe, "-c", 'cli_auth_credentials_store="file"', "login"] if backend == "codex" else [exe, "auth", "login"]
        else:
            from other_account_runtime import login_environment as account_runtime_env, login_command as native_login_command
            env = account_runtime_env(backend, home, dict(os.environ))
            argv = native_login_command(backend, home, exe)
            if not argv:
                raise ValueError(f"The installed {backend} CLI cannot sign in to an isolated account. Update it on this server.")
        os.umask(0o077)
        os.chdir(home)
        os.execve(exe, argv, env)
    except (OSError, ValueError, HTTPException) as exc:
        parser.exit(1, str(exc.detail if isinstance(exc, HTTPException) else exc) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
