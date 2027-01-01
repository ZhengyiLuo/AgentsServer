#!/usr/bin/env python3
"""Build a deterministic AgentsServer release archive and manifest."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path


FILES = (
    "activation_transaction.py",
    "execution_activation.py",
    "execution_legacy_runner.py",
    "execution_preparation.py",
    "update_preparation.py",
    "update_handoff.py",
    "update_recovery.py",
    "execution_update_status.py",
    "execution_uninstall.py",
    "execution_recovery.py",
    "execution_recovery_status.py",
    "execution_http.py",
    "execution_durability.py",
    "execution_control.py",
    "execution_install.py",
    "execution_maintenance.py",
    "execution_manage.py",
    "execution_ownership.py",
    "execution_service.py",
    "execution_transport.py",
    "agent_server.py",
    "local_session_ownership.py",
    "cursor_history.py",
    "workspace_git.py",
    "workspace_intelligence.py",
    "team_hub_host.py",
    "secure_peer_runtime.py",
    "team_mail_runtime.py",
    "team_mail_websocket.py",
    "team_mail_grants.py",
    "secure_peer_delivery.py",
    "agentsdock_jobs.py",
    "agentsdock_chats.py",
    "chat_mailbox.py",
    "external_chat_peers.py",
    "agentsdock_emergency.py",
    "agentsdock_notify.py",
    "agentsdock_publish.py",
    "agentsdock_mail.py",
    "agentsdock_team.py",
    "provider_commands.py",
    "provider_usage.py",
    "session_unread.py",
    "claude_sdk_client.py",
    "claude_chat_routing.py",
    "claude_model_catalog.py",
    "claude_goals.py",
    "claude_background_reconciliation.py",
    "codex_app_server.py",
    "codex_auth.py",
    "provider_accounts.py",
    "provider_account_runtime.py",
    "codex_provider.py",
    "codex_response_stream.py",
    "provider_connections.py",
    "cursor_api_key.py",
    "other_account_runtime.py",
    "side_questions.py",
    "workspace_layouts.py",
    "title_generation.py",
    "codex_side_question.py",
    "codex_voice.py",
    "gemini_voice.py",
    "codex_side_chat_progress.py",
    "claude_side_question.py",
    "cursor_agent_client.py",
    "cursor_provider_mcp.py",
    "opencode_agent_client.py",
    "gemini_acp_client.py",
    "gemini_history.py",
    "gemini_content.py",
    "gemini_import.py",
    "gemini_runtime.py",
    "gemini_runner.py",
    "gemini_permissions.py",
    "gemini_api.py",
    "cursor_process_guard.py",
    "transcript_reader.py",
    "claude_history_repair.py",
    "claude_history_provenance.py",
    "codex_history_repair.py",
    "public_chat_shares.py",
    "public_chat_transcript.py",
    "public_chat_share_routes.py",
    "interactive_chat_shares.py",
    "interactive_chat_share_routes.py",
    "interactive_chat_share_web.py",
    "interactive_chat_projection.py",
    "interactive_chat_runtime.py",
    "interactive_chat_native.py",
    "shared_chat_videos.py",
    "shared_chat_analytics_web.py",
    "shared_chat_video_stream.py",
    "interactive_chat_controls.py",
    "install.sh",
    "uninstall.sh",
    "instances.sh",
    "server_instances.py",
    "npm/agentsdock/pair.cjs",
    "npm/agentsdock/qr-renderer.cjs",
    "npm/agentsdock/QR-NOTICES.txt",
    "update_runner.py",
    "pyproject.toml",
    "uv.lock",
    "VERSION",
    "release-public-key.pem",
    "LICENSE",
    "NOTICE",
)

DIRECTORY_FILES = {
    "agentsdock_team_hub": (
        "__init__.py",
        "auth.py",
        "cli.py",
        "database.py",
        "mail_hints.py",
        "mail_hint_streams.py",
        "notification_hints.py",
        "security.py",
        "secure_peer.py",
        "secure_peer_hub.py",
        "service.py",
        "store.py",
        "migrations/__init__.py",
        "migrations/0001_identity_auth.sql",
        "migrations/0002_teamspace_ledger.sql",
        "migrations/0003_service_runtime.sql",
        "migrations/0004_managed_host_binding.sql",
        "migrations/0005_tailnet_bootstrap_delegations.sql",
        "migrations/0006_team_network_mailbox.sql",
        "migrations/0007_local_agent_mail.sql",
        "migrations/0008_managed_server_session.sql",
        "migrations/0009_team_messages.sql",
        "migrations/0010_team_attachment_orphan_reclamation.sql",
        "migrations/0011_human_admin_paging.sql",
        "migrations/0012_network_content_deletions.sql",
        "migrations/0013_team_message_revisions.sql",
        "migrations/0014_managed_network_owner.sql",
        "migrations/0015_team_message_inbox_dismissals.sql",
        "migrations/0016_team_message_all_servers.sql",
        "migrations/0017_skill_announcement_deletions.sql",
        "migrations/0018_team_mail_subjects.sql",
        "migrations/0019_team_mailbox_state.sql",
        "migrations/0020_team_mail_arrivals.sql",
        "migrations/0021_team_mail_threads.sql",
        "migrations/0022_team_bulletin_changes.sql",
        "migrations/0023_team_message_search.sql",
    ),
}
DIRECTORIES = tuple(DIRECTORY_FILES)


def validate_release_files(root: Path) -> None:
    """Require real release files without linked parent directories."""

    linked = [
        name for name in FILES
        if any((root / part).is_symlink() for part in (Path(name), *Path(name).parents) if part != Path("."))
    ]
    if linked:
        raise SystemExit(f"linked release files are not allowed: {', '.join(linked)}")
    missing = [name for name in FILES if not (root / name).is_file()]
    if missing:
        raise SystemExit(f"missing release files: {', '.join(missing)}")


def validate_release_directory(path: Path) -> None:
    """Reject generated, linked, or special entries from packaged modules."""

    if not path.is_dir() or path.is_symlink():
        raise SystemExit(f"missing release directory: {path.name}")
    for entry in path.rglob("*"):
        relative = entry.relative_to(path)
        if entry.is_symlink():
            raise SystemExit(
                f"release directory contains a symlink: {path.name}/{relative}"
            )
        if entry.is_dir():
            if entry.name == "__pycache__":
                raise SystemExit(
                    f"release directory contains generated bytecode: {path.name}/{relative}"
                )
            continue
        if not entry.is_file():
            raise SystemExit(
                f"release directory contains a special file: {path.name}/{relative}"
            )
        if entry.suffix in {".pyc", ".pyo"}:
            raise SystemExit(
                f"release directory contains generated bytecode: {path.name}/{relative}"
            )
    actual = {
        entry.relative_to(path).as_posix()
        for entry in path.rglob("*")
        if entry.is_file()
    }
    expected = set(DIRECTORY_FILES[path.name])
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    if missing:
        raise SystemExit(
            f"release directory is missing required files: {path.name}/"
            + f", {path.name}/".join(missing)
        )
    if unexpected:
        raise SystemExit(
            f"release directory contains unexpected files: {path.name}/"
            + f", {path.name}/".join(unexpected)
        )
    actual_directories = {
        entry.relative_to(path).as_posix()
        for entry in path.rglob("*")
        if entry.is_dir()
    }
    expected_directories = {
        parent.as_posix()
        for name in expected
        for parent in Path(name).parents
        if parent != Path(".")
    }
    unexpected_directories = sorted(actual_directories - expected_directories)
    if unexpected_directories:
        raise SystemExit(
            f"release directory contains unexpected directories: {path.name}/"
            + f", {path.name}/".join(unexpected_directories)
        )


def source_date_epoch() -> int | None:
    """Opt into reproducibility without changing existing legacy callers."""
    value = os.environ.get("SOURCE_DATE_EPOCH")
    if value is None:
        return None
    if not re.fullmatch(r"(0|[1-9][0-9]*)", value) or int(value) > 0xFFFFFFFF:
        raise ValueError("SOURCE_DATE_EPOCH must be a nonnegative 32-bit Unix timestamp")
    return int(value)


def write_archive(package_root: Path, archive_path: Path, epoch: int | None = None) -> None:
    if epoch is None:
        with tarfile.open(archive_path, "w:gz", format=tarfile.PAX_FORMAT) as archive:
            archive.add(package_root, arcname=package_root.name)
        return

    def canonical(member: tarfile.TarInfo) -> tarfile.TarInfo:
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        member.mtime = epoch
        member.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
        member.pax_headers = {}
        return member

    # Do not encode the destination filename, host ownership, checkout times or
    # fractional filesystem timestamps. tarfile.add traverses names in order.
    with archive_path.open("wb") as destination:
        with gzip.GzipFile(filename="", mode="wb", fileobj=destination, mtime=epoch) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                archive.add(package_root, arcname=package_root.name, filter=canonical)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="dist")
    args = parser.parse_args()
    epoch = source_date_epoch()
    root = Path(__file__).resolve().parents[1]
    version = (root / "VERSION").read_text().strip()
    output = (root / args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    archive_name = f"agents-server-{version}.tar.gz"
    archive_path = output / archive_name

    validate_release_files(root)
    for name in DIRECTORIES:
        validate_release_directory(root / name)
    with tempfile.TemporaryDirectory(prefix="agents-server-package-") as temporary:
        package_root = Path(temporary) / f"agents-server-{version}"
        package_root.mkdir()
        for name in FILES:
            target = package_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, target)
        for name in DIRECTORIES:
            shutil.copytree(root / name, package_root / name, symlinks=False)
        (package_root / "install.sh").chmod(0o755)
        (package_root / "uninstall.sh").chmod(0o755)
        (package_root / "instances.sh").chmod(0o755)
        (package_root / "agentsdock_jobs.py").chmod(0o755)
        (package_root / "agentsdock_chats.py").chmod(0o755)
        (package_root / "agentsdock_emergency.py").chmod(0o755)
        (package_root / "agentsdock_notify.py").chmod(0o755)
        (package_root / "agentsdock_publish.py").chmod(0o755)
        (package_root / "agentsdock_mail.py").chmod(0o755)
        (package_root / "agentsdock_team.py").chmod(0o755)
        (package_root / "update_runner.py").chmod(0o755)
        write_archive(package_root, archive_path, epoch)

    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False
    ).stdout.strip()
    manifest = {
        "schema": 1,
        "version": version,
        "track": "beta" if "-" in version.split("+", 1)[0] else "stable",
        "prerelease": "-" in version.split("+", 1)[0],
        "api_contract_version": 28,
        "commit": commit,
        "archive": {
            "name": archive_name,
            "url": f"https://github.com/ZhengyiLuo/AgentsServer/releases/download/v{version}/{archive_name}",
            "sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(),
            "size": archive_path.stat().st_size,
        },
    }
    (output / "agents-server-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    print(archive_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
