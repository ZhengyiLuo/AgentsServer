"""Isolated provider environments for named OpenCode, Cursor and Gemini accounts."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from fastapi import HTTPException


# OpenCode supports many vendors. Starting from a portable allowlist also
# removes auth and alternate credential paths for unknown/new provider plugins.
_PORTABLE = {
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "COLORTERM", "DISPLAY",
    "WAYLAND_DISPLAY", "SystemRoot", "WINDIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "all_proxy", "no_proxy", "TMPDIR", "TZ",
}
_HELPER_ENV = {
    "AGENTSDOCK_CHAT_ID", "AGENTSDOCK_TMUX_SESSION", "AGENTSDOCK_MANIFEST_PATH",
    "AGENTSDOCK_SERVER_URL", "AGENTSDOCK_JOBS_CLI", "AGENTSDOCK_CHATS_CLI",
    "AGENTSDOCK_PUBLISH_CLI", "AGENTSDOCK_EMERGENCY_CLI", "AGENTSDOCK_NOTIFY_CLI",
    "AGENTSDOCK_MAIL_CLI", "AGENTSDOCK_TEAM_CLI", "AGENTSDOCK_PROVIDER_AUTHORITY_FILE",
    "AGENTSDOCK_PROVIDER_AUTHORITY_ACTIONS", "AGENTSDOCK_PROVIDER_JOBS_ACCESS",
    "AGENTSDOCK_PROVIDER_SERVER_ORIGIN", "AGENTSDOCK_PROVIDER_FINAL_RESULT_HANDOFF",
    "AGENTSDOCK_PROVIDER_TEAM_MAIL_PREBOUND",
}


def account_runtime_env(backend: str, home: Path, env: dict) -> dict:
    if backend not in {"opencode", "cursor", "gemini"} or not home.is_absolute():
        raise HTTPException(409, "This provider account cannot be isolated.")
    selected = {key: value for key, value in env.items()
                if key in _PORTABLE or key in _HELPER_ENV or key.startswith("AGENTSDOCK_CROSS_CHAT_")}
    selected.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home / ".config"),
                    XDG_DATA_HOME=str(home / ".local/share"), XDG_CACHE_HOME=str(home / ".cache"),
                    XDG_STATE_HOME=str(home / ".local/state"))
    if backend == "cursor":
        from cursor_api_key import ENDPOINT
        selected.update(AGENT_CLI_CREDENTIAL_STORE="file", CURSOR_CONFIG_DIR=str(home / ".cursor"),
                        CURSOR_DATA_DIR=str(home / ".cursor"), CURSOR_API_ENDPOINT=ENDPOINT,
                        CURSOR_AGENT_CLI_LOCAL_MODE="false", DIRENV_DISABLE="1")
    elif backend == "opencode":
        # Avoid implicit instance roles/metadata credentials when selecting a
        # named account. Explicit native credentials live in this profile.
        selected["AWS_EC2_METADATA_DISABLED"] = "true"
    elif backend == "gemini":
        # Preserve machine policy and pinned CLI path when present. The API
        # runner separately installs the bound key in its private CLI profile.
        for key in ("GEMINI_CLI_SYSTEM_SETTINGS_PATH", "AGENTSDOCK_GEMINI_BIN"):
            if env.get(key):
                selected[key] = env[key]
    return selected


def profile_command(command: list[str], *, env: dict, timeout: float = 8):
    return subprocess.run(command, env=env, cwd=env["HOME"], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace", timeout=timeout,
                          check=False)


def compatible_login(backend: str, executable: str | None, env: dict) -> bool:
    if backend not in {"cursor", "opencode"} or not executable or not os.path.isabs(executable):
        return False
    try:
        result = profile_command([executable, "--version"], env=env, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    if backend == "opencode":
        return result.stdout.strip() == "1.18.29"
    from cursor_api_key import MIN_VERSION
    version = re.search(r"\b(20\d\d)\.(\d{2})\.(\d{2})\b", result.stdout)
    return bool(version and tuple(map(int, version.groups())) >= MIN_VERSION)


def login_environment(backend: str, home: Path, env: dict) -> dict:
    return account_runtime_env(backend, home, {k: v for k, v in env.items() if k in _PORTABLE})


def login_command(backend: str, home: Path, executable: str | None, env: dict | None = None) -> list[str] | None:
    selected = login_environment(backend, home, os.environ if env is None else env)
    if not compatible_login(backend, executable, selected):
        return None
    return [executable, *(["auth", "login"] if backend == "opencode" else ["login"])]


def native_status(backend: str, home: Path, executable: str | None, env: dict | None = None) -> dict:
    selected = account_runtime_env(backend, home, os.environ if env is None else env)
    result = {"backend": backend, "email": None, "plan_type": None, "source": "unavailable",
              "authenticated": None, "status": "error" if executable else "missing"}
    if not compatible_login(backend, executable, selected):
        return result
    try:
        if backend == "opencode":
            check = profile_command([executable, "auth", "list"], env=selected)
            match = re.search(r"(\d+)\s+credential", check.stdout + check.stderr, re.I) if check.returncode == 0 else None
            # OpenCode's free models work with an empty native credential list.
            return {**result, "status": "ready", "authenticated": bool(int(match[1])) if match else None}
        from cursor_agent_client import parse_cursor_auth_status
        from provider_connections import native_account_metadata
        check = profile_command([executable, "status"], env=selected)
        if check.returncode:
            return result
        status = parse_cursor_auth_status(check.stdout + "\n" + check.stderr)
        state = status["state"]
        if state != "ready":
            return {**result, "status": state, "authenticated": False if state == "unauthenticated" else None}
        metadata = native_account_metadata(backend, env=selected, cursor_executable=executable,
            command=lambda cmd: check if cmd[-1] == "status" else profile_command(cmd, env=selected))
        return {**result, **metadata, "status": "ready", "authenticated": True}
    except (OSError, subprocess.SubprocessError):
        return result

