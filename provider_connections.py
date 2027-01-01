"""Private endpoint settings and immutable, explicitly selected chat bindings."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import stat
import tempfile
import threading
import hashlib
import hmac
import re
import time
import uuid
import subprocess
import sys

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from codex_provider import validate_selection, validate_model, endpoint_model_catalog, endpoint_api_base_url

MAX_BODY_BYTES = 16 * 1024
# Reasoning can consume output tokens before the short visible check answer.
# Keep this explicit probe bounded and single-shot, including for such models.
MODEL_CHECK_MAX_OUTPUT_TOKENS = 256
PROTOCOLS = {"claude": {"anthropic"}, "opencode": {"anthropic", "chat_completions", "responses"}, "cursor": {"cursor"}, "gemini": {"gemini"}}
RESULTS = {"verified", "authentication_failed", "rate_limited", "unsupported", "model_unavailable", "connection_failed", "invalid_response", "model_required", "cli_update_required"}


def backend_name(value: str) -> str:
    if value not in PROTOCOLS:
        raise HTTPException(400, "This runtime does not support these endpoint settings.")
    return value


def revision(value) -> int:
    if type(value) is not int or not 0 <= value < 2**53 - 1:
        raise HTTPException(400, "Refresh the saved endpoint before changing it.")
    return value


def selection(backend: str, value: object) -> dict:
    backend_name(backend)
    if not isinstance(value, dict) or set(value) != {"base_url", "api_key", "model", "protocol", "auth_header", "expected_revision"}:
        raise HTTPException(400, "Provide an endpoint, key, model, protocol and revision.")
    if backend == "cursor":
        from cursor_api_key import ENDPOINT
        if value["base_url"] != ENDPOINT or value["protocol"] != "cursor" or value["auth_header"] != "bearer":
            raise HTTPException(400, "Cursor API keys use Cursor's official service only.")
    if not isinstance(value["protocol"], str) or not isinstance(value["auth_header"], str) or value["protocol"] not in PROTOCOLS[backend] or value["auth_header"] not in {"bearer", "x-api-key", "x-goog-api-key"}:
        raise HTTPException(400, "Unsupported API protocol or authentication header.")
    if (value["protocol"] == "gemini") != (value["auth_header"] == "x-goog-api-key"):
        raise HTTPException(400, "Gemini API requires x-goog-api-key authentication.")
    if value["protocol"] not in {"anthropic", "gemini"} and value["auth_header"] != "bearer":
        raise HTTPException(400, "This API protocol requires bearer authentication.")
    selected = validate_selection({"base_url": value["base_url"], "api_key": value["api_key"],
                                   "model": None if value["model"] == "" else value["model"]})
    selected.setdefault("model", None)
    if backend == "cursor" and selected["model"] is None:
        selected["model"] = "auto"
    if selected["base_url"].lower().endswith("/messages"):
        raise HTTPException(400, "Enter the base URL, without an API operation suffix.")
    return {**selected, "protocol": value["protocol"], "auth_header": value["auth_header"],
            "expected_revision": revision(value["expected_revision"])}


class ConnectionStore:
    """Private, atomic, revision-fenced records; API responses never return keys."""
    def __init__(self, root: Path, *, account_home=None, account_id=None):
        self.root = root
        self.account_home = account_home
        self.account_id = account_id
        self.account_stores = {}
        self.lock = threading.RLock()
        self.catalog_cache = {}
        self.catalog_status = {}
        self.model_checks = {}

    def scoped(self, session: dict):
        """Resolve credentials and caches only within the selected custom profile."""
        account_id = session.get("provider_account_id")
        if account_id in (None, "default") and self.account_id is None:
            return self
        if self.account_id is not None and self.account_id == account_id:
            return self
        if not self.account_home or not isinstance(account_id, str):
            raise HTTPException(409, "This API account is unavailable.")
        backend = backend_name(session.get("backend"))
        home = self.account_home(backend, account_id)
        if not home:
            raise HTTPException(409, "This API account is unavailable.")
        key = (backend, account_id, home)
        with self.lock:
            if key not in self.account_stores:
                self.account_stores[key] = ConnectionStore(home / ".agentsdock-connections", account_id=account_id)
            return self.account_stores[key]

    def remember_catalog(self, backend: str, value: dict, result: dict) -> list[dict]:
        key = (backend, value["revision"])
        with self.lock:
            old = self.catalog_cache.get(key)
            status = result.get("discovery_status", "unavailable")
            # A transient failure is not an authoritative empty inventory.
            models = result["models"] if status in {"ready", "empty", "partial"} else (old[1] if old else result["models"])
            self.catalog_cache[key] = (time.monotonic(), models)
            self.catalog_status[key] = status
            while len(self.catalog_cache) > 32:
                oldest = next(iter(self.catalog_cache))
                self.catalog_cache.pop(oldest, None)
                self.catalog_status.pop(oldest, None)
            return self.checked_models(backend, value, models)

    def checked_models(self, backend: str, value: dict, models: list[dict]) -> list[dict]:
        result = []
        for model in models:
            evidence = self.model_checks.get((backend, value["revision"], model["value"]))
            row = dict(model)
            if evidence and time.monotonic() - evidence[0] < 300:
                row["check_status"] = evidence[1]
                if evidence[1] in {"unsupported", "model_unavailable"}:
                    row.update(locked=True, locked_reason="This model rejected a request for this API connection. Check again or choose another model.")
            result.append(row)
        return result

    def _directory(self, create=False):
        if self.root.is_symlink() or self.root.parent.is_symlink():
            raise ValueError("unsafe directory")
        if create:
            self.root.mkdir(mode=0o700, parents=self.account_id is None, exist_ok=True)
        if self.root.exists():
            info = self.root.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("non-private directory")

    def read(self, backend: str, credential_id: str | None = None) -> dict:
        backend_name(backend)
        if credential_id is not None and not re.fullmatch(r"[a-f0-9]{32}", credential_id):
            raise HTTPException(409, "Invalid chat endpoint binding.")
        with self.lock:
            try:
                self._directory()
                try:
                    name = f"{backend}-{credential_id}" if credential_id else backend
                    fd = os.open(self.root / f"{name}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                except FileNotFoundError:
                    return {"revision": 0, "configured": False}
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                        raise ValueError("unsafe file")
                    raw = stream.read(MAX_BODY_BYTES + 1)
                    if len(raw) > MAX_BODY_BYTES:
                        raise ValueError("oversized record")
                value = json.loads(raw)
                revision(value["revision"])
                if "revoked_through" in value:
                    revision(value["revoked_through"])
                if type(value.get("configured")) is not bool:
                    raise ValueError("invalid record")
                if value["configured"]:
                    selection(backend, {key: value[key] for key in ("base_url", "api_key", "model", "protocol", "auth_header", "expected_revision")})
                    if value.get("last_result") not in RESULTS or not isinstance(value.get("checked_at"), str):
                        raise ValueError("invalid evidence")
                return value
            except Exception:
                raise HTTPException(503, "Saved endpoint settings are unavailable.") from None

    def public(self, backend: str) -> dict:
        value = self.read(backend)
        return {"backend": backend, "scope": "per_chat", "revision": value["revision"],
                "configured": value["configured"], "has_api_key": value["configured"],
                **{key: value.get(key) if value["configured"] else None for key in
                   ("base_url", "model", "protocol", "auth_header", "checked_at", "last_result")}}

    def write(self, backend: str, expected: int, selected: dict | None, result: str | None = None, *, checked_at: str | None = None) -> dict:
        with self.lock:
            previous = self.read(backend)
            if previous["revision"] != revision(expected):
                raise HTTPException(409, "Endpoint settings changed. Refresh and try again.")
            # An atomic tombstone revokes every prior binding, including copies
            # retained by older servers. Saving another key must not revive them.
            revoked = self._revoked_through(previous)
            value = {"revision": expected + 1, "configured": selected is not None,
                     "revoked_through": max(revoked, expected) if selected is None else revoked}
            if selected is not None:
                if result not in RESULTS:
                    raise ValueError("invalid check result")
                value.update(selection(backend, selected))
                value.update(last_result=result, checked_at=checked_at or datetime.now(timezone.utc).isoformat())
            try:
                self._directory(create=True)
                target = self.root / f"{backend}.json"
                if target.is_symlink():
                    raise ValueError("unsafe target")
                fd, temporary = tempfile.mkstemp(prefix=".write-", dir=self.root)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        json.dump(value, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, target)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            except Exception:
                raise HTTPException(503, "Could not save endpoint settings.") from None
            return self.public(backend)

    @staticmethod
    def _revoked_through(current: dict) -> int:
        # Legacy Forget wrote an empty, revisioned current record.
        return max(current.get("revoked_through", 0),
                   current["revision"] if not current["configured"] else 0)

    def bind(self, session: dict) -> dict:
        """Pin once; replacement preserves identity, Forget revokes it."""
        if session.get("provider_connection") != "custom":
            return {}
        selected = self.scoped(session)
        if selected is not self:
            return selected.bind(session)
        backend = backend_name(session.get("backend"))
        with self.lock:
            credential_id = session.get("provider_connection_revision")
            value = self.read(backend, credential_id)
            if credential_id:
                current = self.read(backend)
                if not current["configured"] or value["revision"] <= self._revoked_through(current):
                    # Explicitly reconnecting the exact original connection
                    # authorizes reuse, without moving history to another host
                    # or account. No writes or remote auth probes on projection.
                    restored = (current["configured"] and current.get("last_result") == "verified"
                        and all(current.get(k) == value.get(k) for k in ("base_url", "protocol", "auth_header"))
                        and hmac.compare_digest(current.get("api_key", "").encode(), value.get("api_key", "").encode()))
                    if not restored:
                        raise HTTPException(409, "This chat's API connection is disconnected. Reconnect its original endpoint and API key in My Agents, then retry.")
            if not value.get("configured") or value.get("last_result") != "verified":
                raise HTTPException(409, "Connect this custom API in My Agents before creating a chat.")
            if not credential_id:
                credential_id = uuid.uuid4().hex
                self._directory(create=True)
                path = self.root / f"{backend}-{credential_id}.json"
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as stream:
                    json.dump(value, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
            return {**value, "credential_id": credential_id, "model": session.get("model") or value.get("model")}

    def for_session(self, session: dict) -> dict:
        if session.get("provider_connection") != "custom":
            return {}
        if not session.get("provider_connection_revision"):
            raise HTTPException(409, "This chat has no saved custom API binding; create a new chat.")
        return self.bind(session)

    def catalog(self, backend: str, *, installed: bool = True, session: dict | None = None, summary: bool = False) -> dict:
        try:
            if session:
                selected = self.scoped(session)
                if selected is not self:
                    return selected.catalog(backend, installed=installed, session=session, summary=summary)
            value = self.for_session(session) if session else self.read(backend)
            configured = value.get("configured") is True and value.get("last_result") == "verified"
            model = value.get("model")
            if configured and backend == "gemini":
                from gemini_api import default_model
                model = default_model(value)
            if summary:
                # Large endpoint inventories belong to detail/settings reads,
                # not repeated once for every row of a session-list response.
                return {"configured": configured, "available": configured and installed,
                        "model": model, "base_url": value.get("base_url")}
            models = []
            status = "unavailable"
            if configured:
                cache_key = (backend, value["revision"])
                cached = self.catalog_cache.get(cache_key)
                if cached and time.monotonic() - cached[0] < 300:
                    models = cached[1]
                    status = self.catalog_status.get(cache_key, "ready")
                elif session is None and backend != "cursor":  # Cursor discovery uses an async CLI probe.
                    result = discover_catalog(value)
                    models = self.remember_catalog(backend, value, result)
                    status = result.get("discovery_status", "unavailable")
                elif cached:
                    models = cached[1]  # stale, not revalidated for this binding
                if backend == "cursor" and not models:
                    models = [{"value": "auto", "label": "Auto"}]
                if backend == "gemini":
                    from gemini_api import model_options
                    models = model_options(value, models)
                models = self.checked_models(backend, value, models)
                if session is None and self.read(backend)["revision"] != value["revision"]:
                    raise HTTPException(409, "Endpoint settings changed while reading models.")
            return {"configured": configured, "available": configured and installed,
                    "discovery_status": status,
                    "models": models, "efforts": [], "default_model": model,
                    "model": model, "default_effort": None, "base_url": value.get("base_url")}
        except HTTPException:
            return {"configured": False, "available": False, "models": [], "efforts": [], "model": None, "base_url": None}

    def claude_overrides(self, session: dict, *, runtime_settings: dict | None = None) -> tuple[dict, str | None]:
        if session.get("provider_connection") == "custom":
            selected = self.scoped(session)
            if selected is not self:
                return selected.claude_overrides(session, runtime_settings=runtime_settings)
        value = self.for_session(session)
        if not value:
            return {}, None
        model = require_model(value)
        env = {"ANTHROPIC_BASE_URL": value["base_url"].removesuffix("/v1"),
               "ANTHROPIC_API_KEY": value["api_key"] if value["auth_header"] == "x-api-key" else "",
               "ANTHROPIC_AUTH_TOKEN": value["api_key"] if value["auth_header"] == "bearer" else "",
               "CLAUDE_CODE_OAUTH_TOKEN": "", "CLAUDE_CODE_USE_BEDROCK": "0",
               "CLAUDE_CODE_USE_VERTEX": "0", "CLAUDE_CODE_USE_FOUNDRY": "0",
               "ANTHROPIC_MODEL": model, "ANTHROPIC_SMALL_FAST_MODEL": model,
               "ANTHROPIC_DEFAULT_OPUS_MODEL": model, "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
               "ANTHROPIC_DEFAULT_HAIKU_MODEL": model}
        if type(session.get("subagent_limit")) is int:
            env["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"] = str(session["subagent_limit"])
        # Flag settings outrank project/user settings. Pass a private file path,
        # never a key-bearing JSON argument visible in process listings.
        content = json.dumps({**(runtime_settings or {}), "env": env, "apiKeyHelper": ""}, sort_keys=True)
        digest = hashlib.sha256(content.encode()).hexdigest()
        path = self.root / f"claude-runtime-{digest}.json"
        with self.lock:
            self._directory(create=True)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                    raise HTTPException(503, "Custom API runtime settings are unavailable.") from None
            else:
                with os.fdopen(fd, "w") as stream:
                    stream.write(content)
        return env, str(path)

    def cursor_overrides(self, session: dict) -> dict:
        if session.get("backend") != "cursor" or session.get("provider_connection") != "custom":
            return {}
        from cursor_api_key import overrides
        return overrides(self.for_session(session)["api_key"])

    def opencode_overrides(self, session: dict, env: dict) -> dict:
        value = self.for_session(session)
        if not value:
            return {}
        model = require_model(value)
        config = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
        adapter = {"anthropic": "@ai-sdk/anthropic", "chat_completions": "@ai-sdk/openai-compatible", "responses": "@ai-sdk/openai"}[value["protocol"]]
        options = {"baseURL": endpoint_api_base_url(value["base_url"], value["protocol"]), "apiKey": "{env:AGENTSDOCK_CUSTOM_API_KEY}"}
        if value["protocol"] == "anthropic" and value["auth_header"] == "bearer":
            options["headers"] = {"Authorization": "Bearer {env:AGENTSDOCK_CUSTOM_API_KEY}", "x-api-key": ""}
        config.setdefault("provider", {})["agentsdock_custom"] = {"npm": adapter, "name": "Custom endpoint", "options": options, "models": {model: {"name": model}}}
        config["model"] = "agentsdock_custom/" + model
        config["small_model"] = config["model"]
        config["enabled_providers"] = ["agentsdock_custom"]
        return {"AGENTSDOCK_CUSTOM_API_KEY": value["api_key"], "OPENCODE_CONFIG_CONTENT": json.dumps(config)}

    def redact(self, session: dict, value):
        if session.get("provider_connection") != "custom":
            return value
        try:
            # Revocation blocks new work, not safe rendering of an already
            # running request. The private original key remains redaction-only.
            identifier = session.get("provider_connection_revision")
            if not identifier:
                raise KeyError("missing binding")
            key = self.scoped(session).read(backend_name(session.get("backend")), identifier)["api_key"]
        except (HTTPException, KeyError):
            return "Custom API output unavailable." if isinstance(value, str) else {"message": "Custom API output unavailable."}
        def clean(item):
            if isinstance(item, str): return item.replace(key, "<api-key>")
            if isinstance(item, list): return [clean(x) for x in item]
            if isinstance(item, dict): return {k: clean(v) for k, v in item.items()}
            return item
        return clean(value)


def require_model(value: dict) -> str:
    model = value.get("model")
    if not isinstance(model, str) or not re.fullmatch(r"[\x21-\x7e]{1,256}", model):
        raise HTTPException(409, "Choose a model for this custom endpoint before sending a message.")
    return model


def discover_models(value: dict) -> list[dict]:
    return discover_catalog(value)["models"]


def discover_catalog(value: dict) -> dict:
    if value["protocol"] == "gemini":
        from gemini_api import catalog
        return catalog(value)
    return endpoint_model_catalog(value, protocol=value["protocol"])


def native_credentials_present(backend: str, diagnostic: dict) -> bool:
    """Presence only, not a paid/auth-refresh probe; never return credential data."""
    if diagnostic.get("installed") is not True:
        return False
    # Claude/OpenCode successful turns may have used a chat-local custom API.
    # Their runtime-ready cache is not proof of a separate native login.
    if backend not in {"claude", "opencode"} and diagnostic.get("authenticated") is True:
        return True
    try:
        if backend == "claude":
            if any(os.environ.get(key) for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")):
                return True
            root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            path = root / ".credentials.json"
            if path.is_file() and path.stat().st_size < 65536:
                value = json.loads(path.read_text())
                if value.get("claudeAiOauth", {}).get("accessToken"):
                    return True
            if sys.platform == "darwin":
                # Omit -w/-g: test existence without extracting a Keychain secret.
                return subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2).returncode == 0
        if backend == "opencode":
            if any(os.environ.get(key) for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "OPENCODE_API_KEY")):
                return True
            path = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "opencode/auth.json"
            if path.is_file() and path.stat().st_size < 65536:
                value = json.loads(path.read_text())
                return isinstance(value, dict) and any(isinstance(item, dict) and (item.get("key") or item.get("access")) for item in value.values())
    except Exception:
        pass
    return False


async def probe_credentials(selected: dict) -> str:
    """Read-only key check. Public model lists alone never verify a credential."""
    if selected.get("protocol") == "gemini":
        from gemini_api import probe as gemini_probe
        return await gemini_probe({**selected, "model": None})
    base = selected["base_url"]
    protocol = selected.get("protocol", "responses")
    headers = {"Accept": "application/json", "anthropic-version": "2023-06-01"}
    if selected.get("auth_header") == "x-api-key":
        headers["x-api-key"] = selected["api_key"]
    else:
        headers["Authorization"] = "Bearer " + selected["api_key"]
    url = urlsplit(base)
    router = url.scheme == "https" and url.netloc == "openrouter.ai" and url.path in {"/api", "/api/v1"}
    target = "https://openrouter.ai/api/v1/key" if router else endpoint_api_base_url(base, protocol) + "/models"
    async def send():
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            async with client.stream("GET", target, headers=headers) as response:
                if response.status_code in {401, 403}: return "authentication_failed"
                if response.status_code == 429: return "rate_limited"
                if response.status_code in {404, 405}: return "model_required"
                if response.status_code != 200: return "connection_failed"
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 2 * 1024 * 1024: return "invalid_response"
                payload = json.loads(raw)
                data = payload.get("data") if isinstance(payload, dict) else None
                if router:
                    # Do not return the key label, account metadata or spend.
                    return "verified" if isinstance(data, dict) and isinstance(data.get("label"), str) else "invalid_response"
                if not isinstance(data, list) or not all(isinstance(item, dict) and isinstance(item.get("id"), str) for item in data):
                    return "invalid_response"
            # A gateway may expose its catalog publicly. Confirm this route
            # actually distinguishes credentials before showing a green check.
            async with client.stream("GET", target, headers={"Accept": "application/json", "anthropic-version": "2023-06-01"}) as public:
                return "verified" if public.status_code in {401, 403} else "model_required"
    try:
        return await asyncio.wait_for(send(), timeout=20)
    except (asyncio.TimeoutError, httpx.HTTPError):
        return "connection_failed"
    except (ValueError, TypeError, AttributeError, RecursionError):
        return "invalid_response"


async def probe(selected: dict) -> str:
    """One small, explicit model request; no tools/history, redirects or retries."""
    if selected.get("protocol") == "gemini":
        from gemini_api import probe as gemini_probe
        return await gemini_probe(selected)
    if not selected.get("model"):
        return await probe_credentials(selected)
    protocol = selected["protocol"]
    headers = {"Content-Type": "application/json"}
    if selected["auth_header"] == "x-api-key":
        headers["x-api-key"] = selected["api_key"]
    else:
        headers["Authorization"] = "Bearer " + selected["api_key"]
    base = endpoint_api_base_url(selected["base_url"], protocol)
    prompt = "Connection check. Reply with OK only."
    if protocol == "anthropic":
        suffix = "/messages"
        headers["anthropic-version"] = "2023-06-01"
        body = {"model": selected["model"], "max_tokens": MODEL_CHECK_MAX_OUTPUT_TOKENS, "messages": [{"role": "user", "content": prompt}]}
    elif protocol == "responses":
        suffix = "/responses"
        body = {"model": selected["model"], "max_output_tokens": MODEL_CHECK_MAX_OUTPUT_TOKENS, "input": prompt, "store": False}
    else:
        suffix = "/chat/completions"
        body = {"model": selected["model"], "max_tokens": MODEL_CHECK_MAX_OUTPUT_TOKENS, "messages": [{"role": "user", "content": prompt}]}
    async def send():
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
            async with client.stream("POST", base + suffix, headers=headers, json=body) as response:
                if response.status_code in {401, 403}:
                    return "authentication_failed"
                if response.status_code == 429:
                    return "rate_limited"
                if response.status_code == 404:
                    return "model_unavailable"
                if response.status_code != 200:
                    return "unsupported" if response.status_code < 500 else "connection_failed"
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 128 * 1024:
                        return "invalid_response"
                value = json.loads(raw)
                if protocol == "anthropic":
                    valid = value.get("type") == "message" and any(block.get("type") == "text" and block.get("text", "").strip() for block in value.get("content", []))
                elif protocol == "responses":
                    valid = value.get("status") == "completed" and any(block.get("type") == "output_text" and block.get("text", "").strip()
                        for item in value.get("output", []) for block in item.get("content", []))
                else:
                    valid = any(item.get("message", {}).get("content", "").strip() for item in value.get("choices", []))
                return "verified" if valid else "invalid_response"
    try:
        return await asyncio.wait_for(send(), timeout=20)
    except (asyncio.TimeoutError, httpx.HTTPError):
        return "connection_failed"
    except (ValueError, TypeError, AttributeError, RecursionError):
        return "invalid_response"


def native_account_metadata(backend: str, *, env=None, cursor_executable=None, command=None) -> dict:
    """Allowlisted account display fields only; never log in or renew credentials.

    Claude's profile is cached metadata, not proof of current authentication.
    OpenCode can hold several providers and has no single email/subscription.
    """
    if backend not in {"claude", "cursor", "opencode"}:
        raise HTTPException(400, "Unsupported CLI account.")
    env = os.environ if env is None else env
    result = {"backend": backend, "email": None, "plan_type": None, "source": "unavailable"}

    def clean(value, *, email=False):
        if not isinstance(value, str) or not 1 <= len(value) <= (254 if email else 80):
            return None
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            return None
        if email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            return None
        return value

    def document(path, limit):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                    return {}
                raw = stream.read(limit + 1)
            value = json.loads(raw) if len(raw) <= limit else {}
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, RecursionError):
            return {}

    if backend == "claude":
        # Environment credentials may represent an entirely different account.
        if any(env.get(key) for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                                       "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")):
            return result
        root = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        profile = document(root / ".claude.json" if env.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude.json", 2 * 1024 * 1024)
        account = profile.get("oauthAccount")
        oauth = document(root / ".credentials.json", 65536).get("claudeAiOauth")
        if isinstance(account, dict):
            result["email"] = clean(account.get("emailAddress"), email=True)
        if isinstance(oauth, dict) and oauth.get("accessToken"):
            result["plan_type"] = clean(oauth.get("subscriptionType"))
        if result["email"] or result["plan_type"]:
            result["source"] = "local_profile"
    elif backend == "cursor" and cursor_executable and command and not env.get("CURSOR_API_KEY"):
        from cursor_agent_client import parse_cursor_auth_status, parse_cursor_account_tier
        try:
            status = command([cursor_executable, "status"])
            if status.returncode != 0:
                return result
            parsed = parse_cursor_auth_status(status.stdout + "\n" + status.stderr, executable_name=Path(cursor_executable).name)
            if parsed.get("state") != "ready":
                return result
            result["email"] = clean(parsed.get("email"), email=True)
            result["source"] = "cli"
            about = command([cursor_executable, "about"])
            if about.returncode == 0:
                result["plan_type"] = clean(parse_cursor_account_tier(about.stdout + "\n" + about.stderr))
        except (OSError, subprocess.SubprocessError):
            pass
    return result


def create_router(*, authorize, store: ConnectionStore, check=probe, account=native_account_metadata,
                  codex_store=None, codex_set_model=None, session_lookup=None, cursor_catalog=None,
                  codex_resolve_store=None, named_account=None) -> APIRouter:
    router = APIRouter()
    default_store = store
    default_codex_store = codex_store
    locks = {}

    def request_scope(backend, request, session_id=None):
        session = session_lookup(session_id) if session_id and session_lookup else None
        if session_id and (not session or session.get("backend") != backend):
            raise HTTPException(404, "Chat not found.")
        supplied_id = request.query_params.get("provider_account_id")
        if session_id and supplied_id is not None and (session.get("provider_account_id") or "default") != supplied_id:
            raise HTTPException(409, "The selected account does not own this chat.")
        account_id = (session or {}).get("provider_account_id") if session_id else supplied_id
        context = {"backend": backend, "provider_account_id": account_id,
                   "provider_connection": "custom", "codex_provider": "custom"}
        selected_store, selected_codex_store = default_store, default_codex_store
        if account_id not in (None, "default"):
            if backend == "codex":
                if codex_resolve_store is None:
                    raise HTTPException(409, "This Codex API account is unavailable.")
                selected_codex_store = codex_resolve_store(context)
            else:
                selected_store = default_store.scoped(context)
        return selected_store, selected_codex_store, session, context

    def operation_lock(backend, account_id):
        return locks.setdefault((backend, account_id or "default"), asyncio.Lock())

    async def body(request: Request) -> dict:
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise HTTPException(415, "JSON is required.")
        raw = bytearray()
        async def read():
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > MAX_BODY_BYTES:
                    raise HTTPException(413, "Endpoint request is too large.")
        try:
            await asyncio.wait_for(read(), timeout=10)
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except asyncio.TimeoutError:
            raise HTTPException(408, "Endpoint request timed out.") from None
        except (ValueError, RecursionError):
            raise HTTPException(400, "Invalid endpoint request.") from None
        finally:
            raw.clear()

    def reply(value):
        return JSONResponse(value, headers={"Cache-Control": "no-store"})

    async def cursor_models(selected, context):
        if cursor_catalog is None:
            raise HTTPException(501, "Cursor API keys are unavailable.")
        if context["provider_account_id"] not in (None, "default"):
            return await cursor_catalog(selected, session=context)
        return await cursor_catalog(selected)

    async def model_selection(backend, store, codex_store, session=None):
        if backend not in {"codex", "claude", "opencode", "cursor", "gemini"}:
            raise HTTPException(400, "Unsupported custom endpoint.")
        if backend == "codex":
            if codex_store is None: raise HTTPException(501, "Custom model settings are unavailable.")
            selected = await asyncio.to_thread(codex_store.for_session, session, include_key=True) if session else await asyncio.to_thread(codex_store.selection, include_key=True, include_revision=True)
        else:
            selected = await asyncio.to_thread(store.for_session, session) if session else await asyncio.to_thread(store.read, backend)
        if not selected or not selected.get("api_key"):
            raise HTTPException(409, "Connect a custom API first.")
        return selected

    @router.get("/api/admin/provider-models/{backend}")
    async def models(backend: str, request: Request, session_id: str | None = None):
        authorize(request)
        store, codex_store, session, context = request_scope(backend, request, session_id)
        selected = await model_selection(backend, store, codex_store, session)
        if backend == "cursor":
            result = await cursor_models(selected, context)
        elif backend == "gemini":
            from gemini_api import catalog, model_options
            result = await asyncio.to_thread(catalog, selected)
            result["models"] = model_options(selected, result["models"])
        else:
            result = await asyncio.to_thread(endpoint_model_catalog, selected, protocol=selected.get("protocol", "responses"))
        # Fence a settings read that raced replacement/forget. Session bindings
        # deliberately remain usable independently of the current settings.
        if not session_id:
            current = await model_selection(backend, store, codex_store)
            if (current.get("credential_id"), current.get("revision")) != (selected.get("credential_id"), selected.get("revision")):
                raise HTTPException(409, "Endpoint settings changed. Refresh and try again.")
        if backend == "codex":
            codex_store.cache_catalog(selected, result)
        else:
            result["models"] = store.remember_catalog(backend, selected, result)
        model = selected.get("model")
        if backend == "gemini":
            from gemini_api import default_model, model_options
            model = default_model(selected)
            result["models"] = model_options(selected, result["models"])
        return reply({"backend": backend, "revision": selected.get("credential_id") if backend == "codex" else selected["revision"],
                      "check_available": backend in {"claude", "opencode", "gemini"},
                      "models": result["models"], "default_model": model, "discovery_status": result["discovery_status"]})

    @router.post("/api/admin/provider-models/{backend}/check")
    async def check_model(backend: str, request: Request):
        authorize(request)
        store, codex_store, _, context = request_scope(backend, request)
        if backend not in {"claude", "opencode", "gemini"}:
            raise HTTPException(400, "Use this provider's native model check.")
        payload = await body(request)
        if set(payload) != {"model", "expected_revision"}:
            raise HTTPException(400, "Provide model and saved revision only.")
        model = validate_model(payload["model"])
        if not model or model == "auto":
            raise HTTPException(400, "Choose an explicit model for this check.")
        selected = await model_selection(backend, store, codex_store)
        if selected["revision"] != revision(payload["expected_revision"]):
            raise HTTPException(409, "Endpoint settings changed. Refresh and try again.")
        if operation_lock(backend, context["provider_account_id"]).locked():
            raise HTTPException(409, "An endpoint operation is already in progress.")
        async with operation_lock(backend, context["provider_account_id"]):
            if (await model_selection(backend, store, codex_store))["revision"] != selected["revision"]:
                raise HTTPException(409, "Endpoint settings changed. Refresh and try again.")
            # Explicit, single-shot text request. Never changes saved model,
            # login readiness, credentials or a chat; no project/tool access.
            result = await check({**selected, "model": model})
            current = await model_selection(backend, store, codex_store)
            if current["revision"] != selected["revision"]:
                raise HTTPException(409, "Endpoint settings changed. Refresh and try again.")
            with store.lock:
                store.model_checks[(backend, selected["revision"], model)] = (time.monotonic(), result)
                while len(store.model_checks) > 512:
                    store.model_checks.pop(next(iter(store.model_checks)))
        return reply({"backend": backend, "revision": selected["revision"], "model": model,
                      "status": result, "scope": "text_request"})

    @router.put("/api/admin/provider-models/{backend}")
    async def default_model(backend: str, request: Request):
        authorize(request)
        store, codex_store, _, context = request_scope(backend, request)
        payload = await body(request)
        if set(payload) != {"model", "expected_revision"}: raise HTTPException(400, "Provide model and saved revision only.")
        model = validate_model(payload["model"]) if payload["model"] is not None else None
        selected = await model_selection(backend, store, codex_store)
        if backend == "codex":
            if not codex_set_model: raise HTTPException(501, "Custom model settings are unavailable.")
            if context["provider_account_id"] not in (None, "default"):
                return reply(await codex_set_model(model, payload["expected_revision"], session=context))
            return reply(await codex_set_model(model, payload["expected_revision"]))
        async with operation_lock(backend, context["provider_account_id"]):
            # No new credential check: only the default changes, and the previous
            # check time/result must remain honest. Existing snapshots are untouched.
            def save_model():
                with store.lock:
                    current = store.read(backend)
                    if current["revision"] != revision(payload["expected_revision"]):
                        raise HTTPException(409, "Endpoint settings changed. Refresh and try again.")
                    if not current.get("configured"):
                        raise HTTPException(409, "Connect a custom API first.")
                    # A saved, unverified connection can choose its first model.
                    # This write does not verify it or make it usable by chats;
                    # the explicit /check operation must still succeed.
                    value = {key: current[key] for key in ("base_url", "api_key", "protocol", "auth_header")}
                    saved = store.write(backend, current["revision"], {**value, "model": model, "expected_revision": current["revision"]}, current["last_result"], checked_at=current["checked_at"])
                    cached = store.catalog_cache.get((backend, current["revision"]))
                    if cached:
                        store.remember_catalog(backend, saved, {"models": cached[1],
                            "discovery_status": store.catalog_status.get((backend, current["revision"]), "unavailable")})
                    # This operation changes only the default, not credentials,
                    # endpoint or protocol. Preserve still-fresh observations.
                    for (source_backend, source_revision, source_model), evidence in list(store.model_checks.items()):
                        if source_backend == backend and source_revision == current["revision"]:
                            store.model_checks[(backend, saved["revision"], source_model)] = evidence
                    while len(store.model_checks) > 512:
                        store.model_checks.pop(next(iter(store.model_checks)))
                    effective_model = saved["model"]
                    if backend == "gemini":
                        from gemini_api import default_model as gemini_default_model
                        effective_model = gemini_default_model(saved)
                    return {"backend": backend, "revision": saved["revision"], "default_model": effective_model}
            return reply(await asyncio.to_thread(save_model))

    @router.get("/api/admin/provider-accounts/{backend}")
    async def native_account(backend: str, request: Request):
        authorize(request)
        if backend not in {"claude", "cursor", "opencode"}:
            raise HTTPException(400, "Unsupported CLI account.")
        account_id = request.query_params.get("provider_account_id")
        if account_id not in (None, "default"):
            if named_account is None:
                raise HTTPException(409, "This CLI account is unavailable.")
            return reply(await named_account(backend, account_id))
        return reply(await asyncio.to_thread(account, backend))

    @router.get("/api/admin/provider-connections/{backend}")
    async def status(backend: str, request: Request):
        authorize(request)
        backend_name(backend)
        store, _, _, _ = request_scope(backend, request)
        return reply(await asyncio.to_thread(store.public, backend))

    @router.put("/api/admin/provider-connections/{backend}")
    @router.delete("/api/admin/provider-connections/{backend}")
    @router.post("/api/admin/provider-connections/{backend}/check")
    async def change(backend: str, request: Request):
        authorize(request)
        backend_name(backend)
        store, _, _, context = request_scope(backend, request)
        payload = await body(request)
        expected = revision(payload.get("expected_revision"))
        if operation_lock(backend, context["provider_account_id"]).locked():
            raise HTTPException(409, "An endpoint operation is already in progress.")
        async with operation_lock(backend, context["provider_account_id"]):
            current = await asyncio.to_thread(store.read, backend)
            if current["revision"] != expected:
                raise HTTPException(409, "Endpoint settings changed. Refresh and try again.")
            if request.method != "PUT" and set(payload) != {"expected_revision"}:
                raise HTTPException(400, "Only the saved revision is accepted.")
            if request.method == "DELETE":
                return reply(await asyncio.to_thread(store.write, backend, expected, None))
            selected = selection(backend, payload) if request.method == "PUT" else (
                {key: current[key] for key in ("base_url", "api_key", "model", "protocol", "auth_header", "expected_revision")}
                if current["configured"] else None)
            if selected is None:
                raise HTTPException(409, "Save an endpoint before checking it.")
            try:
                if backend == "cursor":
                    discovered = await cursor_models(selected, context)
                    result = "cli_update_required" if discovered.get("cli_update_required") else "verified" if discovered["discovery_status"] == "ready" and discovered["models"] else "connection_failed"
                else:
                    result = await check(selected)
                # Public catalogs cannot authenticate a key. Keep a private,
                # explicitly unverified setup so the client can list models
                # before choosing one for a subsequent explicit check.
                pending_model = result == "model_required" and not selected.get("model") and backend != "cursor"
                if request.method == "PUT" and result != "verified" and not pending_model:
                    return reply({"ok": False, "status": result})
                configuration = await asyncio.to_thread(store.write, backend, expected, selected, result)
                if backend == "cursor" and result == "verified":
                    store.catalog_cache[(backend, configuration["revision"])] = (time.monotonic(), discovered["models"])
                return reply({"ok": result == "verified", "status": result, "configuration": configuration})
            finally:
                selected.clear()
                current.clear()
                payload.clear()

    return router
