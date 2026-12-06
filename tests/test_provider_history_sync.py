"""Catching a chat up with provider messages added outside AgentsDock.

Importing a remote conversation used to be a one-time snapshot: continuing it
in the provider's own CLI grew the transcript, AgentsDock never noticed, and
the next AgentsDock turn resumed the thread so the model answered with full
context the timeline had never shown. Re-importing was no fix either - it had
no dedup and appended the whole conversation a second time.
"""

import asyncio
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import agent_server
from codex_history_repair import filter_native_codex_history_items


def user(text: str) -> dict[str, str]:
    return {"kind": "user", "text": text}


def assistant(text: str) -> dict[str, str]:
    return {"kind": "assistant", "text": text}


def provider_line(backend: str, kind: str, text: str) -> str:
    if backend == agent_server.BACKEND_CLAUDE:
        record = {
            "type": kind,
            "message": {"content": [{"type": "text", "text": text}]},
        }
    elif kind == "user":
        record = {
            "type": "event_msg",
            "payload": {"type": "user_message", "message": text},
        }
    else:
        record = {
            "type": "event_msg",
            "payload": {"type": "agent_message", "message": text},
        }
    return json.dumps(record, separators=(",", ":")) + "\n"


SANITIZER_CHAT_ID = "sess_history_sanitizer"
SANITIZER_RUN_ID = "run_0123456789abcdef"
SANITIZER_NONCE = "0123456789abcdef0123456789abcdef"


def task_notification_text(summary: str = "Background work completed") -> str:
    return (
        "<task-notification>\n"
        "<task-id>task_123</task-id>\n"
        "<tool-use-id>toolu_task_123</tool-use-id>\n"
        "<status>completed</status>\n"
        f"<summary>{summary}</summary>\n"
        "</task-notification>"
    )


def task_notification_event(
    *,
    origin: dict | None = None,
    prompt_source: str = "sdk",
    queue_skip_attachments: bool = True,
    content: str | None = None,
) -> dict:
    event = {
        "type": "user",
        "isSidechain": False,
        "userType": "external",
        "promptSource": prompt_source,
        "queueSkipAttachments": queue_skip_attachments,
        "message": {
            "role": "user",
            "content": content or task_notification_text(),
        },
    }
    if origin is not None:
        event["origin"] = origin
    return event


def legacy_provider_authority_block(*, compact: bool = True, chat_id: str = SANITIZER_CHAT_ID) -> str:
    return agent_server.cross_chat_provider_authority_block(
        [],
        agent_server.cross_chat_authority_path(
            SANITIZER_RUN_ID,
            SANITIZER_NONCE,
        ),
        chat_id,
        {"publish"},
        "blocked",
        compact=compact,
    )


def legacy_final_result_handoff() -> str:
    return (
        "\n\n[AgentsDock final-result handoff]\n"
        "Your successful non-empty final answer will be delivered once to the explicitly referenced chat. "
        "Do not send it manually.\n"
        "[End AgentsDock final-result handoff]\n"
    )


def fake_history_timeline_scan(events: list[dict]):
    """Mirror the message-only scanner for tests with an in-memory timeline."""

    def scan(
        _session_id,
        *,
        timeline_after_seq,
        timeline_through_seq,
        tail,
        include_imported,
        message_details=None,
    ):
        selected = []
        has_messages = False
        for index, event in enumerate(events, 1):
            seq = int(event.get("seq") or index)
            if seq <= timeline_after_seq or seq > timeline_through_seq:
                continue
            event_type = event.get("type")
            if event_type == "turn_started":
                key = agent_server.history_dedup_key("user", event.get("prompt"))
            elif event_type == "assistant_text":
                key = agent_server.history_dedup_key(
                    "assistant", event.get("text")
                )
            elif (
                event_type == "reasoning_summary"
                and event.get("phase") == "commentary"
                and event.get("backend") == agent_server.BACKEND_CLAUDE
            ):
                key = agent_server.history_dedup_key(
                    "assistant", event.get("text")
                )
            elif tail and event_type in {"turn_finished", "job_summary"}:
                result_text = event.get("result_text")
                if not isinstance(result_text, str) or not result_text.strip():
                    continue
                key = agent_server.history_dedup_key("assistant", result_text)
            else:
                continue
            has_messages = True
            if not include_imported and event.get("imported") is True:
                continue
            if message_details is not None:
                text = event.get("prompt") if key[0] == "user" else event.get(
                    "result_text" if event_type in {"turn_finished", "job_summary"} else "text"
                )
                message_details[seq] = agent_server.history_message_match_details(key[0], text, event)
            selected.append((seq, key))
        maximum = max(1, int(agent_server.HISTORY_SYNC_EVENT_SCAN_LIMIT))
        if tail:
            selected = selected[-maximum:]
        front_window_truncated = False
        if not tail and len(selected) > maximum:
            selected = selected[:maximum]
            front_window_truncated = True
        return selected, has_messages, front_window_truncated

    return scan


class ProviderTranscriptSanitizerTests(unittest.TestCase):
    def test_structured_task_notification_is_not_imported(self) -> None:
        generated = task_notification_event(
            origin={"kind": "task-notification"},
        )
        self.assertTrue(
            agent_server.claude_history_event_is_task_notification(generated)
        )
        self.assertIsNone(agent_server.claude_history_event_item(generated))

    def test_human_task_notification_lookalike_is_preserved(self) -> None:
        human = task_notification_event(
            origin={"kind": "human"},
            prompt_source="typed",
            queue_skip_attachments=False,
        )
        self.assertFalse(
            agent_server.claude_history_event_is_task_notification(human)
        )
        self.assertEqual(
            agent_server.claude_history_event_item(human),
            user(task_notification_text()),
        )

    def test_legacy_task_notification_fallback_requires_full_fingerprint(self) -> None:
        legacy = task_notification_event()
        self.assertNotIn("origin", legacy)
        self.assertTrue(
            agent_server.claude_history_event_is_task_notification(legacy)
        )
        for patch_values in (
            {"queueSkipAttachments": False},
            {"promptSource": "typed"},
            {
                "message": {
                    "role": "user",
                    "content": task_notification_text() + "\nHuman suffix",
                }
            },
        ):
            with self.subTest(patch=patch_values):
                lookalike = {**legacy, **patch_values}
                self.assertFalse(
                    agent_server.claude_history_event_is_task_notification(
                        lookalike
                    )
                )
                self.assertIsNotNone(
                    agent_server.claude_history_event_item(lookalike)
                )

    def test_legacy_task_notification_accepts_observed_nested_output_variant(self) -> None:
        content = (
            "<task-notification>\n"
            "<task-id>task12345</task-id>\n"
            "<tool-use-id>toolu_0123456789abcdefghijklm</tool-use-id>\n"
            "<output-file>/tmp/task-output/result.json</output-file>\n"
            "<status>completed</status>\n"
            "<summary><result>done</result>\n"
            "<diagnostics><usage>42</usage><agent_count>2</agent_count>"
            "</diagnostics></summary>\n"
            "</task-notification>"
        )
        legacy = task_notification_event(content=content)

        self.assertTrue(
            agent_server.claude_history_event_is_task_notification(legacy)
        )
        self.assertIsNone(agent_server.claude_history_event_item(legacy))

        missing_provider_tool_id = dict(legacy)
        missing_provider_tool_id["message"] = {
            **legacy["message"],
            "content": content.replace(
                "<tool-use-id>toolu_0123456789abcdefghijklm</tool-use-id>\n",
                "",
            ),
        }
        self.assertFalse(
            agent_server.claude_history_event_is_task_notification(
                missing_provider_tool_id
            )
        )

    def test_claude_preview_skips_generated_task_notification(self) -> None:
        human = {
            "type": "user",
            "origin": {"kind": "human"},
            "message": {"role": "user", "content": "Actual user prompt"},
        }
        with tempfile.TemporaryDirectory() as temporary:
            transcript = Path(temporary) / "claude.jsonl"
            transcript.write_text(
                json.dumps(task_notification_event(
                    origin={"kind": "task-notification"},
                ))
                + "\n"
                + json.dumps(human)
                + "\n",
                encoding="utf-8",
            )
            preview = agent_server.claude_transcript_preview(transcript)
        self.assertEqual(preview, "Actual user prompt")

    def test_delta_parser_skips_task_notification_and_advances_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            transcript = Path(temporary) / "claude.jsonl"
            transcript.write_text("", encoding="utf-8")
            session = {
                "id": SANITIZER_CHAT_ID,
                "backend": agent_server.BACKEND_CLAUDE,
                "claude_session_id": "provider-history-sanitizer",
            }
            with patch.object(
                agent_server,
                "provider_history_path",
                return_value=transcript,
            ):
                _path, _items, cursor, _continued = (
                    agent_server.load_provider_history_with_cursor(
                        session,
                        None,
                        None,
                    )
                )
                with transcript.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(task_notification_event(
                        origin={"kind": "task-notification"},
                    )) + "\n")
                    stream.write(json.dumps({
                        "type": "user",
                        "origin": {"kind": "human"},
                        "message": {"role": "user", "content": "New user text"},
                    }) + "\n")
                _path, items, next_cursor, continued = (
                    agent_server.load_provider_history_with_cursor(
                        session,
                        None,
                        cursor,
                    )
                )
                transcript_size = transcript.stat().st_size

        self.assertTrue(continued)
        self.assertEqual(items, [user("New user text")])
        self.assertEqual(next_cursor["source_offset"], transcript_size)

    def test_compact_authority_suffix_is_removed_for_all_provider_shapes(self) -> None:
        prompt = "Keep only this user text."
        decorated = (
            prompt
            + legacy_provider_authority_block(compact=True)
            + legacy_final_result_handoff()
        )
        events = (
            {
                "type": "user",
                "message": {"content": decorated},
            },
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": decorated},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": decorated}],
                },
            },
        )
        parsed = [
            agent_server.claude_history_event_item(
                events[0],
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            agent_server.codex_history_event_item(
                events[1],
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            agent_server.codex_history_event_item(
                events[2],
                expected_session_id=SANITIZER_CHAT_ID,
            ),
        ]
        self.assertEqual(parsed, [user(prompt), user(prompt), user(prompt)])

        nested = (
            prompt
            + legacy_provider_authority_block(compact=True)
            + legacy_provider_authority_block(compact=True)
        )
        self.assertEqual(
            agent_server.strip_agentsdock_generated_user_text(
                nested,
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            prompt,
        )

    def test_authority_is_removed_before_long_provider_text_is_compacted(self) -> None:
        prompt = "x" * (agent_server.MAX_IMPORTED_TEXT_CHARS + 500)
        decorated = prompt + legacy_provider_authority_block(compact=True)
        expected = agent_server.normalized_history_item("user", prompt)
        claude = agent_server.claude_history_event_item(
            {
                "type": "user",
                "message": {"content": decorated},
            },
            expected_session_id=SANITIZER_CHAT_ID,
        )
        codex = agent_server.codex_history_event_item(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": decorated}],
                },
            },
            expected_session_id=SANITIZER_CHAT_ID,
        )
        self.assertEqual(claude, expected)
        self.assertEqual(codex, expected)
        self.assertNotIn(
            agent_server.LEGACY_PROVIDER_AUTHORITY_HEADER,
            str(claude["text"] if claude else ""),
        )

    def test_verbose_authority_and_preceding_attachment_wrapper_are_removed(self) -> None:
        prompt = "Inspect the attachment."
        provider_prompt = (
            prompt
            + "\n\n[Attached files]\n"
            + "- /tmp/reference.png (reference.png, image/png)\n"
            + "Use these local paths directly when needed.\n"
        )
        decorated = provider_prompt + legacy_provider_authority_block(compact=False)
        self.assertEqual(
            agent_server.strip_agentsdock_generated_user_text(
                decorated,
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            prompt,
        )

    def test_authority_only_prompt_and_inline_verbose_footer_are_removed(self) -> None:
        authority_only = legacy_provider_authority_block(compact=True).strip()
        self.assertEqual(
            agent_server.strip_agentsdock_generated_user_text(
                authority_only,
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            "",
        )

        prompt = "Keep the real prompt."
        inline_verbose = legacy_provider_authority_block(
            compact=False
        ).replace(
            "\n[End AgentsDock provider authority]",
            " [End AgentsDock provider authority]",
        )
        self.assertEqual(
            agent_server.strip_agentsdock_generated_user_text(
                prompt + inline_verbose,
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            prompt,
        )

    def test_timeline_projection_uses_the_current_imported_session_boundary(self) -> None:
        prompt = "Migrated same-session prompt"
        event = {
            "session_id": SANITIZER_CHAT_ID,
            "type": "turn_started",
            "run_id": "import_0123456789ab",
            "backend": agent_server.BACKEND_CLAUDE,
            "imported": True,
            "prompt": prompt + legacy_provider_authority_block(compact=True),
        }
        projected = agent_server.project_legacy_imported_provider_event(
            event,
            SANITIZER_CHAT_ID,
        )
        wrong_session = agent_server.project_legacy_imported_provider_event(
            event,
            "sess_history_other",
        )
        self.assertEqual(projected["prompt"], prompt)
        self.assertIs(wrong_session, event)

        migrated = dict(event)
        migrated["provider_history_sanitized"] = True
        migrated["prompt"] = (
            prompt
            + legacy_provider_authority_block(
                compact=True,
                chat_id="sess_previous_agentsdock_chat",
            )
        ).replace(
            str(agent_server.CROSS_CHAT_AUTHORITY_ROOT),
            "/home/migrated-user/.agentsdock/cross_chat_authority",
        )
        migrated_projection = (
            agent_server.project_legacy_imported_provider_event(
                migrated,
                SANITIZER_CHAT_ID,
            )
        )
        self.assertEqual(migrated_projection["prompt"], prompt)
        self.assertEqual(
            agent_server.claude_history_event_item({
                "type": "user",
                "message": {"content": migrated["prompt"]},
            }),
            user(prompt),
        )

    def test_authority_lookalikes_and_nonterminal_blocks_are_preserved(self) -> None:
        exact = "User-owned evidence" + legacy_provider_authority_block(compact=True)
        wrong_root = exact.replace(
            str(agent_server.CROSS_CHAT_AUTHORITY_ROOT),
            "/tmp/not-agentsdock-authority",
        )
        wrong_chat = "User-owned evidence" + legacy_provider_authority_block(
            compact=True,
            chat_id="sess_different_chat",
        )
        nonterminal = exact + "Human suffix"
        marker_only = (
            "User-owned evidence\n\n[AgentsDock provider authority]\n"
            "ordinary quoted text\n[End AgentsDock provider authority]\n"
        )
        for lookalike in (wrong_root, wrong_chat, nonterminal, marker_only):
            with self.subTest(lookalike=lookalike[:40]):
                self.assertEqual(
                    agent_server.strip_agentsdock_generated_user_text(
                        lookalike,
                        expected_session_id=SANITIZER_CHAT_ID,
                    ),
                    lookalike,
                )

        portable_migration = exact.replace(
            str(agent_server.CROSS_CHAT_AUTHORITY_ROOT),
            "/home/migrated-user/.agentsdock/cross_chat_authority",
        )
        self.assertEqual(
            agent_server.strip_legacy_agentsdock_provider_authority_suffix(
                portable_migration,
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            portable_migration,
        )
        self.assertEqual(
            agent_server.strip_agentsdock_generated_user_text(
                portable_migration,
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            "User-owned evidence",
        )

    def test_portable_authority_path_accepts_both_platforms_and_rejects_malformed(self) -> None:
        filename = f"{SANITIZER_RUN_ID}-{SANITIZER_NONCE}.json"
        portable_paths = (
            f"/home/migrated/.agentsdock/cross_chat_authority/{filename}",
            f"C:\\Users\\migrated\\.agentsdock\\cross_chat_authority\\{filename}",
            f"C:/Users/migrated/.agentsdock/cross_chat_authority/{filename}",
        )
        for authority_path in portable_paths:
            with self.subTest(authority_path=authority_path):
                self.assertEqual(
                    agent_server.legacy_provider_authority_run_id(
                        authority_path,
                        allow_portable_root=True,
                    ),
                    SANITIZER_RUN_ID,
                )

        current_path = str(agent_server.cross_chat_authority_path(
            SANITIZER_RUN_ID,
            SANITIZER_NONCE,
        ))
        windows_block = legacy_provider_authority_block(compact=True).replace(
            agent_server.shlex.quote(current_path),
            agent_server.shlex.quote(portable_paths[1]),
        )
        self.assertEqual(
            agent_server.strip_agentsdock_generated_user_text(
                "Portable user prompt" + windows_block,
                expected_session_id=SANITIZER_CHAT_ID,
            ),
            "Portable user prompt",
        )

        malformed = (
            f"relative/.agentsdock/cross_chat_authority/{filename}",
            f"/home/migrated/.agentsdock/not_authority/{filename}",
            f"C:\\Users\\migrated\\.agentsdock\\crosscross_chat_authority\\{filename}",
            f"C:\\Users\\migrated\\.agentsdock\\cross_chat_authority\\..\\{filename}",
            f"C:\\Users\\migrated\\.agentsdock\\cross_chat_authority\\run_bad-short.json",
            f"/home/migrated\n/.agentsdock/cross_chat_authority/{filename}",
        )
        for authority_path in malformed:
            with self.subTest(authority_path=authority_path):
                self.assertIsNone(
                    agent_server.legacy_provider_authority_run_id(
                        authority_path,
                        allow_portable_root=True,
                    )
                )

    def test_duplicate_pruner_never_collapses_hidden_import_boundaries(self) -> None:
        hidden_boundary = {
            "type": "turn_started",
            "run_id": "import_hidden_boundary",
            "imported": True,
            "prompt": "",
            agent_server.TIMELINE_IMPORTED_PROMPT_HIDDEN_FIELD: True,
        }
        ordinary_empty_prompt = {
            "type": "turn_started",
            "run_id": "import_ordinary_empty",
            "imported": True,
            "prompt": "",
        }

        self.assertIsNone(
            agent_server._prune_history_message_key(hidden_boundary)
        )
        self.assertIsNotNone(
            agent_server._prune_history_message_key(ordinary_empty_prompt)
        )

    def test_sanitized_authority_prompt_matches_native_timeline(self) -> None:
        prompt = "Asked from AgentsDock"
        items = agent_server.parse_claude_history_events(
            [{
                "type": "user",
                "message": {
                    "content": prompt + legacy_provider_authority_block(compact=True),
                },
            }],
            None,
            expected_session_id=SANITIZER_CHAT_ID,
        )
        events = [{"type": "turn_started", "prompt": prompt}]
        with patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ):
            fresh = agent_server.unsynced_history_items(
                SANITIZER_CHAT_ID,
                items,
                timeline_through_seq=1,
            )
        self.assertEqual(fresh, [])


    def native_compact_rows(self):
        # Transcript shape written by Claude Code 2.1.316 for a manual /compact.
        provider = "40ac8a6c-7c68-423f-ad52-c8b1e0e1e333"
        ids = {name: f"6f2edbf4-0cb5-468e-aadd-{index:012d}" for index, name in enumerate(
            ("boundary", "summary", "caveat", "wrapper", "stdout", "other"))}
        self.compact_ids = ids
        def row(uuid, parent, content, **fields):
            return {"type": "user", "uuid": uuid, "parentUuid": parent, "sessionId": provider,
                    "promptId": "prompt-compact", "timestamp": "2026-11-02T14:10:37.000Z",
                    "isSidechain": False, "message": {"role": "user", "content": content}, **fields}
        return provider, [
            {"type": "system", "subtype": "compact_boundary", "uuid": ids["boundary"], "parentUuid": None,
             "sessionId": provider, "content": "Conversation compacted", "isMeta": False},
            row(ids["summary"], ids["boundary"], "This session is being continued...", isCompactSummary=True),
            row(ids["caveat"], ids["summary"], "<local-command-caveat>The command below was run directly "
                "in Claude Code.</local-command-caveat>", isMeta=True),
            row(ids["wrapper"], ids["caveat"], "<command-name>/compact</command-name>\n            "
                "<command-message>compact</command-message>\n            <command-args></command-args>"),
            row(ids["stdout"], ids["wrapper"], "<local-command-stdout>Compacted </local-command-stdout>"),
        ]

    def test_native_local_command_rows_project_as_command_and_output(self) -> None:
        provider, rows = self.native_compact_rows()
        items = agent_server.parse_claude_history_events(rows, None, expected_session_id=SANITIZER_CHAT_ID)
        self.assertEqual([(item["kind"], item["text"]) for item in items],
                         [("user", "/compact"), ("assistant", "Compacted")])
        self.assertEqual(items[1]["provider_origin"]["event_id"], self.compact_ids["stdout"])
        events = [
            {"type": "turn_started", "prompt": "/compact"},
            {"type": "assistant_text", "text": "Compacted", "backend": "claude",
             "provider_message_id": self.compact_ids["stdout"], "provider_session_id": provider},
        ]
        with patch.object(agent_server, "history_timeline_message_keys",
                          side_effect=fake_history_timeline_scan(events)):
            fresh = agent_server.unsynced_history_items(SANITIZER_CHAT_ID, items, timeline_through_seq=2)
        self.assertEqual(fresh, [])

    def compact_transcript(self, rows):
        path = Path(tempfile.mkdtemp()) / "transcript.jsonl"
        offsets, data = [], b""
        for row in rows:
            data += json.dumps(row).encode() + b"\n"
            offsets.append(len(data))
        path.write_bytes(data)
        return path, offsets

    def parse_delta(self, path, start):
        stat = os.stat(path)
        expected = {field: int(getattr(stat, field)) for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns")}
        items, _offset, _digest, _blocked = agent_server.parse_provider_history_delta(
            path, agent_server.BACKEND_CLAUDE, start, stat.st_size, limit=None,
            expected_stat=expected, previous_last_item_digest="",
            expected_session_id=SANITIZER_CHAT_ID,
        )
        return [(item["kind"], item["text"]) for item in items]

    def test_human_quote_after_command_output_stays_user_text(self) -> None:
        provider, rows = self.native_compact_rows()
        human = {**rows[4], "uuid": self.compact_ids["other"], "parentUuid": self.compact_ids["stdout"],
                 "promptId": "prompt-human",
                 "message": {"role": "user", "content": "<local-command-stdout>literal quote</local-command-stdout>"}}
        rows.append(human)
        full = agent_server.parse_claude_history_events(rows, None, expected_session_id=SANITIZER_CHAT_ID)
        self.assertEqual([(item["kind"], item["text"]) for item in full][-1],
                         ("user", "<local-command-stdout>literal quote</local-command-stdout>"))
        path, offsets = self.compact_transcript(rows)
        self.assertEqual(self.parse_delta(path, offsets[-2]),
                         [("user", "<local-command-stdout>literal quote</local-command-stdout>")])

    def test_chained_stdout_and_stderr_remain_command_output(self) -> None:
        _provider, rows = self.native_compact_rows()
        stderr = {**rows[4], "uuid": self.compact_ids["other"], "parentUuid": self.compact_ids["stdout"],
                  "message": {"role": "user", "content": "<local-command-stderr>warning</local-command-stderr>"}}
        repeat = {**stderr, "uuid": "6f2edbf4-0cb5-468e-aadd-000000000099", "parentUuid": self.compact_ids["other"]}
        rows += [stderr, repeat]
        items = agent_server.parse_claude_history_events(rows, None, expected_session_id=SANITIZER_CHAT_ID)
        self.assertEqual([(item["kind"], item["text"]) for item in items],
                         [("user", "/compact"), ("assistant", "Compacted"), ("assistant", "warning"),
                          ("user", "<local-command-stderr>warning</local-command-stderr>")])

    def test_incremental_seed_keeps_provenance_of_long_command(self) -> None:
        _provider, rows = self.native_compact_rows()
        args = "x" * 70_000
        rows[3]["message"]["content"] = ("<command-name>/compact</command-name>\n<command-message>compact"
                                         f"</command-message>\n<command-args>{args}</command-args>")
        full = agent_server.parse_claude_history_events(rows, None, expected_session_id=SANITIZER_CHAT_ID)
        self.assertEqual([(item["kind"], item["text"]) for item in full][-1], ("assistant", "Compacted"))
        path, offsets = self.compact_transcript(rows)
        # Cursor sits immediately after the >64 KiB wrapper record.
        self.assertGreater(offsets[3] - offsets[2], 65_536)
        self.assertEqual(self.parse_delta(path, offsets[3]), [("assistant", "Compacted")])
        # Full and incremental processing agree for every cursor position.
        expected = [(item["kind"], item["text"]) for item in full]
        for index, start in enumerate([0, *offsets[:-1]]):
            self.assertEqual(self.parse_delta(path, start)[-1], expected[-1], index)

    def test_quoted_local_command_markup_stays_human_text(self) -> None:
        _provider, rows = self.native_compact_rows()
        quoted = [rows[3] | {"parentUuid": self.compact_ids["summary"]},
                  rows[4] | {"parentUuid": self.compact_ids["other"]}]
        items = agent_server.parse_claude_history_events(quoted, None, expected_session_id=SANITIZER_CHAT_ID)
        self.assertEqual([item["kind"] for item in items], ["user", "user"])
        self.assertIn("<command-name>/compact</command-name>", items[0]["text"])
        self.assertIn("<local-command-stdout>", items[1]["text"])


class UnsyncedHistoryItemsTests(unittest.TestCase):
    """Pure selection logic: what does the timeline not have yet?"""

    def select(self, events, items):
        with patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ):
            return agent_server.unsynced_history_items(
                "chat-x",
                items,
                timeline_through_seq=len(events),
            )

    def test_nothing_new_when_the_timeline_already_shows_it_all(self) -> None:
        events = [
            {"type": "turn_started", "prompt": "hello"},
            {"type": "assistant_text", "text": "hi there"},
        ]
        self.assertEqual(
            self.select(events, [user("hello"), assistant("hi there")]), []
        )

    def test_returns_only_the_tail_added_elsewhere(self) -> None:
        events = [
            {"type": "turn_started", "prompt": "hello"},
            {"type": "assistant_text", "text": "hi there"},
        ]
        fresh = self.select(
            events,
            [
                user("hello"),
                assistant("hi there"),
                user("continued in the CLI"),
                assistant("answered in the CLI"),
            ],
        )
        self.assertEqual(
            fresh, [user("continued in the CLI"), assistant("answered in the CLI")]
        )

    def test_everything_is_new_for_an_empty_timeline(self) -> None:
        self.assertEqual(
            self.select([], [user("hello"), assistant("hi")]),
            [user("hello"), assistant("hi")],
        )

    def test_whitespace_differences_still_count_as_the_same_message(self) -> None:
        # The two sides reach the timeline through different cleaning paths.
        events = [{"type": "assistant_text", "text": "hi   there\n\n"}]
        self.assertEqual(self.select(events, [assistant("hi there")]), [])

    def test_a_repeated_message_is_matched_once_per_occurrence(self) -> None:
        # "continue" sent twice must not make the second one look already
        # imported.
        events = [
            {"type": "turn_started", "prompt": "continue"},
            {"type": "assistant_text", "text": "ok"},
        ]
        fresh = self.select(
            events, [user("continue"), assistant("ok"), user("continue")]
        )
        self.assertEqual(fresh, [user("continue")])

    def test_a_complete_duplicate_exchange_appended_later_is_not_hidden(self) -> None:
        events = [
            {"type": "turn_started", "prompt": "same question"},
            {"type": "assistant_text", "text": "same answer"},
        ]
        repeated_exchange = [
            user("same question"),
            assistant("same answer"),
        ]
        self.assertEqual(
            self.select(events, repeated_exchange + repeated_exchange),
            repeated_exchange,
        )

    def test_a_mid_history_mismatch_never_splices_a_duplicate(self) -> None:
        # If an older message fails to match, the safe outcome is importing
        # nothing extra - not re-inserting it in the middle of the chat.
        events = [
            {"type": "turn_started", "prompt": "hello"},
            {"type": "assistant_text", "text": "TIMELINE VERSION"},
            {"type": "turn_started", "prompt": "second"},
            {"type": "assistant_text", "text": "second reply"},
        ]
        fresh = self.select(
            events,
            [
                user("hello"),
                assistant("TRANSCRIPT VERSION"),
                user("second"),
                assistant("second reply"),
            ],
        )
        self.assertEqual(fresh, [])

    def test_turns_run_by_agentsdock_are_not_re_imported(self) -> None:
        # The transcript also contains everything this server ran itself.
        events = [
            {"type": "turn_started", "prompt": "asked from AgentsDock"},
            {"type": "assistant_text", "text": "answered to AgentsDock"},
        ]
        self.assertEqual(
            self.select(
                events,
                [user("asked from AgentsDock"), assistant("answered to AgentsDock")],
            ),
            [],
        )

    def test_claude_commentary_is_an_owned_provider_message(self) -> None:
        events = [
            {
                "seq": 11,
                "type": "turn_started",
                "backend": agent_server.BACKEND_CLAUDE,
                "prompt": "asked from AgentsDock",
            },
            {
                "seq": 12,
                "type": "reasoning_summary",
                "backend": agent_server.BACKEND_CLAUDE,
                "phase": "commentary",
                "text": "checking before the tool",
            },
        ]
        with patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ):
            fresh, consumed_seq = agent_server.reconcile_cursor_history_items(
                "chat-x",
                [
                    user("asked from AgentsDock"),
                    assistant("checking before the tool"),
                ],
                timeline_after_seq=10,
                timeline_through_seq=12,
            )

        self.assertEqual(fresh, [])
        self.assertEqual(consumed_seq, 12)

    def test_non_claude_commentary_is_not_a_provider_message_credit(self) -> None:
        events = [{
            "seq": 11,
            "type": "reasoning_summary",
            "backend": agent_server.BACKEND_CODEX,
            "phase": "commentary",
            "text": "Codex progress",
        }]
        with patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ):
            fresh, consumed_seq = agent_server.reconcile_cursor_history_items(
                "chat-x",
                [assistant("Codex progress")],
                timeline_after_seq=10,
                timeline_through_seq=11,
            )

        self.assertEqual(fresh, [assistant("Codex progress")])
        self.assertEqual(consumed_seq, 11)

    def test_compacted_scheduled_result_anchors_first_sync(self) -> None:
        events = [
            {"type": "turn_started", "prompt": "older human question"},
            {"type": "assistant_text", "text": "older human answer"},
            {
                "type": "turn_started",
                "purpose": "scheduled_job",
                "job_id": "job-monitor",
                "prompt": "monitor the fleet\n\n[legacy generated runtime suffix]",
            },
            {
                "type": "turn_finished",
                "purpose": "scheduled_job",
                "job_id": "job-monitor",
                "result_text": "fleet is healthy",
            },
        ]
        transcript = [
            user("older human question"),
            assistant("older human answer"),
            user("monitor the fleet"),
            assistant("fleet is healthy"),
        ]

        self.assertEqual(self.select(events, transcript), [])

    def test_job_summary_result_anchors_first_sync_after_compaction(self) -> None:
        events = [
            {"type": "turn_started", "prompt": "older human question"},
            {"type": "assistant_text", "text": "older human answer"},
            {
                "type": "job_summary",
                "purpose": "scheduled_job",
                "job_id": "job-monitor",
                "result_text": "latest compacted monitor report",
            },
        ]
        transcript = [
            user("older human question"),
            assistant("older human answer"),
            user("monitor the fleet"),
            assistant("latest compacted monitor report"),
        ]

        self.assertEqual(self.select(events, transcript), [])

    def test_cursor_keeps_external_prefix_before_timeline_owned_suffix(self) -> None:
        events = [
            {"seq": 11, "type": "turn_started", "prompt": "local after"},
            {"seq": 12, "type": "assistant_text", "text": "local answer"},
        ]
        delta = [
            user("external before"),
            assistant("external answer"),
            user("local after"),
            assistant("local answer"),
        ]
        with patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ):
            fresh, consumed_seq = agent_server.reconcile_cursor_history_items(
                "chat-x",
                delta,
                timeline_after_seq=10,
                timeline_through_seq=12,
            )
        self.assertEqual(
            fresh,
            [user("external before"), assistant("external answer")],
        )
        self.assertEqual(consumed_seq, 12)

    def test_cursor_consumes_repeated_timeline_occurrences_only_once(self) -> None:
        events = [
            {"seq": 11, "type": "turn_started", "prompt": "same question"},
            {"seq": 12, "type": "assistant_text", "text": "same answer"},
        ]
        pair = [user("same question"), assistant("same answer")]
        with patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ):
            fresh, consumed_seq = agent_server.reconcile_cursor_history_items(
                "chat-x",
                pair + pair,
                timeline_after_seq=10,
                timeline_through_seq=12,
            )
        self.assertEqual(fresh, pair)
        self.assertEqual(consumed_seq, 12)

    def test_cursor_scan_bounds_ownership_messages_not_raw_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            event_path = Path(tempdir) / "events.jsonl"
            events = [
                {"seq": 1, "type": "raw_event"},
                {
                    "seq": 2,
                    "type": "turn_started",
                    "prompt": "external message",
                    "imported": True,
                },
                {"seq": 3, "type": "tool_started"},
                {"seq": 4, "type": "tool_finished"},
                {"seq": 5, "type": "status"},
                {"seq": 6, "type": "raw_event"},
                {"seq": 7, "type": "turn_started", "prompt": "local message"},
            ]
            event_path.write_text(
                "".join(json.dumps(event) + "\n" for event in events),
                encoding="utf-8",
            )
            with patch.object(
                agent_server, "events_path", return_value=event_path
            ), patch.object(agent_server, "HISTORY_SYNC_EVENT_SCAN_LIMIT", 1):
                fresh, consumed_seq = agent_server.reconcile_cursor_history_items(
                    "chat-x",
                    [user("external message"), user("local message")],
                    timeline_after_seq=0,
                    timeline_through_seq=7,
                )

        self.assertEqual(fresh, [user("external message")])
        self.assertEqual(consumed_seq, 7)

    def test_goal_resume_control_boundary_does_not_duplicate_steered_history(self) -> None:
        prompt = "@Target Keep the original work running"
        events = [
            {"seq": 1, "type": "turn_finished", "run_id": "run_previous"},
            {"seq": 2, "type": "turn_started", "backend": "codex", "purpose": "codex_goal_resume",
             "run_id": "run_goal", "message": "Resuming the persistent Codex goal."},
            {"seq": 3, "type": "reasoning_summary", "phase": "commentary", "backend": "codex",
             "run_id": "run_goal", "item_id": "msg_progress", "text": "Starting the work"},
            {"seq": 4, "type": "turn_steered", "backend": "codex", "purpose": "codex_goal_resume",
             "run_id": "run_goal", "provider_turn_id": "turn_goal", "queued_id": "queued_user",
             "native_steer": True, "native_goal_steer": True, "provider_user_authored": True, "prompt": prompt},
            {"seq": 5, "type": "assistant_text", "phase": "final_answer", "backend": "codex",
             "run_id": "run_goal", "item_id": "msg_final", "provider_turn_id": "turn_goal", "text": "Done"},
            {"seq": 6, "type": "turn_finished", "run_id": "run_goal"},
        ]
        native = [
            {**assistant("Starting the work"), "provider_origin": {"provider": "codex", "kind": "assistant", "event_id": "msg_progress"}},
            {**user(prompt), "provider_user_authored": True,
             "provider_origin": {"provider": "codex", "kind": "user", "turn_id": "turn_goal"}},
            {**assistant("Done"), "provider_origin": {"provider": "codex", "kind": "assistant", "event_id": "msg_final"}},
        ]
        # An equal-text later exchange is a distinct occurrence, not another
        # copy to delete merely because it matches an earlier goal message.
        external = [user(prompt), assistant("Done")]
        with tempfile.TemporaryDirectory() as tempdir:
            event_path = Path(tempdir) / "events.jsonl"
            event_path.write_text("".join(json.dumps(event) + "\n" for event in events))
            with patch.object(agent_server, "events_path", return_value=event_path):
                fresh, consumed = agent_server.reconcile_cursor_history_items(
                    "chat-x", native + external, timeline_after_seq=1, timeline_through_seq=6)
        self.assertEqual(fresh, external)
        self.assertEqual(consumed, 6)

    def test_goal_history_scanner_keeps_real_user_input_and_attachment_credits(self) -> None:
        events = [
            {"seq": 1, "type": "turn_started", "backend": "codex", "purpose": "codex_goal_resume",
             "prompt": "A real request"},
            {"seq": 2, "type": "turn_started", "backend": "codex", "purpose": "codex_goal_resume",
             "prompt": "", "file_ids": ["image"]},
            {"seq": 3, "type": "turn_started", "backend": "codex", "prompt": ""},
        ]
        with tempfile.TemporaryDirectory() as tempdir:
            event_path = Path(tempdir) / "events.jsonl"
            event_path.write_text("".join(json.dumps(event) + "\n" for event in events))
            with patch.object(agent_server, "events_path", return_value=event_path):
                keys, _has_messages, _truncated = agent_server.history_timeline_message_keys(
                    "chat-x", timeline_after_seq=0, timeline_through_seq=3, tail=False, include_imported=False)
        self.assertEqual([seq for seq, _key in keys], [1, 2, 3])

    def test_cursor_ownership_credit_overflow_advances_across_front_windows(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            event_path = Path(tempdir) / "events.jsonl"
            events = [
                {
                    "seq": seq,
                    "type": "turn_started",
                    "prompt": f"local-{seq}",
                }
                for seq in range(1, 4)
            ]
            event_path.write_text(
                "".join(json.dumps(event) + "\n" for event in events),
                encoding="utf-8",
            )
            with patch.object(
                agent_server, "events_path", return_value=event_path
            ), patch.object(agent_server, "HISTORY_SYNC_EVENT_SCAN_LIMIT", 2):
                first_fresh, first_consumed_seq = (
                    agent_server.reconcile_cursor_history_items(
                        "chat-x",
                        [user("local-1"), user("local-2")],
                        timeline_after_seq=0,
                        timeline_through_seq=3,
                    )
                )
                second_fresh, second_consumed_seq = (
                    agent_server.reconcile_cursor_history_items(
                        "chat-x",
                        [user("local-3")],
                        timeline_after_seq=first_consumed_seq,
                        timeline_through_seq=3,
                    )
                )

        self.assertEqual(first_fresh, [])
        self.assertEqual(first_consumed_seq, 2)
        self.assertEqual(second_fresh, [])
        self.assertEqual(second_consumed_seq, 3)

    def test_cursor_scan_fails_closed_on_malformed_physical_event(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            event_path = Path(tempdir) / "events.jsonl"
            event_path.write_text(
                json.dumps({
                    "seq": 1,
                    "type": "turn_started",
                    "prompt": "local-1",
                })
                + "\n{malformed}\n"
                + json.dumps({
                    "seq": 3,
                    "type": "turn_started",
                    "prompt": "local-3",
                })
                + "\n",
                encoding="utf-8",
            )
            with patch.object(
                agent_server, "events_path", return_value=event_path
            ):
                with self.assertRaisesRegex(ValueError, "malformed event"):
                    agent_server.reconcile_cursor_history_items(
                        "chat-x",
                        [user("local-1"), user("local-3")],
                        timeline_after_seq=0,
                        timeline_through_seq=3,
                    )

    def test_initial_alignment_ignores_nonmessage_suffix_volume(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            event_path = Path(tempdir) / "events.jsonl"
            events = [
                {"seq": 1, "type": "turn_started", "prompt": "existing"},
                {"seq": 2, "type": "assistant_text", "text": "answer"},
                *[
                    {"seq": seq, "type": "raw_event", "payload": f"raw-{seq}"}
                    for seq in range(3, 9)
                ],
            ]
            event_path.write_text(
                "".join(json.dumps(event) + "\n" for event in events),
                encoding="utf-8",
            )
            existing = [user("existing"), assistant("answer")]
            appended = [user("outside"), assistant("outside answer")]
            with patch.object(
                agent_server, "events_path", return_value=event_path
            ), patch.object(agent_server, "HISTORY_SYNC_EVENT_SCAN_LIMIT", 2):
                unchanged = agent_server.unsynced_history_items(
                    "chat-x",
                    existing,
                    timeline_through_seq=8,
                )
                fresh = agent_server.unsynced_history_items(
                    "chat-x",
                    existing + appended,
                    timeline_through_seq=8,
                )

        self.assertEqual(unchanged, [])
        self.assertEqual(fresh, appended)


class ClaudeHistoryMessageIdentityTests(unittest.TestCase):
    provider_id = "11111111-1111-4111-8111-111111111111"
    message_id = "22222222-2222-4222-8222-222222222222"
    later_id = "33333333-3333-4333-8333-333333333333"
    raw_text = "✅ **上线了**\n\nThe server is ready."

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="claude-history-identity-")
        self.addCleanup(folder.cleanup)
        self.event_path = Path(folder.name) / "events.jsonl"
        patcher = patch.object(agent_server, "events_path", return_value=self.event_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, events):
        self.events = [{"seq": index, "run_id": "run_live", **event} for index, event in enumerate(events, 1)]
        self.event_path.write_text("".join(json.dumps(event) + "\n" for event in self.events), encoding="utf-8")

    def source(self, text=None, message_id=None, provider_id=None):
        return agent_server.claude_history_event_item({
            "type": "assistant", "uuid": message_id or self.message_id,
            "sessionId": provider_id or self.provider_id,
            "message": {"content": [{"type": "text", "text": text or self.raw_text}]},
        })

    def live(self, *, identity=True, blocks=None):
        text = agent_server.clean_assistant_text(self.raw_text)
        parts = blocks or [text]
        self.write([
            {"type": "turn_started", "backend": "claude", "prompt": "Publish it"},
            {"type": "provider_session", "backend": "claude", "provider_session_id": self.provider_id},
            *[{"type": "reasoning_summary", "backend": "claude", "phase": "commentary", "text": part,
               **({"provider_message_id": self.message_id} if identity else {})} for part in parts],
            {"type": "tool_finished"},
            {"type": "assistant_text", "text": "\n\n".join(parts)},
            {"type": "turn_finished", "backend": "claude", "result_text": "\n\n".join(parts),
             "provider_session_id": self.provider_id},
        ])

    def cursor(self, items, after=1):
        return agent_server.reconcile_cursor_history_items(
            "test-chat", items, timeline_after_seq=after, timeline_through_seq=len(self.events),
        )

    def initial(self, items):
        return agent_server.unsynced_history_items("test-chat", items, timeline_through_seq=len(self.events))

    def test_decorated_reply_is_owned_in_initial_and_cursor_sync(self):
        self.live()
        item = self.source()
        self.assertEqual(self.initial([user("Publish it"), item]), [])
        self.assertEqual(self.cursor([item]), ([], len(self.events)))
        self.assertEqual(item["text"], self.raw_text)  # matching never rewrites presentation

    def test_same_uuid_wins_over_rendering_and_preserves_later_distinct_reply(self):
        self.live()
        owned = self.source("Provider rendering differs beyond decorations")
        external = self.source(message_id=self.later_id)
        self.assertEqual(self.cursor([owned, external]), ([external], len(self.events)))
        self.assertEqual(self.initial([user("Publish it"), owned, external]), [external])

    def test_reverse_anchor_prefers_uuid_and_not_newer_same_text(self):
        self.live()
        owned = self.source()
        external = self.source(message_id=self.later_id)
        self.assertEqual(self.initial([user("Older unmatched question"), owned, external]), [external])

    def test_conflicting_message_or_provider_identity_never_uses_text_fallback(self):
        self.live()
        for external in (self.source(message_id=self.later_id), self.source(provider_id=self.later_id)):
            with self.subTest(origin=external["provider_origin"]):
                self.assertEqual(self.cursor([external]), ([external], 1))
                self.assertEqual(self.initial([user("Publish it"), external]), [external])

    def test_missing_live_identity_does_not_hide_decorated_occurrences(self):
        self.live(identity=False)
        first, later = self.source(), self.source(message_id=self.later_id)
        self.assertEqual(self.cursor([first, later]), ([first, later], 1))
        self.assertEqual(self.initial([user("Publish it"), first, later]), [first, later])

    def test_identityless_source_cannot_consume_known_live_message_credit(self):
        self.live()
        unknown = assistant(self.raw_text)
        owned = self.source()
        self.assertEqual(self.cursor([unknown, owned]), ([unknown], len(self.events)))

    def test_multiple_text_blocks_and_final_echo_are_one_identity_credit(self):
        self.live(blocks=["First block", "Second block"])
        first = self.source("✅ First block\nSecond block")
        later = self.source("✅ First block\nSecond block", message_id=self.later_id)
        self.assertEqual(self.cursor([first, later]), ([later], len(self.events)))
        self.assertEqual(self.initial([user("Publish it"), first, later]), [later])
        self.assertEqual(self.initial([user("Unmatched older question"), first, later]), [later])

    def test_terminal_echo_after_cursor_watermark_is_not_a_new_credit(self):
        self.live()
        later = self.source(message_id=self.later_id)
        self.assertEqual(self.cursor([], after=3), ([], len(self.events)))
        self.assertEqual(self.cursor([later], after=3), ([later], len(self.events)))

    def test_front_scan_cap_keeps_next_distinct_identity_for_next_window(self):
        self.live()
        self.write([*self.events,
            {"type": "reasoning_summary", "backend": "claude", "phase": "commentary", "text": "Another reply",
             "provider_message_id": self.later_id, "run_id": "run_next"},
        ])
        with patch.object(agent_server, "HISTORY_SYNC_EVENT_SCAN_LIMIT", 1):
            fresh, consumed = self.cursor([self.source()])
            self.assertEqual(fresh, [])
            self.assertEqual(consumed, 5)
            self.assertEqual(self.cursor([self.source("Another reply", message_id=self.later_id)], after=consumed), ([], len(self.events)))

    def test_compacted_display_prefix_is_not_canonical_fallback_proof(self):
        self.live(identity=False)
        external = {**self.source(), "source_text_sha256": agent_server.history_dedup_key("assistant", self.raw_text + " unseen suffix")[1]}
        self.assertEqual(self.cursor([external]), ([external], 1))

    def test_other_backend_and_user_text_do_not_gain_decoration_equivalence(self):
        self.write([{"type": "assistant_text", "backend": "codex", "text": "Ready"}])
        external = self.source("✅ Ready")
        self.assertEqual(self.cursor([external], after=0), ([external], 0))
        self.write([{"type": "turn_started", "backend": "claude", "prompt": "Ready"}])
        self.assertEqual(self.cursor([user("✅ Ready")], after=0), ([user("✅ Ready")], 0))
        self.write([{"type": "assistant_text", "backend": "codex", "text": "Ready",
                     "provider_origin": self.source()["provider_origin"]}])
        self.assertEqual(self.cursor([external], after=0), ([external], 0))

    def test_existing_prune_does_not_recognize_emoji_copy_and_dry_run_is_read_only(self):
        self.live()
        self.write([*self.events,
            {"type": "history_imported", "run_id": "import_fixture", "backend": "claude"},
            {"type": "assistant_text", "run_id": "import_fixture", "backend": "claude", "imported": True,
             "text": self.raw_text, "provider_origin": self.source()["provider_origin"]},
            {"type": "turn_finished", "run_id": "import_fixture", "backend": "claude", "imported": True},
        ])
        before = self.event_path.read_bytes()
        summary = agent_server.prune_duplicate_imported_history_sync("test-chat", dry_run=True)
        self.assertEqual(summary["removed_events"], 0)
        self.assertEqual(self.event_path.read_bytes(), before)


    def wake_sequence(self, **overrides):
        self.write([
            {"type": "turn_finished", "run_id": "previous"},
            {"type": "turn_started", "backend": "claude", "prompt": "",
             "purpose": "provider_background_wake", "metadata_only": True,
             "provider_generated": True, "file_ids": [], **overrides},
            {"type": "provider_session", "backend": "claude", "provider_session_id": self.provider_id},
            {"type": "assistant_text", "backend": "claude", "text": "Background finished",
             "provider_message_id": self.message_id},
            {"type": "turn_finished", "backend": "claude", "result_text": "Background finished"},
            {"type": "turn_started", "run_id": "next", "backend": "claude", "prompt": "Next request"},
            {"type": "provider_session", "run_id": "next", "backend": "claude", "provider_session_id": self.provider_id},
            {"type": "assistant_text", "run_id": "next", "backend": "claude", "text": "Next reply",
             "provider_message_id": self.later_id},
            {"type": "turn_finished", "run_id": "next", "backend": "claude", "result_text": "Next reply"},
        ])
        return [self.source("Background finished"), user("Next request"), self.source("Next reply", self.later_id)]

    def test_native_background_wake_is_not_an_empty_user_credit(self):
        items = self.wake_sequence()
        self.assertEqual(self.cursor(items), ([], len(self.events)))
        self.assertEqual(self.initial(items), [])

    def test_update_continuation_does_not_block_owned_reply_and_queued_exchange(self):
        items = self.wake_sequence(
            purpose="server_update_continuation", metadata_only=False,
            provider_user_authored=False, queued_id="queued_" + "a" * 16,
            provider_input_sha256="b" * 64,
        )
        self.assertEqual(self.cursor(items), ([], len(self.events)))
        self.assertEqual(self.initial(items), [])
        # Identical later human text and distinct provider output remain real.
        repeat = user("Next request")
        later = self.source("Next reply", message_id="distinct-later-message")
        self.assertEqual(self.cursor([*items, repeat, later]), ([repeat, later], len(self.events)))
        self.assertEqual(self.cursor(items[:1]), ([], 4))
        self.assertEqual(self.cursor(items[1:], after=4), ([], len(self.events)))

        # Lifecycle provenance does not itself hide provider input. That input
        # still reaches the exact source/run/checkpoint filter unchanged.
        internal = user("Continuing after server update")
        self.assertEqual(self.cursor([internal, *items]), ([internal], len(self.events)))

    def test_update_continuation_requires_generated_provenance(self):
        for overrides in (
            {"provider_generated": False}, {"provider_user_authored": True},
            {"prompt": "Real user text"}, {"file_ids": ["file"]},
            {"imported": True}, {"backend": "codex"},
            {"queued_id": "ordinary-queue"}, {"provider_input_sha256": "invalid"},
            *({key: "human-request"} for key in (
                "client_request_id", "client_user_message_id", "clientUserMessageId", "client_id", "clientId")),
        ):
            with self.subTest(overrides=overrides):
                self.wake_sequence(**{
                    "purpose": "server_update_continuation", "metadata_only": False,
                    "provider_generated": True, "provider_user_authored": False,
                    "queued_id": "queued_" + "a" * 16, "provider_input_sha256": "b" * 64,
                    **overrides,
                })
                keys, _, _ = agent_server.history_timeline_message_keys(
                    "test-chat", timeline_after_seq=1, timeline_through_seq=len(self.events),
                    tail=False, include_imported=True,
                )
                self.assertEqual(keys[0][0], 2)

    def test_active_goal_between_owned_messages_is_preserved_once(self):
        items = self.wake_sequence()
        goal = user("/goal Finish the current task")
        self.assertEqual(self.cursor([*items[:2], goal, items[2]]), ([goal], len(self.events)))

    def test_genuine_external_repeat_after_wake_is_not_suppressed(self):
        items = self.wake_sequence()
        repeat = user("Next request")
        self.assertEqual(self.cursor([*items, repeat]), ([repeat], len(self.events)))
        self.assertEqual(self.initial([*items, repeat]), [repeat])

    def test_partial_cursor_stops_at_owned_reply_then_consumes_next_request(self):
        items = self.wake_sequence()
        self.assertEqual(self.cursor(items[:1]), ([], 4))
        self.assertEqual(self.cursor(items[1:], after=4), ([], len(self.events)))

    def test_wake_label_alone_never_erases_user_credit(self):
        for overrides in ({"metadata_only": False}, {"provider_generated": False},
                          {"provider_user_authored": True}, {"imported": True},
                          {"backend": "codex"}, {"file_ids": ["attachment"]},
                          {"prompt": "Real user text"}):
            with self.subTest(overrides=overrides):
                self.wake_sequence(**overrides)
                # Imported rows are already excluded from ordinary delta credits.
                keys, _, _ = agent_server.history_timeline_message_keys(
                    "test-chat", timeline_after_seq=1, timeline_through_seq=len(self.events),
                    tail=False, include_imported=True,
                )
                self.assertEqual(keys[0][0], 2)


class CodexGoalHistoryMatchingTests(unittest.TestCase):
    provider = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="codex-goal-history-")
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "events.jsonl"
        patcher = patch.object(agent_server, "events_path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        owner = {"run_id": "goal-run", "purpose": "codex_goal_resume"}
        self.events = [
            {"type": "turn_started", "backend": "codex", "thread_id": self.provider, **owner},
            {"type": "assistant_text", "item_id": "item-1", "provider_turn_id": "turn-1", "text": "First answer.", **owner},
            {"type": "reasoning_summary", "phase": "commentary", "item_id": "item-2",
             "provider_turn_id": "turn-2", "text": "Second answer.", **owner},
            {"type": "turn_finished", "backend": "codex", "status": "interrupted",
             "result_text": "Second answer.", **owner},
        ]
        self.write()

    def write(self):
        self.path.write_text("".join(json.dumps({"seq": index, "id": f"native-{index}", **event}) + "\n"
                                     for index, event in enumerate(self.events, 1)))

    def source(self, number, *, distinct=False):
        return {"kind": "assistant", "text": "First answer." if number == 1 else "Second answer.",
                "provider_origin": {"provider": "codex", "kind": "assistant", "session_id": self.provider,
                    "turn_id": f"turn-{number}", "event_id": f"{'external' if distinct else 'item'}-{number}",
                    "timestamp": f"2026-10-01T10:0{number}:00Z"}}

    def test_promptless_goal_and_public_output_use_exact_filter_in_all_sync_modes(self):
        source = [self.source(1, distinct=True), self.source(1), self.source(2, distinct=True), self.source(2)]
        expected = [source[0], source[2]]
        for tail in (False, True):
            keys, _has_messages, _truncated = agent_server.history_timeline_message_keys(
                "chat", timeline_after_seq=0, timeline_through_seq=4, tail=tail, include_imported=True,
            )
            self.assertEqual(keys, [])
        first_sync = agent_server.unsynced_history_items("chat", source, timeline_through_seq=4)
        for bootstrap in (False, True):
            fresh, consumed = agent_server.reconcile_cursor_history_items(
                "chat", source, timeline_after_seq=0, timeline_through_seq=4, bootstrap=bootstrap,
            )
            self.assertEqual(consumed, 4)
            self.assertEqual(fresh, source)
            self.assertEqual(filter_native_codex_history_items("chat", self.provider, self.path, fresh), expected)
        self.assertEqual(filter_native_codex_history_items("chat", self.provider, self.path, first_sync), expected)

    def test_real_prompt_and_imported_goal_lookalike_keep_existing_credits(self):
        self.events[0]["prompt"] = "A real human message"
        self.events[1]["imported"] = True
        self.write()
        keys, _has_messages, _truncated = agent_server.history_timeline_message_keys(
            "chat", timeline_after_seq=0, timeline_through_seq=4, tail=True, include_imported=True,
        )
        self.assertEqual(keys, [(1, agent_server.history_dedup_key("user", "A real human message")),
                               (2, agent_server.history_dedup_key("assistant", "First answer."))])


class SyncProviderHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.transcript = Path(self.tempdir.name) / "rollout.jsonl"
        self.transcript.write_text("", encoding="utf-8")
        self.sess = {
            "id": "chat-sync",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": "thread-1",
        }

    async def test_appends_only_the_externally_added_tail(self) -> None:
        items = [
            user("hello"),
            assistant("hi there"),
            user("continued in the CLI"),
            assistant("answered in the CLI"),
        ]
        events = [
            {"type": "turn_started", "prompt": "hello"},
            {"type": "assistant_text", "text": "hi there"},
        ]
        appended: list[tuple[str, dict]] = []

        async def fake_append_batch(session_id, event_specs):
            appended.extend(event_specs)
            return [
                {"seq": index, "type": event_type, **payload}
                for index, (event_type, payload) in enumerate(event_specs, 1)
            ]

        with patch.object(
            agent_server,
            "load_provider_history_with_cursor",
            return_value=(self.transcript, items, None, False),
        ), patch.object(
            agent_server, "read_events", return_value=events
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server, "last_event_seq_from_file", return_value=len(events)
        ), patch.object(
            agent_server, "append_durable_event_batch", fake_append_batch
        ):
            result = await agent_server.sync_provider_history(self.sess)

        self.assertEqual(result["imported"], 2)
        prompts = [p.get("prompt") for t, p in appended if t == "turn_started"]
        texts = [p.get("text") for t, p in appended if t == "assistant_text"]
        self.assertEqual(prompts, ["continued in the CLI"])
        self.assertEqual(texts, ["answered in the CLI"])
        # The already-shown opening must not be replayed.
        self.assertNotIn("hello", prompts)
        self.assertNotIn("hi there", texts)

    async def test_up_to_date_transcript_appends_nothing_at_all(self) -> None:
        # Opening a chat repeatedly must not keep adding landmark events.
        items = [user("hello"), assistant("hi there")]
        events = [
            {"type": "turn_started", "prompt": "hello"},
            {"type": "assistant_text", "text": "hi there"},
        ]
        appended: list[str] = []

        async def fake_append(session_id, event_type, payload=None):
            appended.append(event_type)
            return {}

        with patch.object(
            agent_server,
            "load_provider_history_with_cursor",
            return_value=(self.transcript, items, None, False),
        ), patch.object(
            agent_server, "read_events", return_value=events
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server, "last_event_seq_from_file", return_value=len(events)
        ), patch.object(
            agent_server, "append_event", fake_append
        ):
            result = await agent_server.sync_provider_history(self.sess)

        self.assertEqual(result["imported"], 0)
        self.assertEqual(appended, [])

    async def test_session_without_a_provider_id_is_skipped(self) -> None:
        result = await agent_server.sync_provider_history(
            {"id": "chat-none", "backend": agent_server.BACKEND_CODEX}
        )
        self.assertEqual(result["imported"], 0)


class DurableHistoryCursorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        # Native history proof reads the durable ledger directly, not the
        # read_events mock. Keep that real evidence inside this test's state.
        self.enterContext(patch.object(
            agent_server, "events_path",
            side_effect=lambda session_id: Path(self.tempdir.name) / f"{session_id}-events.jsonl",
        ))

    @staticmethod
    def codex_provider_id(label: str) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"history-cursor-fixture:{label}"))

    @staticmethod
    def write_event_ledger(path: Path, events: list[dict]) -> None:
        path.write_text(
            "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events),
            encoding="utf-8",
        )

    @staticmethod
    def timeline_event(seq: int, item: dict[str, str]) -> dict:
        if item["kind"] == "user":
            return {"seq": seq, "type": "turn_started", "prompt": item["text"]}
        return {"seq": seq, "type": "assistant_text", "text": item["text"]}

    @staticmethod
    def fake_read_events(events: list[dict]):
        def read(
            _session_id,
            *,
            after=0,
            before=None,
            limit=1000,
            tail=False,
            **_kwargs,
        ):
            selected = [
                event
                for event in events
                if int(event.get("seq") or 0) > int(after or 0)
                and (before is None or int(event.get("seq") or 0) < int(before))
            ]
            return selected[-limit:] if tail else selected[:limit]

        return read

    @staticmethod
    def fake_append_events(events: list[dict], batches: list[list[tuple[str, dict]]]):
        async def append(_session_id, event_specs):
            specs = list(event_specs)
            batches.append(specs)
            committed = []
            next_seq = int(events[-1]["seq"]) + 1 if events else 1
            for event_type, payload in specs:
                event = {"seq": next_seq, "type": event_type, **payload}
                events.append(event)
                committed.append(event)
                next_seq += 1
            DurableHistoryCursorTests.write_event_ledger(agent_server.events_path(_session_id), events)
            return committed

        return append

    @staticmethod
    def last_seq(events: list[dict]):
        def read(path):
            # Tests may add local events between sync passes. Mirror those too
            # before the real native-proof filter consumes the ledger.
            DurableHistoryCursorTests.write_event_ledger(path, events)
            return int(events[-1]["seq"]) if events else 0

        return read

    async def test_full_window_duplicate_pair_append_survives_rollover(self) -> None:
        maximum = agent_server.normalized_history_import_limit(None)
        self.assertGreaterEqual(maximum, 4)
        repeated_pair = [
            user("same rollover question"),
            assistant("same rollover answer"),
        ]
        prefix = [
            (user if index % 2 == 0 else assistant)(f"unique-{index}")
            for index in range(maximum - len(repeated_pair))
        ]
        baseline = prefix + repeated_pair

        for backend in (agent_server.BACKEND_CLAUDE, agent_server.BACKEND_CODEX):
            with self.subTest(backend=backend):
                transcript = Path(self.tempdir.name) / f"{backend}.jsonl"
                transcript.write_text(
                    "".join(
                        provider_line(backend, item["kind"], item["text"])
                        for item in baseline
                    ),
                    encoding="utf-8",
                )
                provider_field = (
                    "claude_session_id"
                    if backend == agent_server.BACKEND_CLAUDE
                    else "codex_thread_id"
                )
                sess = {
                    "id": f"rollover-{backend}",
                    "backend": backend,
                    provider_field: (
                        self.codex_provider_id("rollover")
                        if backend == agent_server.BACKEND_CODEX else f"provider-{backend}"
                    ),
                }
                live = {sess["id"]: dict(sess)}
                events = [
                    self.timeline_event(index, item)
                    for index, item in enumerate(baseline, 1)
                ]
                batches: list[list[tuple[str, dict]]] = []
                save = AsyncMock()
                with patch.object(agent_server.STORE, "sessions", live), patch.object(
                    agent_server.STORE, "save", save
                ), patch.object(
                    agent_server, "provider_history_path", return_value=transcript
                ), patch.object(
                    agent_server,
                    "read_events",
                    side_effect=self.fake_read_events(events),
                ), patch.object(
                    agent_server,
                    "history_timeline_message_keys",
                    side_effect=fake_history_timeline_scan(events),
                ), patch.object(
                    agent_server,
                    "last_event_seq_from_file",
                    side_effect=self.last_seq(events),
                ), patch.object(
                    agent_server,
                    "append_durable_event_batch",
                    side_effect=self.fake_append_events(events, batches),
                ):
                    initial = await agent_server.sync_provider_history(dict(sess))
                    # Exercise the durable JSON representation rather than
                    # relying on process-local cursor identity.
                    live[sess["id"]] = json.loads(json.dumps(live[sess["id"]]))
                    with transcript.open("a", encoding="utf-8") as stream:
                        stream.write(
                            "".join(
                                provider_line(backend, item["kind"], item["text"])
                                for item in repeated_pair
                            )
                        )
                    appended = await agent_server.sync_provider_history(dict(sess))
                    unchanged = await agent_server.sync_provider_history(dict(sess))

                self.assertEqual(initial["imported"], 0)
                self.assertEqual(appended["imported"], 2)
                self.assertEqual(unchanged["imported"], 0)
                imported_messages = [
                    (
                        user(payload["prompt"])
                        if event_type == "turn_started"
                        else assistant(payload["text"])
                    )
                    for batch in batches
                    for event_type, payload in batch
                    if event_type in {"turn_started", "assistant_text"}
                ]
                self.assertEqual(imported_messages, repeated_pair)

    async def test_more_than_message_cap_drains_from_front_across_passes(self) -> None:
        maximum = agent_server.normalized_history_import_limit(None)
        transcript = Path(self.tempdir.name) / "overflow.jsonl"
        transcript.write_text("", encoding="utf-8")
        sess = {
            "id": "overflow",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("overflow"),
        }
        live = {sess["id"]: dict(sess)}
        events: list[dict] = []
        batches: list[list[tuple[str, dict]]] = []
        external_items = [
            (user if index % 2 == 0 else assistant)(f"overflow-{index}")
            for index in range(maximum)
        ]
        local_pair = [user("local after cap"), assistant("local answer after cap")]
        appended_items = external_items + local_pair
        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", new=AsyncMock()
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server,
            "read_events",
            side_effect=self.fake_read_events(events),
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server,
            "last_event_seq_from_file",
            side_effect=self.last_seq(events),
        ), patch.object(
            agent_server,
            "append_durable_event_batch",
            side_effect=self.fake_append_events(events, batches),
        ):
            baseline = await agent_server.sync_provider_history(dict(sess))
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    "".join(
                        provider_line(
                            agent_server.BACKEND_CODEX,
                            item["kind"],
                            item["text"],
                        )
                        for item in appended_items
                    )
                )
            events.extend(
                self.timeline_event(index, item)
                for index, item in enumerate(local_pair, 1)
            )
            first = await agent_server.sync_provider_history(dict(sess))
            partial_cursor = dict(live[sess["id"]]["_history_sync_cursor"])
            second = await agent_server.sync_provider_history(dict(sess))
            third = await agent_server.sync_provider_history(dict(sess))

        self.assertEqual(baseline["imported"], 0)
        self.assertEqual(
            [first["imported"], second["imported"], third["imported"]],
            [maximum, 0, 0],
        )
        self.assertFalse(partial_cursor["timeline_pending_active"])
        self.assertEqual(partial_cursor["timeline_pending_through_seq"], 0)
        self.assertLess(partial_cursor["source_offset"], transcript.stat().st_size)
        imported_messages = [
            payload.get("prompt") if event_type == "turn_started" else payload.get("text")
            for batch in batches
            for event_type, payload in batch
            if event_type in {"turn_started", "assistant_text"}
        ]
        self.assertEqual(imported_messages, [item["text"] for item in external_items])
        self.assertFalse(
            live[sess["id"]]["_history_sync_cursor"]["timeline_pending_active"]
        )

    async def test_partial_batches_include_new_local_credits_between_passes(self) -> None:
        transcript = Path(self.tempdir.name) / "interleaved-passes.jsonl"
        transcript.write_text("", encoding="utf-8")
        sess = {
            "id": "interleaved-passes",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("interleaved-passes"),
        }
        live = {sess["id"]: dict(sess)}
        events: list[dict] = []
        batches: list[list[tuple[str, dict]]] = []
        external_pair = [user("outside first"), assistant("outside answer")]
        old_local_pair = [user("old local"), assistant("old local answer")]
        new_local_pair = [user("new local"), assistant("new local answer")]
        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", new=AsyncMock()
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server,
            "read_events",
            side_effect=self.fake_read_events(events),
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server,
            "last_event_seq_from_file",
            side_effect=self.last_seq(events),
        ), patch.object(
            agent_server,
            "append_durable_event_batch",
            side_effect=self.fake_append_events(events, batches),
        ):
            baseline = await agent_server.sync_provider_history(dict(sess), limit=2)
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    "".join(
                        provider_line(
                            agent_server.BACKEND_CODEX,
                            item["kind"],
                            item["text"],
                        )
                        for item in external_pair + old_local_pair
                    )
                )
            events.extend(
                self.timeline_event(index, item)
                for index, item in enumerate(old_local_pair, 1)
            )
            first = await agent_server.sync_provider_history(dict(sess), limit=2)

            next_seq = int(events[-1]["seq"]) + 1
            events.extend(
                self.timeline_event(next_seq + index, item)
                for index, item in enumerate(new_local_pair)
            )
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    "".join(
                        provider_line(
                            agent_server.BACKEND_CODEX,
                            item["kind"],
                            item["text"],
                        )
                        for item in new_local_pair
                    )
                )
            second = await agent_server.sync_provider_history(dict(sess), limit=2)
            third = await agent_server.sync_provider_history(dict(sess), limit=2)
            unchanged = await agent_server.sync_provider_history(dict(sess), limit=2)

        self.assertEqual(
            [
                baseline["imported"],
                first["imported"],
                second["imported"],
                third["imported"],
                unchanged["imported"],
            ],
            [0, 2, 0, 0, 0],
        )
        imported_messages = [
            payload.get("prompt")
            if event_type == "turn_started"
            else payload.get("text")
            for batch in batches
            for event_type, payload in batch
            if event_type in {"turn_started", "assistant_text"}
        ]
        self.assertEqual(imported_messages, [item["text"] for item in external_pair])
        self.assertEqual(
            live[sess["id"]]["_history_sync_cursor"]["source_offset"],
            transcript.stat().st_size,
        )

    async def test_partial_jsonl_line_is_not_crossed_and_imports_once_when_completed(self) -> None:
        transcript = Path(self.tempdir.name) / "partial.jsonl"
        transcript.write_text("", encoding="utf-8")
        sess = {
            "id": "partial",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("partial"),
        }
        live = {sess["id"]: dict(sess)}
        events: list[dict] = []
        batches: list[list[tuple[str, dict]]] = []
        encoded = provider_line(
            agent_server.BACKEND_CODEX,
            "user",
            "completed later",
        ).encode("utf-8")
        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", new=AsyncMock()
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server,
            "read_events",
            side_effect=self.fake_read_events(events),
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server,
            "last_event_seq_from_file",
            side_effect=self.last_seq(events),
        ), patch.object(
            agent_server,
            "append_durable_event_batch",
            side_effect=self.fake_append_events(events, batches),
        ):
            await agent_server.sync_provider_history(dict(sess))
            with transcript.open("ab") as stream:
                stream.write(encoded[:-1])
            partial = await agent_server.sync_provider_history(dict(sess))
            partial_offset = live[sess["id"]]["_history_sync_cursor"]["source_offset"]
            with transcript.open("ab") as stream:
                stream.write(b"\n")
            complete = await agent_server.sync_provider_history(dict(sess))
            unchanged = await agent_server.sync_provider_history(dict(sess))

        self.assertEqual(partial["imported"], 0)
        self.assertEqual(partial_offset, 0)
        self.assertEqual(complete["imported"], 1)
        self.assertEqual(unchanged["imported"], 0)
        self.assertEqual(len(batches), 1)

    async def test_identical_prefix_atomic_replacement_continues_cursor(self) -> None:
        transcript = Path(self.tempdir.name) / "replace.jsonl"
        original = provider_line(agent_server.BACKEND_CODEX, "user", "existing")
        transcript.write_text(original, encoding="utf-8")
        sess = {
            "id": "replace",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("replace"),
        }
        live = {sess["id"]: dict(sess)}
        events = [self.timeline_event(1, user("existing"))]
        batches: list[list[tuple[str, dict]]] = []
        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", new=AsyncMock()
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server,
            "read_events",
            side_effect=self.fake_read_events(events),
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server,
            "last_event_seq_from_file",
            side_effect=self.last_seq(events),
        ), patch.object(
            agent_server,
            "append_durable_event_batch",
            side_effect=self.fake_append_events(events, batches),
        ):
            initial = await agent_server.sync_provider_history(dict(sess))
            original_ino = transcript.stat().st_ino
            replacement = transcript.with_suffix(".next")
            replacement.write_text(
                original
                + provider_line(
                    agent_server.BACKEND_CODEX,
                    "assistant",
                    "from replacement",
                ),
                encoding="utf-8",
            )
            os.replace(replacement, transcript)
            appended = await agent_server.sync_provider_history(dict(sess))

        self.assertEqual(initial["imported"], 0)
        self.assertNotEqual(original_ino, transcript.stat().st_ino)
        self.assertEqual(appended["imported"], 1)
        self.assertEqual(
            [
                payload["text"]
                for batch in batches
                for event_type, payload in batch
                if event_type == "assistant_text"
            ],
            ["from replacement"],
        )

    async def test_divergent_replacement_fails_closed_without_cursor_advance(self) -> None:
        transcript = Path(self.tempdir.name) / "divergent.jsonl"
        transcript.write_text(
            provider_line(agent_server.BACKEND_CODEX, "user", "existing prefix"),
            encoding="utf-8",
        )
        sess = {
            "id": "divergent",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("divergent"),
        }
        live = {sess["id"]: dict(sess)}
        events = [self.timeline_event(1, user("existing prefix"))]
        batches: list[list[tuple[str, dict]]] = []
        save = AsyncMock()
        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", save
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server,
            "read_events",
            side_effect=self.fake_read_events(events),
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server,
            "last_event_seq_from_file",
            side_effect=self.last_seq(events),
        ), patch.object(
            agent_server,
            "append_durable_event_batch",
            side_effect=self.fake_append_events(events, batches),
        ):
            await agent_server.sync_provider_history(dict(sess))
            old_cursor = json.loads(
                json.dumps(live[sess["id"]]["_history_sync_cursor"])
            )
            replacement = transcript.with_suffix(".next")
            replacement.write_text(
                provider_line(
                    agent_server.BACKEND_CODEX,
                    "user",
                    "different prefix with enough bytes",
                ),
                encoding="utf-8",
            )
            os.replace(replacement, transcript)
            with self.assertRaisesRegex(ValueError, "no longer extends"):
                await agent_server.sync_provider_history(dict(sess))

        self.assertEqual(live[sess["id"]]["_history_sync_cursor"], old_cursor)
        self.assertEqual(save.await_count, 1)
        self.assertEqual(batches, [])

    async def test_append_between_snapshot_and_parse_does_not_advance_cursor(self) -> None:
        transcript = Path(self.tempdir.name) / "mutated.jsonl"
        transcript.write_text(
            provider_line(agent_server.BACKEND_CODEX, "user", "existing"),
            encoding="utf-8",
        )
        sess = {
            "id": "mutated",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("mutated"),
        }
        live = {sess["id"]: dict(sess)}
        events = [self.timeline_event(1, user("existing"))]
        save = AsyncMock()
        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", save
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server,
            "read_events",
            side_effect=self.fake_read_events(events),
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server,
            "last_event_seq_from_file",
            side_effect=self.last_seq(events),
        ):
            await agent_server.sync_provider_history(dict(sess))
            old_cursor = json.loads(
                json.dumps(live[sess["id"]]["_history_sync_cursor"])
            )
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    provider_line(agent_server.BACKEND_CODEX, "assistant", "new")
                )
            original_parse = agent_server.parse_provider_history_delta

            def mutate_then_parse(*args, **kwargs):
                with transcript.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({"type": "ignored"}) + "\n")
                return original_parse(*args, **kwargs)

            with patch.object(
                agent_server,
                "parse_provider_history_delta",
                side_effect=mutate_then_parse,
            ), self.assertRaisesRegex(ValueError, "changed before cursor parsing"):
                await agent_server.sync_provider_history(dict(sess))

        self.assertEqual(live[sess["id"]]["_history_sync_cursor"], old_cursor)
        self.assertEqual(save.await_count, 1)

    def test_codex_duplicate_record_format_across_cursor_is_coalesced(self) -> None:
        transcript = Path(self.tempdir.name) / "cross-format.jsonl"
        transcript.write_text(
            provider_line(agent_server.BACKEND_CODEX, "user", "same message"),
            encoding="utf-8",
        )
        sess = {
            "id": "cross-format",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("cross-format"),
        }
        response_item = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "same message"}],
            },
        }
        with patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ):
            _path, first, cursor, continued = (
                agent_server.load_provider_history_with_cursor(sess, None, None)
            )
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(response_item, separators=(",", ":")) + "\n")
            _path, second, next_cursor, continued_again = (
                agent_server.load_provider_history_with_cursor(sess, None, cursor)
            )

        self.assertEqual(first, [user("same message")])
        self.assertFalse(continued)
        self.assertEqual(second, [])
        self.assertTrue(continued_again)
        self.assertEqual(next_cursor["source_offset"], transcript.stat().st_size)

    def test_claude_cursor_consumes_task_notification_without_importing_it(self) -> None:
        transcript = Path(self.tempdir.name) / "claude-task-notification.jsonl"
        transcript.write_text(
            provider_line(agent_server.BACKEND_CLAUDE, "user", "before"),
            encoding="utf-8",
        )
        sess = {
            "id": "claude-task-notification",
            "backend": agent_server.BACKEND_CLAUDE,
            "claude_session_id": "claude-task-notification-thread",
        }
        task_notification = {
            "type": "user",
            "origin": {"kind": "task-notification"},
            "promptSource": "sdk",
            "queueSkipAttachments": True,
            "message": {
                "role": "user",
                "content": (
                    "<task-notification>\n"
                    "<task-id>workflow-42</task-id>\n"
                    "<status>completed</status>\n"
                    "<summary>Internal completion.</summary>\n"
                    "</task-notification>"
                ),
            },
        }
        with patch.object(
            agent_server,
            "provider_history_path",
            return_value=transcript,
        ):
            _path, first, cursor, continued = (
                agent_server.load_provider_history_with_cursor(sess, None, None)
            )
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(task_notification, separators=(",", ":")) + "\n")
                stream.write(
                    provider_line(
                        agent_server.BACKEND_CLAUDE,
                        "assistant",
                        "visible follow-up",
                    )
                )
            _path, second, next_cursor, continued_again = (
                agent_server.load_provider_history_with_cursor(sess, None, cursor)
            )

        self.assertEqual(first, [user("before")])
        self.assertFalse(continued)
        self.assertEqual(second, [assistant("visible follow-up")])
        self.assertTrue(continued_again)
        self.assertEqual(next_cursor["source_offset"], transcript.stat().st_size)

    def test_raw_checkpoint_reader_recovers_field_hidden_from_clients(self) -> None:
        transcript = Path(self.tempdir.name) / "raw-checkpoint-provider.jsonl"
        transcript.write_text(
            provider_line(agent_server.BACKEND_CODEX, "user", "committed"),
            encoding="utf-8",
        )
        event_path = Path(self.tempdir.name) / "events.jsonl"
        sess = {
            "id": "raw-checkpoint",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("raw-checkpoint"),
        }
        with patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ):
            _path, _items, cursor, _continued = (
                agent_server.load_provider_history_with_cursor(sess, None, None)
            )
        cursor["timeline_seq"] = 0
        cursor["checkpoint_seq"] = 0
        checkpoint = agent_server.history_sync_checkpoint(
            None,
            cursor,
            caught_up=True,
        )
        raw_events = [
            {
                "seq": 1,
                "session_id": sess["id"],
                "type": "history_imported",
                "run_id": "import_raw",
                "_history_sync_checkpoint": checkpoint,
            },
            {
                "seq": 2,
                "session_id": sess["id"],
                "type": "turn_started",
                "run_id": "import_raw",
                "imported": True,
                "prompt": "committed",
            },
            {
                "seq": 3,
                "session_id": sess["id"],
                "type": "turn_finished",
                "run_id": "import_raw",
                "imported": True,
            },
        ]
        event_path.write_text(
            "".join(json.dumps(event) + "\n" for event in raw_events),
            encoding="utf-8",
        )
        self.assertNotIn(
            "_history_sync_checkpoint",
            agent_server.client_safe_event(raw_events[0]),
        )
        with patch.object(
            agent_server, "events_path", return_value=event_path
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ):
            recovered = agent_server.committed_history_sync_checkpoint(sess, None)

        self.assertIsNotNone(recovered)
        recovered_cursor, terminal_seq = recovered
        self.assertEqual(terminal_seq, 3)
        self.assertEqual(recovered_cursor["timeline_seq"], 3)
        self.assertEqual(recovered_cursor["checkpoint_seq"], 3)

    def test_no_cursor_checkpoint_search_fails_closed_when_scan_is_truncated(self) -> None:
        sess = {
            "id": "truncated-checkpoints",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("truncated-checkpoint"),
        }
        events = [
            {"seq": index, "type": "assistant_text", "text": f"old-{index}"}
            for index in range(1, 5)
        ]
        with patch.object(
            agent_server,
            "MAX_LOCAL_TRANSCRIPT_SCAN_LINES",
            3,
        ), patch.object(agent_server, "read_events", return_value=events):
            with self.assertRaisesRegex(ValueError, "checkpoint search exceeded"):
                agent_server.committed_history_sync_checkpoint(sess, None)

    def test_cursor_checkpoint_is_recovered_before_later_scan_overflow(self) -> None:
        transcript = Path(self.tempdir.name) / "late-overflow-provider.jsonl"
        transcript.write_text(
            provider_line(agent_server.BACKEND_CODEX, "user", "before"),
            encoding="utf-8",
        )
        sess = {
            "id": "late-overflow",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("late-overflow"),
        }
        with patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ):
            _path, _items, previous, _continued = (
                agent_server.load_provider_history_with_cursor(sess, None, None)
            )
            previous["timeline_seq"] = 10
            previous["checkpoint_seq"] = 10
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    provider_line(agent_server.BACKEND_CODEX, "assistant", "after")
                )
            _path, _items, cursor, _continued = (
                agent_server.load_provider_history_with_cursor(sess, None, previous)
            )
        checkpoint = agent_server.history_sync_checkpoint(
            previous,
            cursor,
            caught_up=True,
        )
        events = [
            {
                "seq": 11,
                "type": "history_imported",
                "run_id": "import_overflow",
                "_history_sync_checkpoint": checkpoint,
            },
            {
                "seq": 12,
                "type": "turn_finished",
                "run_id": "import_overflow",
                "imported": True,
            },
            *[
                {"seq": seq, "type": "assistant_text", "text": f"later-{seq}"}
                for seq in range(13, 26)
            ],
        ]
        with patch.object(
            agent_server, "HISTORY_SYNC_EVENT_SCAN_LIMIT", 2
        ), patch.object(
            agent_server, "normalized_history_import_limit", return_value=2
        ), patch.object(
            agent_server, "read_events", return_value=events
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ):
            recovered = agent_server.committed_history_sync_checkpoint(
                sess,
                previous,
            )

        self.assertIsNotNone(recovered)
        recovered_cursor, terminal_seq = recovered
        self.assertEqual(terminal_seq, 12)
        self.assertEqual(recovered_cursor["source_offset"], transcript.stat().st_size)

    async def test_cursor_save_failure_after_batch_retries_without_duplicate(self) -> None:
        transcript = Path(self.tempdir.name) / "crash.jsonl"
        transcript.write_text(
            provider_line(agent_server.BACKEND_CODEX, "user", "existing"),
            encoding="utf-8",
        )
        sess = {
            "id": "crash",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("crash"),
        }
        live = {sess["id"]: dict(sess)}
        events = [self.timeline_event(1, user("existing"))]
        batches: list[list[tuple[str, dict]]] = []
        save = AsyncMock()
        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", save
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server,
            "read_events",
            side_effect=self.fake_read_events(events),
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server,
            "last_event_seq_from_file",
            side_effect=self.last_seq(events),
        ), patch.object(
            agent_server,
            "append_durable_event_batch",
            side_effect=self.fake_append_events(events, batches),
        ):
            await agent_server.sync_provider_history(dict(sess))
            old_cursor = json.loads(
                json.dumps(live[sess["id"]]["_history_sync_cursor"])
            )
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    provider_line(agent_server.BACKEND_CODEX, "user", "outside")
                    + provider_line(
                        agent_server.BACKEND_CODEX,
                        "assistant",
                        "outside answer",
                    )
                )
            save.side_effect = OSError("registry unavailable")
            with self.assertRaises(OSError):
                await agent_server.sync_provider_history(dict(sess))
            self.assertEqual(live[sess["id"]]["_history_sync_cursor"], old_cursor)
            save.side_effect = None
            retry = await agent_server.sync_provider_history(dict(sess))
            unchanged = await agent_server.sync_provider_history(dict(sess))

        self.assertEqual(retry["imported"], 0)
        self.assertEqual(unchanged["imported"], 0)
        imported_message_batches = [
            [
                event_type
                for event_type, _payload in batch
                if event_type in {"turn_started", "assistant_text"}
            ]
            for batch in batches
        ]
        self.assertEqual(imported_message_batches, [["turn_started", "assistant_text"]])

    async def test_checkpoint_recovery_is_independent_of_timeline_content_order(self) -> None:
        transcript = Path(self.tempdir.name) / "ordered-crash.jsonl"
        event_path = Path(self.tempdir.name) / "ordered-crash-events.jsonl"
        transcript.write_text("", encoding="utf-8")
        event_path.write_text("", encoding="utf-8")
        sess = {
            "id": "ordered-crash",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("ordered-crash"),
        }
        live = {sess["id"]: dict(sess)}
        events: list[dict] = []
        batches: list[list[tuple[str, dict]]] = []
        save = AsyncMock()
        external_pair = [user("external before"), assistant("external answer")]
        local_pair = [user("local after"), assistant("local answer")]

        async def append_to_real_event_file(_session_id, event_specs):
            committed = []
            next_seq = int(events[-1]["seq"]) + 1 if events else 1
            with event_path.open("a", encoding="utf-8") as stream:
                for event_type, payload in event_specs:
                    event = {
                        "seq": next_seq,
                        "session_id": sess["id"],
                        "type": event_type,
                        **payload,
                    }
                    stream.write(json.dumps(event, separators=(",", ":")) + "\n")
                    events.append(event)
                    committed.append(event)
                    next_seq += 1
            batches.append(list(event_specs))
            return committed

        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", save
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server, "events_path", return_value=event_path
        ), patch.object(
            agent_server,
            "append_durable_event_batch",
            side_effect=append_to_real_event_file,
        ):
            await agent_server.sync_provider_history(dict(sess), limit=2)
            durable_old_session = json.loads(json.dumps(live[sess["id"]]))
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    "".join(
                        provider_line(
                            agent_server.BACKEND_CODEX,
                            item["kind"],
                            item["text"],
                        )
                        for item in external_pair + local_pair
                    )
                )
            events.extend(
                self.timeline_event(index, item)
                for index, item in enumerate(local_pair, 1)
            )
            event_path.write_text(
                "".join(json.dumps(event) + "\n" for event in events),
                encoding="utf-8",
            )
            save.side_effect = OSError("registry unavailable")
            with self.assertRaises(OSError):
                await agent_server.sync_provider_history(dict(sess), limit=2)
            # Simulate restart from the old sessions.json snapshot. The event
            # batch, including its checkpoint, is already authoritative.
            live[sess["id"]] = json.loads(json.dumps(durable_old_session))
            save.side_effect = None
            recovered = await agent_server.sync_provider_history(dict(sess), limit=2)
            drained = await agent_server.sync_provider_history(dict(sess), limit=2)
            unchanged = await agent_server.sync_provider_history(dict(sess), limit=2)

        self.assertEqual(recovered["imported"], 0)
        self.assertIn("Recovered", recovered["message"])
        self.assertEqual(drained["imported"], 0)
        self.assertEqual(unchanged["imported"], 0)
        imported_messages = [
            (
                user(payload["prompt"])
                if event_type == "turn_started"
                else assistant(payload["text"])
            )
            for batch in batches
            for event_type, payload in batch
            if event_type in {"turn_started", "assistant_text"}
        ]
        self.assertEqual(imported_messages, external_pair)
        self.assertEqual(
            live[sess["id"]]["_history_sync_cursor"]["source_offset"],
            transcript.stat().st_size,
        )

    async def test_cancelled_cursor_save_retains_committed_memory_and_retries_cleanly(self) -> None:
        transcript = Path(self.tempdir.name) / "cancel-save.jsonl"
        transcript.write_text(
            provider_line(agent_server.BACKEND_CODEX, "user", "existing"),
            encoding="utf-8",
        )
        sess = {
            "id": "cancel-save",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": self.codex_provider_id("cancel-save"),
        }
        live = {sess["id"]: dict(sess)}
        events = [self.timeline_event(1, user("existing"))]
        batches: list[list[tuple[str, dict]]] = []
        save = AsyncMock()
        disk: dict = {}
        with patch.object(agent_server.STORE, "sessions", live), patch.object(
            agent_server.STORE, "save", save
        ), patch.object(
            agent_server, "provider_history_path", return_value=transcript
        ), patch.object(
            agent_server,
            "read_events",
            side_effect=self.fake_read_events(events),
        ), patch.object(
            agent_server,
            "history_timeline_message_keys",
            side_effect=fake_history_timeline_scan(events),
        ), patch.object(
            agent_server,
            "last_event_seq_from_file",
            side_effect=self.last_seq(events),
        ), patch.object(
            agent_server,
            "append_durable_event_batch",
            side_effect=self.fake_append_events(events, batches),
        ):
            await agent_server.sync_provider_history(dict(sess))
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    provider_line(agent_server.BACKEND_CODEX, "assistant", "outside")
                )

            async def commit_then_cancel(*_args, **_kwargs):
                disk.clear()
                disk.update(json.loads(json.dumps(live)))
                raise asyncio.CancelledError

            save.side_effect = commit_then_cancel
            with self.assertRaises(asyncio.CancelledError):
                await agent_server.sync_provider_history(dict(sess))
            committed_cursor = json.loads(
                json.dumps(live[sess["id"]]["_history_sync_cursor"])
            )
            self.assertEqual(
                disk[sess["id"]]["_history_sync_cursor"],
                committed_cursor,
            )
            save.side_effect = None
            retry = await agent_server.sync_provider_history(dict(sess))

        self.assertEqual(retry["imported"], 0)
        self.assertEqual(len(batches), 1)


class ScheduleProviderHistorySyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(patch.object(agent_server, "HISTORY_MAINTENANCE_STATE", {}))
        self.enterContext(patch.object(agent_server, "HISTORY_MAINTENANCE_TASKS", {}))
        self.previous_scheduled = set(agent_server.HISTORY_SYNC_SCHEDULED)
        self.previous_busy = agent_server.BUSY_SESSIONS
        self.previous_active = agent_server.ACTIVE
        agent_server.HISTORY_SYNC_SCHEDULED.clear()
        agent_server.BUSY_SESSIONS = set()
        agent_server.ACTIVE = {}

    async def asyncTearDown(self) -> None:
        agent_server.HISTORY_SYNC_SCHEDULED.clear()
        agent_server.HISTORY_SYNC_SCHEDULED.update(self.previous_scheduled)
        agent_server.BUSY_SESSIONS = self.previous_busy
        agent_server.ACTIVE = self.previous_active

    def sess(self) -> dict:
        return {
            "id": "chat-open",
            "backend": agent_server.BACKEND_CODEX,
            "codex_thread_id": "thread-1",
        }

    async def test_repeated_opens_do_not_start_overlapping_syncs(self) -> None:
        started = 0

        async def fake_run(session_id):
            nonlocal started
            started += 1
            await asyncio.sleep(0)

        with patch.object(agent_server, "run_provider_history_sync", fake_run):
            for _ in range(5):
                agent_server.schedule_provider_history_sync(self.sess())
            await asyncio.sleep(0)

        self.assertEqual(started, 1)

    async def test_busy_session_is_left_alone(self) -> None:
        # A live turn is already streaming provider output and still writing
        # its transcript.
        agent_server.BUSY_SESSIONS = {"chat-open"}
        started = False

        async def fake_run(session_id):
            nonlocal started
            started = True

        with patch.object(agent_server, "run_provider_history_sync", fake_run):
            agent_server.schedule_provider_history_sync(self.sess())
            await asyncio.sleep(0)

        self.assertFalse(started)

    async def test_session_without_provider_id_is_not_scheduled(self) -> None:
        started = False

        async def fake_run(session_id):
            nonlocal started
            started = True

        with patch.object(agent_server, "run_provider_history_sync", fake_run):
            agent_server.schedule_provider_history_sync(
                {"id": "chat-open", "backend": agent_server.BACKEND_CODEX}
            )
            await asyncio.sleep(0)

        self.assertFalse(started)

    async def test_a_failing_sync_clears_its_slot_so_a_later_open_retries(
        self,
    ) -> None:
        async def boom(sess, **kwargs):
            raise RuntimeError("transcript unreadable")

        with patch.object(agent_server.STORE, "sessions", {"chat-open": self.sess()}), \
                patch.object(agent_server, "sync_provider_history", boom):
            agent_server.HISTORY_SYNC_SCHEDULED.add("chat-open")
            await agent_server.run_provider_history_sync("chat-open")

        self.assertNotIn("chat-open", agent_server.HISTORY_SYNC_SCHEDULED)


if __name__ == "__main__":
    unittest.main()
