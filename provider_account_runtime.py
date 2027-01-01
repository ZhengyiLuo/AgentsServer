"""Native provider process environments for independent, server-local logins."""
from pathlib import Path


# A service's CLI overrides can select a host account, endpoint, credential
# helper, remote daemon, or state directory. Named accounts supply their own.
_PROVIDER_PREFIXES = (
    "OPENAI_", "CODEX_", "CHATGPT_", "ANTHROPIC_", "CLAUDE_", "CLAUDECODE",
    "CURSOR_", "GEMINI_", "OPENCODE_", "AZURE_OPENAI_", "OPENROUTER_",
)
_PROVIDER_KEYS = {"AGENTSDOCK_CODEX_PROVIDER_API_KEY", "AGENTSDOCK_CUSTOM_API_KEY",
                  "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_API_KEY", "XDG_RUNTIME_DIR"}


def account_runtime_env(backend: str, home: Path, env: dict[str, str]) -> dict[str, str]:
    """Build a fresh child environment, preserving provider-helper authority in env."""
    if backend not in {"codex", "claude"}:
        raise ValueError("Unsupported native login provider")
    clean = {key: value for key, value in env.items()
             if not key.upper().startswith(_PROVIDER_PREFIXES) and key.upper() not in _PROVIDER_KEYS}
    clean.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
                 XDG_DATA_HOME=str(home / ".local/share"), XDG_CACHE_HOME=str(home / ".cache"),
                 XDG_STATE_HOME=str(home / ".local/state"))
    if backend == "codex":
        clean["CODEX_HOME"] = str(home / ".codex")
    else:
        clean["CLAUDE_CONFIG_DIR"] = str(home / ".claude")
    return clean
