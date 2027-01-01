"""Explicit custom Responses endpoints for the native Codex runtime."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import uuid
import time
import httpx
from urllib.parse import urlsplit, urlunsplit
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request as URLRequest, build_opener

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from codex_auth import validate_api_key
from codex_app_server import CodexAppServerManager, decline_server_request
from codex_side_question import isolated_config, _verify_isolated_protocol as _verify_protocol
from side_questions import isolated_environment, run_isolated_command


PROVIDER_ID = "agentsdock_custom"
ENV_KEY = "AGENTSDOCK_CODEX_PROVIDER_API_KEY"
MAX_BODY_BYTES = 16 * 1024
MAX_SUMMARY_CAPABILITIES_BYTES = 192 * 1024
MAX_MODEL_CATALOG_BYTES = 384 * 1024
MODEL_CATALOG_TTL_SECONDS = 300
TEST_TIMEOUT_SECONDS = 45
TEST_TOOL = "agentsdock_compatibility_ping"
TEST_INSTRUCTIONS = (
    "You are checking basic Codex compatibility. Follow only the current check prompt. "
    "The only permitted tools are update_plan and agentsdock_compatibility_ping. "
    "Do not access files, execute commands, browse, or use integrations."
)
TEST_PROMPT = (
    "Perform this basic compatibility check only. First call update_plan with one "
    "completed step named Compatibility check. Then call agentsdock_compatibility_ping "
    "exactly once with an empty object. Reply with exactly the token returned by that "
    "tool, without formatting. Do not use any other tools."
)
SUMMARY_TEST_PROMPT = (
    "Without using any tools, compare 17 times 23 with 19 times 21. "
    "Work out which product is larger, then answer in one short sentence."
)
EFFORT_OPTIONS = [{"value": value, "label": label} for value, label in (
    ("none", "None"), ("minimal", "Minimal"), ("low", "Low"), ("medium", "Medium"),
    ("high", "High"), ("xhigh", "Extra high"), ("max", "Max"), ("ultra", "Ultra"))]


def model_capability(value: dict | None = None) -> dict:
    """Bound public capability metadata without inferring endpoint support."""
    value = value or {}
    supported = value.get("reasoning_supported")
    supported = supported if isinstance(supported, bool) else None
    efforts = value.get("reasoning_efforts")
    allowed = {option["value"] for option in EFFORT_OPTIONS}
    efforts = [effort.get("effort") if isinstance(effort, dict) else effort for effort in efforts] if isinstance(efforts, list) else []
    efforts = list(dict.fromkeys(effort for effort in efforts if isinstance(effort, str) and effort in allowed)) if isinstance(efforts, list) else []
    if supported is False:
        efforts = []
    summary_supported = value.get("reasoning_summary_supported")
    return {"kind": "chat" if value.get("kind") == "chat" else "unknown",
        "compatibility": value.get("compatibility") if value.get("compatibility") in {"verified", "unsupported"} else "unverified",
        "reasoning_efforts": efforts, "reasoning_supported": True if efforts else supported,
        "reasoning_summary_supported": summary_supported if isinstance(summary_supported, bool) else None}


def runtime_effort(selected: dict, catalog: dict, requested: object) -> str:
    """Never inherit normal-account defaults or invent endpoint capabilities."""
    capability = model_capability(catalog.get("model_capabilities", {}).get(selected.get("model")))
    return requested if isinstance(requested, str) and requested in capability["reasoning_efforts"] else ""


def runtime_summary(selected: dict, catalog: dict) -> str:
    """Request summaries only with separate, explicit endpoint/model evidence."""
    capability = model_capability(catalog.get("model_capabilities", {}).get(selected.get("model")))
    return "auto" if capability["reasoning_summary_supported"] is True else "none"


def turn_overrides(model: str, effort: str = "", *, summary: str = "none") -> dict:
    # Null turn.effort means inherit. Replacing the native collaboration settings
    # explicitly clears both a configured effort and an earlier turn's effort.
    # Native default mode preserves the thread's base/developer instructions.
    return {"model": model, "summary": "auto" if summary == "auto" else "none", "collaborationMode": {"mode": "default", "settings": {
        "model": model, "reasoning_effort": effort or None, "developer_instructions": None}},
        **({"effort": effort} if effort else {})}


def discovered_model_capability(entry: dict, model: str, native_models: dict | None = None) -> dict | None:
    """Exclude affirmative non-chat evidence; unfamiliar IDs remain usable."""
    non_chat = {"embedding", "embeddings", "rerank", "reranking", "moderation", "image-generation",
        "text-to-image", "image", "text-to-speech", "speech-to-text", "transcription", "tts", "video-generation"}
    chat = {"chat", "chat-completion", "chat-completions", "text-generation", "responses", "conversation", "llm"}
    declared = {str(entry.get(key) or "").lower().replace("_", "-") for key in ("type", "task", "kind")}
    if declared & non_chat and not declared & chat:
        return None
    name = model.lower().rsplit("/", 1)[-1]
    if not declared & chat and re.match(r"^(?:text-embedding(?:-|$)|(?:omni-|text-)?moderation(?:-|$)|dall-e(?:-|$)|gpt-image(?:-|$)|whisper(?:-|$)|tts(?:-|$)|(?:text-)?rerank(?:-|$)|sora(?:-|$))", name):
        return None
    capabilities = entry.get("capabilities") if isinstance(entry.get("capabilities"), dict) else {}
    architecture = entry.get("architecture") if isinstance(entry.get("architecture"), dict) else {}
    outputs = entry.get("output_modalities", architecture.get("output_modalities"))
    if not declared & chat and isinstance(outputs, list) and outputs and all(
        isinstance(output, str) and output in {"image", "audio", "video", "embedding", "embeddings"}
        for output in outputs
    ):
        return None
    reasoning = entry.get("reasoning") if isinstance(entry.get("reasoning"), dict) else {}
    supported = entry.get("reasoning_supported", entry.get("supports_reasoning", capabilities.get("reasoning", reasoning.get("supported"))))
    effort_fields = [(source, key) for source, keys in (
        (entry, ("supported_reasoning_efforts", "reasoning_efforts", "supported_reasoning_levels")),
        (capabilities, ("supported_reasoning_efforts", "reasoning_efforts", "supported_reasoning_levels")),
        (reasoning, ("efforts", "supported_reasoning_levels")),
    ) for key in keys]
    efforts = next((source[key] for source, key in effort_fields if key in source), [])
    explicit_reasoning = (any(key in source for source, key in effort_fields)
        or any(key in entry for key in ("reasoning_supported", "supports_reasoning"))
        or "reasoning" in capabilities or "supported" in reasoning)
    if not explicit_reasoning and entry.get("owned_by") == "openai" and entry.get("mode") == "responses":
        # An explicitly OpenAI Responses model may use its installed native
        # model's effort choices. This does not verify gateway compatibility.
        native_entries = native_models.get("models") if isinstance(native_models, dict) else None
        native_name = model.rsplit("/", 1)[-1]
        native_model = next((item for item in native_entries
            if isinstance(item, dict) and item.get("slug") == native_name), None) if isinstance(native_entries, list) else None
        if native_model:
            efforts = native_model.get("supported_reasoning_levels", [])
    summary_supported = entry.get("reasoning_summary_supported", entry.get("supports_reasoning_summary_parameter",
        capabilities.get("reasoning_summary", reasoning.get("summary_supported"))))
    return model_capability({"kind": "chat" if declared & chat else "unknown",
        "reasoning_supported": supported, "reasoning_efforts": efforts,
        "reasoning_summary_supported": summary_supported})


def validate_model(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 256 or any(ord(char) < 33 or ord(char) > 126 for char in value.strip()):
        raise HTTPException(400, "Enter a model ID without whitespace or control characters.")
    return value.strip()


def validate_selection(value: object, *, require_key: bool = True) -> dict:
    fields = {"base_url", "api_key"} if require_key else {"base_url"}
    if not isinstance(value, dict) or not fields.issubset(value) or set(value) - fields - {"model"}:
        raise HTTPException(400, "Provide the endpoint and a fresh provider API key.")
    base, model = value.get("base_url"), value.get("model")
    if not isinstance(base, str) or not 1 <= len(base.strip()) <= 2048:
        raise HTTPException(400, "Enter a valid provider base URL.")
    base = base.strip().rstrip("/")
    if any(ord(char) < 33 or ord(char) > 126 for char in base) or "\\" in base:
        raise HTTPException(400, "Enter a valid provider base URL.")
    try:
        url = urlsplit(base)
        port = url.port
        valid = bool(url.hostname) and url.scheme in {"https", "http"} and url.username is None and url.password is None and not url.query and not url.fragment
        valid = valid and (url.scheme == "https" or url.hostname in {"localhost", "127.0.0.1", "::1"})
        valid = valid and not url.path.lower().endswith(("/responses", "/chat/completions"))
        if port is not None and not 1 <= port <= 65535:
            valid = False
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(400, "Use an HTTPS base URL, or HTTP on loopback, without credentials, query, fragment or an API operation suffix.")
    result = {"base_url": urlunsplit((url.scheme.lower(), url.netloc.lower(), url.path, "", ""))}
    if model is not None:
        result["model"] = validate_model(model)
    if require_key:
        result["api_key"] = validate_api_key({"api_key": value["api_key"]})
    return result


def binding(selection: dict) -> str:
    return hashlib.sha256(json.dumps([selection["base_url"]], separators=(",", ":")).encode()).hexdigest()


def legacy_binding(selection: dict) -> str | None:
    model = selection.get("legacy_model") or selection.get("model")
    return hashlib.sha256(json.dumps([selection["base_url"], model], separators=(",", ":")).encode()).hexdigest() if model else None


def catalog_key(selected: dict) -> str:
    return hashlib.sha256((selected["base_url"] + "\0" + selected["api_key"]).encode()).hexdigest()


def session_choice(value) -> str:
    choice = "default" if value is None else value
    if not isinstance(choice, str) or choice not in {"default", "custom"}:
        raise HTTPException(400, "Codex provider must be default or custom.")
    return choice


RUNTIME_FIELDS = ("codex_provider", "codex_provider_revision", "codex_provider_binding", "model", "effort", "_codex_provider_removed")


def context_has_encrypted_items(path: Path | None) -> bool | None:
    """Inspect one native rollout without exposing or modifying its contents.

    Native compaction replaces model-visible history, while the original
    timeline stays on disk. Unknown/legacy checkpoints and rollbacks are
    deliberately inconclusive; they must not authorize a ciphertext handoff.
    """
    if path is None:
        return None

    def encrypted(value):
        if isinstance(value, dict):
            return bool(value.get("encrypted_content")) or any(encrypted(item) for item in value.values())
        return isinstance(value, list) and any(encrypted(item) for item in value)

    found: bool | None = False
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                record = json.loads(line)
                payload = record.get("payload")
                if record.get("type") == "compacted":
                    replacement = payload.get("replacement_history") if isinstance(payload, dict) else None
                    found = encrypted(replacement) if isinstance(replacement, list) else None
                elif record.get("type") == "response_item" and encrypted(payload):
                    found = True
                elif (record.get("type") == "event_msg" and isinstance(payload, dict)
                      and payload.get("type") == "thread_rolled_back"):
                    found = None
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return found


def requested_session(session: dict) -> dict:
    """Desired runtime is separate from the owner of an in-flight turn."""
    pending = session.get("_codex_provider_pending")
    return {**session, **pending} if isinstance(pending, dict) else dict(session)


def runtime_selection(session: dict) -> dict:
    selected = {key: session.get(key) for key in RUNTIME_FIELDS}
    selected["codex_provider"] = session_choice(selected["codex_provider"])
    if selected["codex_provider"] == "default":
        selected.update(codex_provider_revision=None, codex_provider_binding=None, _codex_provider_removed=None)
    return selected


def connection_identity(session: dict) -> tuple:
    """The process owning a custom route is scoped to its credential revision."""
    provider = session_choice(session.get("codex_provider"))
    if provider == "default":
        return (provider,)
    return (provider, session.get("codex_provider_revision"), session.get("codex_provider_binding"),
            bool(session.get("_codex_provider_removed")))


def apply_selection(session: dict, desired: dict) -> None:
    session.update(runtime_selection(desired))
    session.pop("_codex_provider_pending", None)
    session.pop("_codex_provider_pending_reason", None)
    session.pop("_codex_provider_context", None)


def reconcile_unchanged_connection(session: dict) -> bool:
    if not isinstance(session.get("_codex_provider_pending"), dict):
        return False
    requested = requested_session(session)
    if connection_identity(requested) != connection_identity(session):
        return False
    # Model and effort configure the next turn on the existing native owner.
    # A separate archive journal may still hold interrupted restoration work.
    apply_selection(session, requested)
    return True


class ProviderStore:
    """Atomic metadata pointer plus private, endpoint-bound credential records."""
    def __init__(self, root: Path, *, account_home=None, parent=None, account_id=None):
        self.root = root
        self.account_home = account_home
        self.parent = parent
        self.account_id = account_id
        self._accounts = {}
        self.lock = threading.RLock()
        self._catalogs: dict[str, dict] = {}
        self._saved_catalogs: dict[str, dict] = {}
        self._model_capabilities: dict[str, dict[str, dict]] = {}
        self._summary_capabilities: dict[str, dict[str, bool]] = {}
        self._public_selections: dict[str, dict] = {}
        self._revision_catalog_keys: dict[str, str] = {}

    def scoped(self, session: dict | None):
        account_id = (session or {}).get("provider_account_id")
        if not account_id or account_id == "default" or self.account_id == account_id:
            return self
        if self.account_home is None:
            raise HTTPException(409, "This Codex account is unavailable.")
        home = self.account_home(session)
        with self.lock:
            if account_id not in self._accounts:
                self._accounts[account_id] = ProviderStore(home / ".agentsdock-codex-provider",
                    parent=self, account_id=account_id)
            return self._accounts[account_id]

    def forget_account(self, account_id: str):
        with self.lock:
            self._accounts.pop(account_id, None)

    def thread_account(self, thread_id: str):
        root = self.parent or self
        with root.lock:
            record = root._read("account-" + self._binding_name(thread_id))
            return record.get("provider_account_id") if record else None

    def _directory(self, *, create=False):
        if self.root.is_symlink() or self.root.parent.is_symlink():
            raise HTTPException(503, "Provider credential storage is unavailable.")
        if create:
            self.root.mkdir(mode=0o700, parents=self.parent is None, exist_ok=True)
        if self.root.exists():
            info = self.root.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise HTTPException(503, "Provider credential storage must be private to the server user.")

    def _read(self, name: str, *, max_bytes=MAX_BODY_BYTES) -> dict | None:
        self._directory()
        try:
            fd = os.open(self.root / name, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError:
            raise HTTPException(503, "Provider credential storage is unavailable.") from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > max_bytes:
                raise ValueError("unsafe credential file")
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
                value = json.load(stream)
            if not isinstance(value, dict):
                raise ValueError("invalid record")
            return value
        finally:
            os.close(fd)

    def _atomic(self, name: str, value: dict):
        self._directory(create=True)
        target = self.root / name
        if target.is_symlink():
            raise HTTPException(503, "Provider credential storage is unavailable.")
        fd, temporary = tempfile.mkstemp(prefix=".write-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            # replace is the commit point; durability failure must not make
            # save delete the credential now selected by the metadata pointer.
            durable = False
            with suppress(OSError):
                directory = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(directory)
                    durable = True
                finally:
                    os.close(directory)
            return durable
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)

    def selection(self, *, include_key=False, revision: str | None = None, include_revision=False) -> dict | None:
        with self.lock:
            try:
                metadata = self._read("settings.json") or {}
                identifier = revision or metadata.get("credential_id")
                if not identifier:
                    return None
                if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
                    raise ValueError("invalid credential identity")
                credential = self._read("credential-" + identifier + ".json")
                if not credential:
                    raise ValueError("missing credential")
                source = metadata if identifier == metadata.get("credential_id") else credential
                selected = validate_selection({name: source[name] for name in ("base_url", "model") if name in source}, require_key=False)
                legacy_model = credential.get("legacy_model") or source.get("model")
                if legacy_model:
                    selected["legacy_model"] = validate_model(legacy_model)
                if not credential.get("binding") or credential.get("binding") not in (binding(selected), legacy_binding(selected)):
                    raise ValueError("credential binding mismatch")
                key = validate_api_key({"api_key": credential.get("api_key")})
                if self._epoch(credential) < self._epoch(metadata, settings=True):
                    current_id = metadata.get("credential_id")
                    current = self._read("credential-" + current_id + ".json") if isinstance(current_id, str) and re.fullmatch(r"[0-9a-f]{32}", current_id) else None
                    if not (current and metadata.get("connection_verified") is True
                            and selected["base_url"] == metadata.get("base_url") and key == current.get("api_key")):
                        raise HTTPException(409, "This chat's API connection is disconnected. Reconnect its original endpoint and API key in My Agents, then retry.")
                self._public_selections[identifier] = {**selected, "credential_id": identifier}
                self._revision_catalog_keys[identifier] = catalog_key({**selected, "api_key": key})
                if include_key:
                    selected["api_key"] = key
                if include_revision or revision:
                    selected["credential_id"] = identifier
                if not include_revision and revision is None:
                    selected.pop("legacy_model", None)
                return selected
            except HTTPException as exc:
                if exc.status_code == 409:
                    raise
                raise HTTPException(503, "Saved provider settings or credentials are unavailable.") from None
            except Exception:
                raise HTTPException(503, "Saved provider settings or credentials are unavailable.") from None

    @staticmethod
    def _epoch(record: dict, *, settings=False) -> int:
        # Empty legacy settings mean Forget already happened. Existing legacy
        # credential files belong to epoch zero and cannot be resurrected.
        value = record.get("connection_epoch", 1 if settings and not record.get("credential_id") else 0)
        if type(value) is not int or not 0 <= value < 2**53 - 1:
            raise ValueError("invalid connection epoch")
        return value

    def status(self, *, available=True) -> dict:
        with self.lock:
            selected = self.selection(include_revision=True)
            metadata = self._read("settings.json") or {}
        evidence = {"connection_verified": True} if selected and metadata.get("credential_id") == selected.get("credential_id") and metadata.get("connection_verified") is True else {}
        return {"available": available, "configured": selected is not None,
            "base_url": selected["base_url"] if selected else None,
            "model": selected.get("model") if selected else None,
            "credential_id": selected.get("credential_id") if selected else None,
            "has_api_key": selected is not None, "wire_api": "responses", **evidence}

    def for_session(self, session: dict, *, include_key=False) -> dict | None:
        if session_choice(session.get("codex_provider")) == "default":
            return None
        if session.get("_codex_provider_removed"):
            raise HTTPException(409, "Configure the custom Codex endpoint before using this chat.")
        revision = session.get("codex_provider_revision")
        selected = self.selection(include_key=include_key, revision=revision, include_revision=True)
        if selected is None:
            raise HTTPException(409, "Configure the custom Codex endpoint before using this chat.")
        if session.get("codex_provider_binding") not in (None, binding(selected), legacy_binding(selected)):
            raise HTTPException(409, "This conversation belongs to another Codex endpoint. Start a new Codex chat, or restore its original endpoint.")
        model = session.get("model") or selected.get("model") or self.cached_catalog(selected).get("default_model")
        if not model and (session.get("codex_thread_id") or session.get("session_id")):
            # Preserve the old inferred choice for an already-started thread;
            # never offer that arbitrary first-row default to new chats.
            previous = self._saved_model_catalog(selected)
            model = previous.get("legacy_default_model") or previous.get("default_model")
        if model:
            selected["model"] = validate_model(model)
        return selected

    def control(self, session: dict, *, available=True, summary=False) -> dict:
        requested = requested_session(session)
        pending = isinstance(session.get("_codex_provider_pending"), dict) and connection_identity(requested) != connection_identity(session)
        requested_provider = session_choice(requested.get("codex_provider"))
        def endpoint(value):
            if session_choice(value.get("codex_provider")) != "custom" or value.get("_codex_provider_removed"):
                return None
            try:
                selected = self._public_selections.get(value.get("codex_provider_revision")) or self.for_session(value)
                return selected.get("base_url") if selected else None
            except HTTPException:
                return None
        return {"pending": pending,
            "pending_reason": session.get("_codex_provider_pending_reason") if pending else None,
            "requested_provider": requested_provider,
            "active_provider": session_choice(session.get("codex_provider")),
            "requested_model": requested.get("model"), "requested_effort": requested.get("effort"),
            # The next-turn picker must use the requested endpoint's catalog,
            # while active runtime fields continue describing running work.
            # Avoid duplicating the active catalog on ordinary session events.
            "requested_catalog": self.catalog(available=available, session=requested, summary=summary)
                if pending and requested_provider == "custom" else None,
            "requested_base_url": endpoint(requested), "active_base_url": endpoint(session)}

    def registration(self, *, include_key=False) -> dict | None:
        # A damaged optional endpoint must not prevent normal Codex startup.
        # Custom chat admission and the admin status route still fail closed.
        try:
            return self.selection(include_key=include_key, include_revision=True)
        except HTTPException:
            return None

    def catalog(self, *, available: bool, session: dict | None = None, summary=False) -> dict:
        try:
            # Immutable revisions permit public projections to reuse validated
            # metadata without reopening credential files for every event.
            selected = self._public_selections.get(session.get("codex_provider_revision")) if session else None
            selected = selected or (self.for_session(session) if session is not None else self.registration())
            if selected and session and not selected.get("model") and (session.get("codex_thread_id") or session.get("session_id")):
                previous = self._saved_model_catalog(selected)
                selected = {**selected, "model": session.get("model") or previous.get("legacy_default_model") or previous.get("default_model")}
        except HTTPException:
            selected = None
        result = {"configured": selected is not None, "available": available and selected is not None,
            "model": selected.get("model") if selected else None,
            "base_url": selected["base_url"] if selected else None,
            "credential_id": selected.get("credential_id") if selected else None,
            **(self.cached_catalog(selected) if selected else {"models": [], "efforts": [],
                "model_efforts": {}, "model_capabilities": {}, "default_model": "", "default_effort": ""})}
        if summary:
            result.pop("models", None)
            result.pop("model_efforts", None)
            result.pop("model_capabilities", None)
        return result

    def cached_catalog(self, selected: dict | None = None) -> dict:
        with self.lock:
            if selected is None:
                selected = self.registration(include_key=True)
            identifier = (selected or {}).get("credential_id")
            if selected and "api_key" not in selected and identifier not in self._revision_catalog_keys:
                selected = self.selection(include_key=True, revision=selected.get("credential_id"))
            key = (catalog_key(selected) if "api_key" in selected else self._revision_catalog_keys.get(identifier)) if selected else None
            cached = self._catalogs.get(key)
            if cached is None:
                cached = self._saved_model_catalog(selected)
            capabilities = {model["value"]: model_capability(cached.get("model_capabilities", {}).get(model["value"]))
                for model in cached.get("models", [])}
            for model, evidence in self._model_capabilities.get(key, {}).items():
                capabilities[model] = model_capability({**capabilities.get(model, {}), **evidence})
            for model, supported in self._saved_summary_capabilities(selected).items():
                capabilities[model] = model_capability({**capabilities.get(model, {}), "reasoning_summary_supported": supported})
            if selected and selected.get("model"):
                capabilities.setdefault(selected["model"], model_capability())
            age = time.time() - cached.get("fetched_at", 0)
            return {"models": cached.get("models", []), "efforts": [],
                "discovery_status": cached.get("discovery_status", "unavailable") if 0 <= age < MODEL_CATALOG_TTL_SECONDS else "unavailable",
                "model_efforts": {model: [option for option in EFFORT_OPTIONS if option["value"] in capability["reasoning_efforts"]]
                    for model, capability in capabilities.items()},
                "model_capabilities": capabilities,
                "default_model": (selected or {}).get("model") or "",
                "default_effort": ""}

    def cache_catalog(self, selected: dict, catalog: dict):
        with self.lock:
            previous = self._saved_model_catalog(selected)
            legacy_default = previous.get("legacy_default_model") or (previous.get("default_model") if not selected.get("model") else None)
            status = catalog.get("discovery_status", "ready")
            if status not in {"ready", "empty", "partial"}:
                # Retain only this credential's previous inventory on failure.
                catalog = {**previous, "discovery_status": status}
            models = catalog.get("models", [])
            self._catalogs[catalog_key(selected)] = {"models": models,
                "fetched_at": time.time(), "discovery_status": status,
                "model_capabilities": {model["value"]: model_capability(catalog.get("model_capabilities", {}).get(model["value"])) for model in models},
                "default_model": catalog.get("default_model", ""), "legacy_default_model": legacy_default}
            self._save_model_catalog(selected, self._catalogs[catalog_key(selected)])
            # Apply fresh explicit denials when discovery completes, rather
            # than letting old metadata veto a later successful model check.
            denials = {model["value"]: False for model in models
                if catalog.get("model_capabilities", {}).get(model["value"], {}).get("reasoning_summary_supported") is False}
            if denials:
                self._cache_summary_capabilities(selected, denials)

    def refresh_catalog(self, *, force: bool = False) -> None:
        selected = self.registration(include_key=True)
        if not selected:
            return
        with self.lock:
            cached = self._catalogs.get(catalog_key(selected)) or self._saved_model_catalog(selected)
            age = time.time() - cached.get("fetched_at", 0)
            if not force and 0 <= age < MODEL_CATALOG_TTL_SECONDS:
                return
        result = endpoint_model_catalog(selected)
        current = self.registration(include_key=True)
        if current and current.get("credential_id") == selected.get("credential_id"):
            self.cache_catalog(selected, result)

    def _save_model_catalog(self, selected: dict, catalog: dict) -> None:
        identifier = selected.get("credential_id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
            return
        saved = self.selection(include_key=True, revision=identifier)
        if not saved or catalog_key(saved) != catalog_key(selected):
            raise HTTPException(409, "The saved endpoint changed. Refresh before discovering models.")
        # Basic-check status and summary observations keep their independent
        # lifetimes. Only the discovered model list and effort choices reload.
        metadata = {**catalog, "model_capabilities": {model: {
            name: value for name, value in capability.items()
            if name not in {"compatibility", "reasoning_summary_supported"}}
            for model, capability in catalog["model_capabilities"].items()}}
        record = {"version": 1, "credential_id": identifier, "binding": binding(saved),
            "catalog_key": catalog_key(saved), "catalog": metadata}
        if len(json.dumps(record, separators=(",", ":")).encode()) > MAX_MODEL_CATALOG_BYTES:
            return
        try:
            self._atomic("model-catalog-" + identifier + ".json", record)
        except (OSError, HTTPException):
            pass
        self._saved_catalogs[identifier] = metadata

    def _saved_model_catalog(self, selected: dict | None) -> dict:
        identifier = (selected or {}).get("credential_id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
            return {}
        if identifier in self._saved_catalogs:
            return self._saved_catalogs[identifier]
        try:
            if identifier not in self._revision_catalog_keys:
                self.selection(revision=identifier)
            expected_key = self._revision_catalog_keys.get(identifier)
            if "api_key" in selected and catalog_key(selected) != expected_key:
                return {}
            record = self._read("model-catalog-" + identifier + ".json", max_bytes=MAX_MODEL_CATALOG_BYTES)
            if record is None:
                self._saved_catalogs[identifier] = {}
                return {}
            catalog = record.get("catalog")
            if (record.get("version") != 1 or record.get("credential_id") != identifier
                    or record.get("binding") != binding(selected)
                    or record.get("catalog_key") != expected_key
                    or not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list)
                    or len(catalog["models"]) > 512 or not isinstance(catalog.get("model_capabilities"), dict)):
                raise ValueError("Invalid saved model catalog")
            models = [{"value": validate_model(model.get("value")), "label": safe_model_label(model.get("label"), validate_model(model.get("value")))}
                for model in catalog["models"]]
            if len({model["value"] for model in models}) != len(models):
                raise ValueError("Duplicate saved model identities")
            capabilities = {model["value"]: model_capability({
                **catalog["model_capabilities"].get(model["value"], {}),
                "compatibility": "unverified", "reasoning_summary_supported": None}) for model in models}
            default_model = catalog.get("default_model") or ""
            if default_model:
                default_model = validate_model(default_model)
            legacy = catalog.get("legacy_default_model")
            result = {"models": models, "model_capabilities": capabilities, "default_model": default_model,
                      "fetched_at": catalog.get("fetched_at", 0) if isinstance(catalog.get("fetched_at", 0), (int, float)) else 0,
                      "discovery_status": catalog.get("discovery_status", "unavailable"),
                      "legacy_default_model": validate_model(legacy) if legacy else None}
            self._saved_catalogs[identifier] = result
            return result
        except Exception:
            # Optional catalog metadata never blocks opening a custom chat.
            return {}

    def cache_model_capability(self, selected: dict, capability: dict):
        """Retain only probe evidence for this exact endpoint/key/model tuple."""
        model = validate_model(selected.get("model"))
        with self.lock:
            records = self._model_capabilities.setdefault(catalog_key(selected), {})
            previous = records.get(model, {})
            cleaned = model_capability({**previous, **capability})
            records[model] = {name: cleaned[name] for name in cleaned
                if name != "reasoning_summary_supported" and (name in previous or name in capability)}
            supported = capability.get("reasoning_summary_supported")
            if isinstance(supported, bool):
                self._cache_summary_capabilities(selected, {model: supported})

    def _cache_summary_capabilities(self, selected: dict, observations: dict[str, bool]) -> None:
        identifier = selected.get("credential_id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
            return
        # Entered, unsaved credentials never create durable evidence.
        # Validate the claimed immutable revision before using its name.
        saved = self.selection(include_key=True, revision=identifier)
        if not saved or catalog_key(saved) != catalog_key(selected):
            raise HTTPException(409, "The saved endpoint changed. Refresh before checking this model.")
        summaries = dict(self._saved_summary_capabilities(saved))
        for model, supported in observations.items():
            summaries.pop(model, None)
            summaries[model] = supported
        while len(summaries) > 512:
            summaries.pop(next(iter(summaries)))
        try:
            self._atomic("summary-capabilities-" + identifier + ".json", {
                "version": 1, "credential_id": identifier, "binding": binding(saved),
                "catalog_key": catalog_key(saved), "models": summaries})
        except (OSError, HTTPException):
            # A successful optional check remains useful for this
            # process even when display metadata cannot be persisted.
            pass
        self._summary_capabilities[identifier] = summaries

    def _saved_summary_capabilities(self, selected: dict | None) -> dict[str, bool]:
        """Private summary evidence belongs to one saved credential revision."""
        identifier = (selected or {}).get("credential_id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
            return {}
        if identifier in self._summary_capabilities:
            return self._summary_capabilities[identifier]
        try:
            record = self._read("summary-capabilities-" + identifier + ".json", max_bytes=MAX_SUMMARY_CAPABILITIES_BYTES)
            if record is None:
                models = {}
            else:
                models = record.get("models")
                if (record.get("version") != 1 or record.get("credential_id") != identifier
                        or record.get("binding") != binding(selected)
                        or record.get("catalog_key") != self._revision_catalog_keys.get(identifier)
                        or not isinstance(models, dict) or len(models) > 512
                        or any(validate_model(model) != model or not isinstance(supported, bool) for model, supported in models.items())):
                    raise ValueError("Invalid summary capability evidence")
            self._summary_capabilities[identifier] = models
            return models
        except Exception:
            # Optional display capability evidence must never prevent a chat or
            # catalog from opening. Credential files retain strict validation.
            return {}

    def revision(self):
        with self.lock:
            return (self._read("settings.json") or {}).get("credential_id")

    def _binding_name(self, thread_id: str) -> str:
        return "thread-" + hashlib.sha256(thread_id.encode()).hexdigest() + ".json"

    def require_thread(self, thread_id: str, selected: dict | None):
        if not thread_id:
            return
        owner = self.thread_account(thread_id)
        if owner is not None and owner != self.account_id:
            raise HTTPException(409, "This conversation belongs to a different Codex account.")
        with self.lock:
            previous = self._read(self._binding_name(thread_id))
            expected = binding(selected) if selected else None
            accepted = {expected}
            if selected:
                accepted.add(legacy_binding(selected))
                accepted.discard(None)
            if (previous or {}).get("binding") not in accepted or (
                previous and previous.get("credential_id") and
                previous["credential_id"] != (selected or {}).get("credential_id")
            ):
                raise HTTPException(409, "This conversation belongs to another Codex endpoint. Start a new Codex chat, or restore its original endpoint.")

    def record_thread(self, thread_id: str, selected: dict | None):
        if self.parent is not None:
            with self.parent.lock:
                owner = self.thread_account(thread_id)
                if owner is not None and owner != self.account_id:
                    raise HTTPException(409, "This conversation belongs to a different Codex account.")
                self.parent._atomic("account-" + self._binding_name(thread_id), {"provider_account_id": self.account_id})
        with self.lock:
            if selected:
                self._atomic(self._binding_name(thread_id), {"binding": binding(selected),
                    "credential_id": selected.get("credential_id")})
            else:
                self._atomic(self._binding_name(thread_id), {"binding": None, "credential_id": None})

    def thread_binding(self, thread_id: str) -> dict:
        """Snapshot rollback metadata without reopening revoked credentials."""
        with self.lock:
            return self._read(self._binding_name(thread_id)) or {"binding": None, "credential_id": None}

    def restore_thread_binding(self, thread_id: str, record: dict) -> None:
        with self.lock:
            self._atomic(self._binding_name(thread_id), record)

    def for_thread(self, thread_id: str, *, include_key=False) -> dict | None:
        with self.lock:
            record = self._read(self._binding_name(thread_id)) or {}
            revision = record.get("credential_id")
            if revision:
                return self.selection(revision=revision, include_key=include_key, include_revision=True)
            if record.get("binding"):
                selected = self.registration(include_key=include_key)
                if selected and record["binding"] in (binding(selected), legacy_binding(selected)):
                    return selected
                raise HTTPException(409, "This conversation's original Codex endpoint is unavailable.")
            return None

    def retain_current(self) -> dict | None:
        """Make the current generation independently readable before replacement."""
        selected = self.selection(include_key=True, include_revision=True)
        if selected:
            previous = self._read("credential-" + selected["credential_id"] + ".json") or {}
            self._atomic("credential-" + selected["credential_id"] + ".json",
                {**selected, "binding": binding(selected), "connection_epoch": self._epoch(previous)})
            for path in self.root.glob("thread-*.json"):
                previous = self._read(path.name) or {}
                if not previous.get("credential_id") and previous.get("binding") and previous["binding"] in (binding(selected), legacy_binding(selected)):
                    self._atomic(path.name, {"binding": binding(selected), "credential_id": selected["credential_id"]})
        return selected

    def save(self, selected: dict):
        with self.lock:
            try:
                self.retain_current()
            except HTTPException:
                # A missing old credential must not prevent an operator from
                # repairing the current selection with a fresh credential.
                pass
            identifier = uuid.uuid4().hex
            credential_name = "credential-" + identifier + ".json"
            epoch = self._epoch(self._read("settings.json") or {}, settings=True)
            self._atomic(credential_name, {**selected, "binding": binding(selected), "connection_epoch": epoch})
            try:
                self._atomic("settings.json", {name: value for name, value in
                    {**selected, "credential_id": identifier, "connection_epoch": epoch}.items() if name != "api_key"})
                # Restored old revisions are authorized by the current verified
                # identity; a later replacement must not reuse cached readiness.
                self._public_selections.clear()
            except BaseException:
                with suppress(OSError):
                    os.unlink(self.root / credential_name)
                raise

    def reset(self):
        with self.lock:
            try:
                self.retain_current()
            except (HTTPException, ValueError, UnicodeError):
                pass
            epoch = self._epoch(self._read("settings.json") or {}, settings=True)
            self._atomic("settings.json", {"connection_epoch": epoch + 1})
            self._public_selections.clear()


def native_config(selected: dict) -> dict:
    return {"model_provider": PROVIDER_ID, **({"model": selected["model"]} if selected.get("model") else {}),
        "model_reasoning_summary": "auto" if selected.get("reasoning_summary") == "auto" else "none",
        "model_providers": {PROVIDER_ID: {"name": "AgentsDock custom endpoint",
            "base_url": selected["base_url"], "env_key": ENV_KEY, "requires_openai_auth": False,
            "wire_api": "responses",
            "supports_websockets": False}},
        "shell_environment_policy.exclude": [ENV_KEY, "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_AUTH_TOKEN"]}


def native_args(selected: dict) -> tuple[str, ...]:
    return config_args(native_config(selected))


def registration_args(selected: dict) -> tuple[str, ...]:
    config = native_config(selected)
    config.pop("model_provider")
    config.pop("model", None)
    # The client merges the dedicated secret exclusion per thread after
    # resolving native profile/project layers for that thread's cwd.
    config.pop("shell_environment_policy.exclude")
    return config_args(config)


def registration_environment(environment: dict, selected: dict) -> dict:
    return native_environment(environment, selected)


def config_args(config: dict) -> tuple[str, ...]:
    # CLI overrides consume TOML, not JSON objects. Primitive and array JSON
    # values are TOML-compatible; maps require separate dotted keys.
    result = []
    def add(name, value):
        if isinstance(value, dict):
            for key, child in value.items():
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key):
                    raise ValueError("unsupported native configuration key")
                # Codex's override parser splits paths itself and retains
                # quotes literally; our fixed schema uses bare safe keys.
                add(name + "." + key, child)
        else:
            result.extend(("-c", name + "=" + json.dumps(value)))
    for name, value in config.items():
        add(name, value)
    return tuple(result)


def native_catalog_without_reasoning_defaults(payload: object) -> dict:
    """Retain native tools/instructions without assuming gateway reasoning support."""
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list) or not 1 <= len(models) <= 512:
        raise ValueError("Native model catalog is unavailable")
    corrected, seen = [], set()
    for model in models:
        if not isinstance(model, dict):
            raise ValueError("Native model catalog is invalid")
        slug = validate_model(model.get("slug"))
        if slug in seen:
            raise ValueError("Native model catalog has duplicate identities")
        seen.add(slug)
        corrected.append({**model,
            "default_reasoning_level": None,
            "default_reasoning_summary": "none",
            # Permit explicit per-turn requests. Endpoint/model evidence gates
            # them in runtime_summary; native or inherited defaults stay off.
            "supports_reasoning_summary_parameter": True,
            "supports_experimental_context": False,
            "multi_agent_reasoning_effort": None,
            # The internal Lite serializer adds reasoning.context regardless
            # of supports_experimental_context. Custom endpoints use Responses.
            "use_responses_lite": False,
        })
    return {"models": corrected}


async def prepare_native_catalog(executable: str, environment: dict, target_path: Path) -> str:
    """Build an owned custom-runtime catalog from this executable's offline metadata."""
    target = Path(target_path).absolute()
    storage = ProviderStore(target.parent)
    try:
        storage._directory(create=True)
        with tempfile.TemporaryDirectory(prefix=".catalog-source-", dir=target.parent) as temporary:
            env = {key: value for key, value in environment.items()
                if key in {"PATH", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR", "PATHEXT"}}
            env.update({"HOME": temporary, "CODEX_HOME": temporary, "TMPDIR": temporary,
                "TMP": temporary, "TEMP": temporary, "RUST_LOG": "off", "OTEL_SDK_DISABLED": "true"})
            config = {**isolated_config(), "cli_auth_credentials_store": "ephemeral",
                "history.persistence": "none", "check_for_update_on_startup": False,
                "analytics.enabled": False, "otel.exporter": "none", "otel.trace_exporter": "none",
                "model_provider": "agentsdock_catalog",
                "model_providers": {"agentsdock_catalog": {"name": "Offline native catalog",
                    "base_url": "http://127.0.0.1:9/v1", "requires_openai_auth": False,
                    "wire_api": "responses", "request_max_retries": 0, "stream_max_retries": 0}}}
            # This existing owned-process helper caps each output stream at
            # 1 MiB and joins cancellation/timeout cleanup before returning.
            raw = await run_isolated_command(
                [executable, *config_args(config), "debug", "models"],
                prompt="", cwd=temporary, env=env, timeout=15,
            )
            catalog = native_catalog_without_reasoning_defaults(json.loads(raw))
            # Reuse the private atomic writer; the catalog contains metadata,
            # never endpoint credentials or the user's native configuration.
            storage._atomic(target.name, catalog)
            return str(target)
    except asyncio.CancelledError:
        raise
    except Exception:
        raise HTTPException(503, "The native Codex model catalog could not be prepared. Update or repair Codex and retry.") from None


def native_environment(environment: dict, selected: dict) -> dict:
    clean = {name: value for name, value in environment.items() if name.upper() not in {
        "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_AUTH_TOKEN", "OPENAI_BASE_URL", "OPENAI_API_BASE",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", ENV_KEY}}
    clean[ENV_KEY] = selected["api_key"]
    clean["RUST_LOG"] = "off"
    return clean


class _NoModelRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def safe_model_label(label, model):
    return label.strip() if isinstance(label, str) and label.strip() and len(label) <= 160 and all(ord(c) >= 32 and ord(c) != 127 for c in label) else model


def endpoint_api_base_url(base: str, protocol: str) -> str:
    """Resolve the API prefix, retaining the gateway's path and saved identity.

    Anthropic settings accept either a root or its /v1 API prefix. AI SDK
    adapters append /messages, unlike Claude Code which appends /v1/messages.
    OpenAI-compatible settings already specify their complete API prefix.
    """
    base = base.rstrip("/")
    return base + "/v1" if protocol == "anthropic" and not base.endswith("/v1") else base


def endpoint_model_catalog(selected: dict, *, protocol="responses") -> dict:
    """Read only this endpoint's inventory. Never use CLI models or infer a default.

    Pagination stays on the original URL; arbitrary next links are never followed.
    Discovery is not an inference/credential verification or a compatibility test.
    """
    base = selected["base_url"].rstrip("/")
    parsed = urlsplit(base)
    router = parsed.scheme == "https" and parsed.netloc in {"openrouter.ai", "eu.openrouter.ai"} and parsed.path in {"/api", "/api/v1"}
    target = (base.removesuffix("/v1") + "/v1/models/user") if router else endpoint_api_base_url(base, protocol) + "/models"
    headers = {"Accept": "application/json", "anthropic-version": "2023-06-01"}
    header = selected.get("auth_header", "bearer")
    headers["x-api-key" if header == "x-api-key" else "Authorization"] = selected["api_key"] if header == "x-api-key" else "Bearer " + selected["api_key"]
    options, capabilities, seen_cursors = [], {}, set()
    total_bytes, deadline, after = 0, time.monotonic() + 10, None
    def result(status):
        return {"models": options, "model_capabilities": capabilities, "discovery_status": status,
                "default_model": selected.get("model") or "", "efforts": [], "default_effort": ""}
    try:
        with httpx.Client(timeout=3, follow_redirects=False, trust_env=False) as client:
            for page in range(5):
                remaining = deadline - time.monotonic()
                if remaining <= 0: return result("partial")
                params = {"limit": 1000} if protocol == "anthropic" and not router else {}
                if after: params["after_id" if protocol == "anthropic" and not router else "after"] = after
                with client.stream("GET", target, headers=headers, params=params, timeout=min(3, remaining)) as response:
                    if response.status_code != 200:
                        if response.status_code in {401, 403}:
                            options.clear(); capabilities.clear()
                            return result("authentication_failed")
                        return result("partial" if options else "unavailable")
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        total_bytes += len(chunk)
                        if total_bytes > 8 * 1024 * 1024 or time.monotonic() > deadline: return result("partial" if options else "unavailable")
                        raw.extend(chunk)
                payload = json.loads(raw)
                entries = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(entries, list): return result("partial" if options else "unavailable")
                for item in entries[:2000]:
                    if not isinstance(item, dict): continue
                    try: model = validate_model(item.get("id"))
                    except HTTPException: continue
                    capability = discovered_model_capability(item, model)
                    if capability is None or model in capabilities: continue
                    declared = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
                    if declared.get("tools") is False or item.get("supports_tools") is False: continue
                    params_supported = item.get("supported_parameters")
                    if isinstance(params_supported, list) and params_supported and "tools" not in params_supported: continue
                    label = safe_model_label(item.get("display_name") or item.get("name"), model)
                    options.append({"value": model, "label": label})
                    capabilities[model] = capability
                    if len(options) >= 512: return result("partial")
                if payload.get("has_more") is not True: return result("ready" if options else "empty")
                cursor = payload.get("last_id") or (entries[-1].get("id") if entries and isinstance(entries[-1], dict) else None)
                if not isinstance(cursor, str) or not 1 <= len(cursor) <= 256 or cursor in seen_cursors: return result("partial")
                seen_cursors.add(cursor); after = cursor
        return result("partial")
    except (httpx.HTTPError, ValueError, TypeError, RecursionError):
        return result("partial" if options else "unavailable")


def discover_models(selected: dict, native_models: dict | None = None) -> dict:
    result = endpoint_model_catalog(selected)
    ready = result["discovery_status"] in {"ready", "partial", "empty"}
    return {**result, "ok": ready, "status": "ready" if ready else "authentication_failed" if result["discovery_status"] == "authentication_failed" else "failed",
            "message": "Endpoint model inventory; model compatibility remains unverified until tested.",
            "model_efforts": {model: [option for option in EFFORT_OPTIONS if option["value"] in capability["reasoning_efforts"]]
                for model, capability in result["model_capabilities"].items()}}


def test_result(status: str) -> dict:
    messages = {"ready": "Basic compatibility checked: native isolated tools and a follow-up response completed. Workspace tools, integrations and reasoning effort settings were not checked.",
        "unsupported": "The endpoint did not accept the Responses protocol required by Codex.",
        "unsupported_parameter": "The endpoint rejected a parameter required by this native Codex request. Check this model's Responses compatibility and supported settings.",
        "authentication_failed": "The endpoint rejected the provider API key.",
        "model_unavailable": "The endpoint did not accept this model ID.",
        "connection_failed": "The connection test could not reach the endpoint or timed out.",
        "inconclusive": "The model did not complete the isolated tool check and follow-up. Compatibility remains unverified.",
        "failed": "The native Codex connection test did not complete. Check the endpoint, model and provider access."}
    return {"ok": status == "ready", "status": status, "message": messages[status]}


def classify_failure(value) -> str:
    # Inspect in memory only; upstream error messages may contain credentials.
    if isinstance(value, (TimeoutError, ConnectionError)):
        return "connection_failed"
    text = str(value).lower()
    if any(marker in text for marker in ("401", "403", "invalid_api_key", "unauthorized", "forbidden", "incorrect api key")):
        return "authentication_failed"
    if any(marker in text for marker in ("model_not_found", "model not found", "unknown model", "model does not exist")):
        return "model_unavailable"
    if any(marker in text for marker in ("unsupported_parameter", "unsupported parameter", "unsupported_value", "unknown parameter", "unrecognized request argument", "unrecognized parameter")) or (
        any(marker in text for marker in ("reasoning.effort", "reasoning effort", "reasoning_effort", "reasoning.summary", "reasoning summary", "reasoning_summary", "tool_choice", "tools[", "tools.", "tool type", "tool format", "custom tool", "freeform"))
        and any(marker in text for marker in ("not supported", "unsupported", "invalid parameter", "invalid value", "unknown field"))
    ):
        return "unsupported_parameter"
    if any(marker in text for marker in ("405", "unsupported protocol", "/responses is not supported", "cannot post /v1/responses")):
        return "unsupported"
    if any(marker in text for marker in ("connection refused", "dns error", "failed to lookup address", "connection timed out", "request timed out", "connection failed:", "error sending request")):
        return "connection_failed"
    return "failed"


async def test_connection(selected: dict, *, executable: str, environment: dict,
                          manager_factory=CodexAppServerManager, verify_protocol=_verify_protocol) -> dict:
    native = None
    opening = None
    checks = {"native_tool_call": False, "tool_roundtrip": False, "continuation": False}
    token = "COMPATIBILITY_" + uuid.uuid4().hex
    ping_count = 0
    unexpected_request = False
    thread = None
    basic_ready = False
    summary_supported = None
    summary_check = "not_checked"

    def observe_summary_failure(error):
        nonlocal summary_supported, summary_check
        failure = str(error).lower()
        if (classify_failure(error) == "unsupported_parameter"
                and any(marker in failure for marker in ("reasoning.summary", "reasoning_summary", "reasoning summary"))):
            summary_supported, summary_check = False, "unsupported"

    def result(status):
        compatibility = ("verified" if status == "ready" else "unsupported"
            if status in {"unsupported", "unsupported_parameter", "model_unavailable"} else "unverified")
        return {**test_result(status), "model": selected["model"], "compatibility": compatibility,
            "scope": "isolated_native_tools_and_continuation", "checks": dict(checks),
            "reasoning_summary_supported": summary_supported, "summary_check": summary_check}

    async def handle_request(request_id, method, params):
        nonlocal ping_count, unexpected_request
        if method == "item/tool/call":
            if (params.get("threadId") == thread and params.get("tool") == TEST_TOOL
                    and params.get("arguments") == {} and ping_count == 0):
                ping_count += 1
                return {"success": True, "contentItems": [{"type": "inputText", "text": token}]}
            unexpected_request = True
            return {"success": False, "contentItems": [{"type": "inputText", "text": "Only the compatibility ping is available."}]}
        unexpected_request = True
        return await decline_server_request(request_id, method, params)

    with tempfile.TemporaryDirectory(prefix="agentsdock-provider-test-") as temporary:
        config = {**isolated_config(), **native_config(selected), "cli_auth_credentials_store": "ephemeral",
            "tools.update_plan.enabled": True, "developer_instructions": TEST_INSTRUCTIONS,
            "log_dir": str(Path(temporary) / "logs"), "sqlite_home": str(Path(temporary) / "db"),
            "history.persistence": "none", "check_for_update_on_startup": False,
            "analytics.enabled": False, "otel.exporter": "none", "otel.trace_exporter": "none"}
        # Connection checks are one explicit attempt; normal chats retain
        # native bounded HTTP/stream recovery for transient failures.
        config["model_providers"][PROVIDER_ID].update(request_max_retries=0, stream_max_retries=0)
        env = native_environment(isolated_environment(environment), selected)
        # A fresh SQLite database paired with the user's Codex home triggers
        # a full history reindex before native initialization can complete.
        # The probe needs only its explicit endpoint/model/key, so isolate its
        # configuration, auth and history together without changing HOME.
        env.update({"CODEX_HOME": temporary, "TMPDIR": temporary, "OTEL_SDK_DISABLED": "true"})
        try:
            async with asyncio.timeout(TEST_TIMEOUT_SECONDS):
                await verify_protocol(executable, temporary, {name: value for name, value in env.items() if name != ENV_KEY})
                config["model_catalog_json"] = await prepare_native_catalog(
                    executable, env, Path(temporary) / "models.json",
                )
                args = config_args(config)
                native = manager_factory(executable, cwd=temporary, env_factory=lambda: env,
                    app_server_args=args, request_timeout=15, lifecycle_timeout=15,
                    server_request_handler=handle_request,
                    sensitive_values=(selected["api_key"],))
                # Env-carried credentials deserve the same diagnostic suppression
                # as native account/login/start, including startup diagnostics.
                native.client._authentication_submitted = True
                # Retain ownership if cancellation races subprocess spawn.
                opening = asyncio.create_task(native.start())
                await asyncio.shield(opening)
                effective = await native.request("config/read", {"includeLayers": False})
                settings = effective.get("config", {})
                provider = settings.get("model_providers", {}).get(PROVIDER_ID, {})
                if settings.get("cli_auth_credentials_store") != "ephemeral" or settings.get("model_provider") != PROVIDER_ID or provider.get("requires_openai_auth") is not False or provider.get("env_key") != ENV_KEY or provider.get("base_url") != selected["base_url"]:
                    return result("failed")
                servers = settings.get("mcp_servers", {})
                if not isinstance(servers, dict):
                    return result("failed")
                config["mcp_servers"] = {name: {"enabled": False} for name in servers}
                thread = await native.start_thread({"ephemeral": True, "cwd": temporary, "model": selected["model"],
                    "modelProvider": PROVIDER_ID, "approvalPolicy": "never", "sandbox": "read-only",
                    "baseInstructions": TEST_INSTRUCTIONS, "developerInstructions": TEST_INSTRUCTIONS,
                    "config": config, "dynamicTools": [{"name": TEST_TOOL,
                        "description": "Harmless in-memory compatibility check. Returns a random token; performs no external action.",
                        "inputSchema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}],
                    "environments": []})
                metadata = await native.read_thread(thread, include_turns=False)
                if metadata.get("ephemeral") is not True or metadata.get("path") is not None:
                    return result("failed")
                for index, prompt in enumerate((TEST_PROMPT,
                    "Repeat exactly the token returned by the compatibility ping in the preceding turn. Do not call any tools.")):
                    turn = await native.start_turn(thread, [{"type": "text", "text": prompt}],
                        overrides={**turn_overrides(selected["model"]), "environments": []})
                    answer = ""
                    try:
                        while True:
                            packet = await turn.next_notification()
                            data = packet.get("params", {})
                            if packet.get("method") == "error":
                                # One explicit attempt; never silently retry a probe.
                                return result(classify_failure(data.get("error") or data.get("message")))
                            if packet.get("method") == "turn/plan/updated":
                                checks["native_tool_call"] = True
                            if packet.get("method") == "item/completed" and data.get("item", {}).get("type") == "agentMessage":
                                answer = str(data["item"].get("text") or "").strip()
                            if packet.get("method") == "turn/completed":
                                completed = data.get("turn", {})
                                if completed.get("status") != "completed" or completed.get("error"):
                                    return result(classify_failure(completed.get("error")))
                                if unexpected_request or ping_count != 1 or answer != token or not checks["native_tool_call"]:
                                    return result("inconclusive")
                                checks["tool_roundtrip" if index == 0 else "continuation"] = True
                                break
                    finally:
                        await turn.close()
                basic_ready = True
                # Optional evidence from this explicit operator check only.
                # Missing summaries or an unrelated failure never invalidate
                # the completed basic tool/continuation check.
                summary_check = "inconclusive"
                try:
                    async with asyncio.timeout(10):
                        turn = await native.start_turn(thread, [{"type": "text", "text": SUMMARY_TEST_PROMPT}],
                            overrides={**turn_overrides(selected["model"], summary="auto"), "environments": []})
                        observed_summary = False
                        try:
                            while True:
                                packet = await turn.next_notification()
                                data = packet.get("params", {})
                                method = packet.get("method")
                                if method == "item/reasoning/summaryTextDelta" and isinstance(data.get("delta"), str) and data["delta"].strip():
                                    observed_summary = True
                                if method == "item/completed" and data.get("item", {}).get("type") == "reasoning":
                                    summaries = data["item"].get("summary")
                                    if isinstance(summaries, list) and any(isinstance(text, str) and text.strip() for text in summaries):
                                        observed_summary = True
                                error = (data.get("error") or data.get("message")) if method == "error" else None
                                if method == "turn/completed":
                                    completed = data.get("turn", {})
                                    error = completed.get("error")
                                    if completed.get("status") == "completed" and not error and observed_summary and not unexpected_request:
                                        summary_supported, summary_check = True, "supported"
                                if error:
                                    observe_summary_failure(error)
                                if error or method == "turn/completed":
                                    break
                        finally:
                            await turn.close()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    observe_summary_failure(exc)
                return result("ready")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return result("ready" if basic_ready else classify_failure(exc))
        finally:
            async def cleanup():
                if opening is not None:
                    with suppress(BaseException):
                        await opening
                if native is not None:
                    await native.close()
            closing = asyncio.create_task(cleanup())
            cancelled = False
            try:
                while not closing.done():
                    try:
                        await asyncio.shield(closing)
                    except asyncio.CancelledError:
                        cancelled = True
                closing.result()
            finally:
                env.clear()
            if cancelled:
                raise asyncio.CancelledError


def create_router(*, authorize, store: ProviderStore, mutate, probe, available, discover=discover_models, session_lookup=None, native_models=None, check_credentials=None, resolve_store=None) -> APIRouter:
    router = APIRouter()

    def account_store(request, session=None):
        account_id = request.query_params.get("provider_account_id")
        if account_id is not None and (not re.fullmatch(r"[a-f0-9]{32}", account_id)
                or (session is not None and session.get("provider_account_id") != account_id)):
            raise HTTPException(409, "The selected Codex account does not match this chat.")
        scope = session or ({"backend": "codex", "provider_account_id": account_id, "codex_provider": "custom"} if account_id else {})
        if scope.get("provider_account_id"):
            if not resolve_store:
                raise HTTPException(409, "Named Codex accounts are unavailable.")
            return resolve_store(scope)
        return store

    async def body(request, *, saved=False):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_BODY_BYTES:
                raise HTTPException(413, "Provider request is too large.")
        try:
            parsed = json.loads(raw)
            verify = isinstance(parsed, dict) and request.method == "PUT" and parsed.pop("verify_connection", False)
            if verify is not False and verify is not True:
                raise HTTPException(400, "Invalid connection check.")
            if saved and isinstance(parsed, dict) and "base_url" not in parsed and "api_key" not in parsed:
                if set(parsed) - {"model", "session_id", "credential_id"}:
                    raise HTTPException(400, "Provide a model and the saved endpoint identity.")
                selected_model = validate_model(parsed.get("model"))
                session_id, revision = parsed.get("session_id"), parsed.get("credential_id")
                if session_id is not None and (not isinstance(session_id, str) or not 1 <= len(session_id) <= 256):
                    raise HTTPException(400, "Provide a valid chat identity.")
                if revision is not None and (not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{32}", revision)):
                    raise HTTPException(400, "Provide a valid saved endpoint identity.")
                if session_id is not None:
                    session = session_lookup(session_id) if session_lookup else None
                    if not session:
                        raise HTTPException(404, "Chat not found.")
                    request.state.provider_store = account_store(request, session)
                    selected = await asyncio.to_thread(request.state.provider_store.for_session, requested_session(session), include_key=True)
                else:
                    selected = await asyncio.to_thread(account_store(request).selection, include_key=True, include_revision=True)
                if selected is None:
                    raise HTTPException(409, "Save a custom endpoint before checking a model.")
                if revision is not None and selected.get("credential_id") != revision:
                    selected.clear()
                    raise HTTPException(409, "The saved endpoint changed. Refresh before checking this model.")
                return {**selected, "model": selected_model}
            selected = validate_selection(parsed)
            if verify:
                selected["verify_connection"] = True
            return selected
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(400, "Provide a valid provider request.") from None
        finally:
            raw.clear()

    def access(request):
        authorize(request)
        if not available():
            raise HTTPException(503, "Custom providers require native Codex app-server transport.")

    async def catalog(selected, target):
        # Custom inventories must not depend on CLI login or its native catalog.
        result = await asyncio.to_thread(discover, selected)
        if result.get("ok") is True:
            target.cache_catalog(selected, result)
            return {**result, **target.cached_catalog(selected)}
        return result

    @router.get("/api/admin/codex/provider")
    async def status(request: Request):
        authorize(request)
        configuration = await asyncio.to_thread(account_store(request).status, available=available())
        if check_credentials is not None:
            configuration["connection_check_available"] = True
        return JSONResponse(configuration, headers={"Cache-Control": "no-store"})

    @router.post("/api/admin/codex/provider/test")
    async def test(request: Request):
        access(request)
        target = account_store(request)
        selected = await body(request, saved=True)
        target = getattr(request.state, "provider_store", target)
        try:
            if selected.get("model"):
                scope = {"session": {"backend": "codex", "provider_account_id": target.account_id}} if target.account_id else {}
                result = await probe(selected, **scope)
            else:
                result = await catalog(selected, target)
            if selected.get("model") and result.get("compatibility") in {"verified", "unsupported", "unverified"}:
                evidence = {"compatibility": result["compatibility"]}
                if isinstance(result.get("reasoning_summary_supported"), bool):
                    evidence["reasoning_summary_supported"] = result["reasoning_summary_supported"]
                target.cache_model_capability(selected, evidence)
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Provider test is unavailable.") from None
        finally:
            selected.clear()

    @router.get("/api/admin/codex/provider/models")
    async def models(request: Request, session_id: str | None = None):
        access(request)
        if session_id is not None:
            session = session_lookup(session_id) if session_lookup else None
            if not session:
                raise HTTPException(404, "Chat not found.")
            target = account_store(request, session)
            selected = await asyncio.to_thread(target.for_session, requested_session(session), include_key=True)
        else:
            target = account_store(request)
            selected = await asyncio.to_thread(target.selection, include_key=True, include_revision=True)
        if selected is None:
            raise HTTPException(409, "Save a custom endpoint before refreshing its models.")
        try:
            return JSONResponse(await catalog(selected, target), headers={"Cache-Control": "no-store"})
        finally:
            selected.clear()

    @router.post("/api/admin/codex/provider/models")
    async def entered_models(request: Request):
        access(request)
        target = account_store(request)
        selected = await body(request)
        try:
            return JSONResponse(await catalog(selected, target), headers={"Cache-Control": "no-store"})
        finally:
            selected.clear()

    @router.put("/api/admin/codex/provider")
    async def save(request: Request):
        access(request)
        target = account_store(request)
        selected = await body(request)
        try:
            if selected.pop("verify_connection", False):
                if check_credentials is None:
                    raise HTTPException(501, "Update the server to verify an API connection.")
                result = await check_credentials(selected)
                if result != "verified":
                    raise HTTPException(400, "API connection check failed. Check the URL and key.")
                # Only this server-attested result may be persisted. It is not
                # an accepted field in client-supplied provider selections.
                selected["connection_verified"] = True
            if target.account_id:
                await mutate(selected, account_id=target.account_id)
            else:
                await mutate(selected)
            configuration = await asyncio.to_thread(account_store(request).status)
            if check_credentials is not None:
                configuration["connection_check_available"] = True
            return JSONResponse(configuration, headers={"Cache-Control": "no-store"})
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Provider settings could not be saved.") from None
        finally:
            selected.clear()

    @router.delete("/api/admin/codex/provider")
    async def reset(request: Request):
        access(request)
        try:
            target = account_store(request)
            if target.account_id:
                await mutate(None, account_id=target.account_id)
            else:
                await mutate(None)
            configuration = await asyncio.to_thread(account_store(request).status)
            if check_credentials is not None:
                configuration["connection_check_available"] = True
            return JSONResponse(configuration, headers={"Cache-Control": "no-store"})
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Provider settings could not be reset.") from None

    return router
