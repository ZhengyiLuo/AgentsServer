"""Checkpoint/native ownership proof using temporary files and AST public parsers only."""
import ast
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import codex_history_repair as repair

from codex_history_repair import (
    CodexNativeHistoryRepairCache, CodexNativeHistoryProofUnavailable,
    filter_native_codex_history_items, _native_assistant_text,
)
from tests.test_codex_goal_history_isolated import load_projection

PROVIDER = "11111111-2222-3333-4444-555555555555"


class CodexNativeHistoryRepairTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.events = self.root / "events.jsonl"
        self.source = self.root / f"rollout-{PROVIDER}.jsonl"
        self.cache = CodexNativeHistoryRepairCache()
        self.parse = load_projection()["codex_history_event_item"]
        self.raw, self.native = [], []
        for number, (prompt, answer) in enumerate((("Genuine human request", "Original answer"), ("Scheduled input", "Scheduled report")), 1):
            turn, run = f"turn-{number}", f"native-{number}"
            for role, text in (("user", prompt), ("assistant", answer)):
                self.raw.append({"type": "response_item", "timestamp": f"2026-09-11T12:0{number}:0{role == 'assistant' and 1 or 0}.123Z",
                    "payload": {"type": "message", "role": role, "id": f"item-{number}-{role}",
                        "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
                        "internal_chat_message_metadata_passthrough": {"turn_id": turn, "content_item_kinds": ["user.text"] if role == "user" else []}}})
            fields = {"job_id": "schedule", "purpose": "scheduled_job"} if number == 2 else {}
            self.native.extend([
                {"seq": number * 3 - 2, "id": f"native-input-{number}", "run_id": run, "type": "turn_started", "prompt": prompt, **fields},
                {"seq": number * 3 - 1, "id": f"native-answer-{number}", "run_id": run, "type": "assistant_text", "text": answer, **fields},
                {"seq": number * 3, "id": f"native-end-{number}", "run_id": run, "type": "turn_finished", "backend": "codex",
                    "transport": "app-server", "provider_thread_id": PROVIDER, "provider_turn_id": turn, "result_text": answer, **fields}])
        self.fixture()

    def fixture(self, mutate_checkpoint=None, *, source_headers=None):
        source = [*(source_headers or [{"type": "session_meta", "payload": {"id": PROVIDER}}]), *self.raw]
        raw = b"".join((json.dumps(row) + "\n").encode() for row in source)
        self.source.write_bytes(raw)
        stat = self.source.stat()
        checkpoint = {"version": 1, "previous_present": False, "previous_source_offset": 0, "previous_source_digest": "", "cursor": {
            "version": 1, "backend": "codex", "provider_session_id": PROVIDER, "source_path": str(self.source),
            "source_dev": stat.st_dev, "source_ino": stat.st_ino, "source_offset": len(raw), "source_digest": hashlib.sha256(raw).hexdigest()}}
        if mutate_checkpoint:
            mutate_checkpoint(checkpoint)
        self.imports = [{"seq": index + 101, "id": f"import-{index}", "run_id": "import_fixture", "backend": "codex", "imported": True,
            "type": "turn_started" if row["payload"]["role"] == "user" else "assistant_text", "ts": row["timestamp"],
            "provider_user_authored": row["payload"]["role"] == "user", "provider_history_sanitized": True,
            "prompt" if row["payload"]["role"] == "user" else "text": row["payload"]["content"][0]["text"]} for index, row in enumerate(self.raw)]
        rows = [*self.native, {"seq": 100, "type": "history_imported", "run_id": "import_fixture", "backend": "codex",
            "provider_session_id": PROVIDER, "source_path": str(self.source), "_history_sync_checkpoint": checkpoint}, *self.imports,
            {"seq": 200, "type": "turn_finished", "run_id": "import_fixture", "backend": "codex", "imported": True}]
        self.events.write_text("".join(json.dumps({"session_id": "chat", **row}) + "\n" for row in rows))

    def prepare(self):
        self.cache.prepare("chat", PROVIDER, self.events, self.source, self.root, self.parse)

    def goal_steer_fixture(self):
        self.native[0].update(type="turn_steered", backend="codex",
            purpose="codex_goal_resume", native_goal_steer=True, native_steer=True,
            provider_user_authored=True, provider_turn_id="turn-1")
        self.fixture()

    def filter_with_source(self, items, checkpoint=None):
        if checkpoint is None:
            checkpoint = next(json.loads(line)["_history_sync_checkpoint"]
                for line in self.events.read_text().splitlines() if json.loads(line).get("type") == "history_imported")
        return filter_native_codex_history_items("chat", PROVIDER, self.events, items,
            source_path=self.source, root=self.root, sync_checkpoint=checkpoint, parse_item=self.parse)

    def compacted_user_fixture(self, source_prompt, native_prompt=None):
        self.raw[0]["payload"]["content"][0]["text"] = source_prompt
        self.native[0]["prompt"] = source_prompt if native_prompt is None else native_prompt
        self.fixture()
        # Actual imports retain the parsed display text, not the provider's raw
        # blank lines. Keep the checkpoint tied to the unchanged raw source.
        for imported, source in zip(self.imports, self.raw):
            if imported["type"] == "turn_started":
                imported["prompt"] = self.parse(source)["text"]
        imports = {row["id"]: row for row in self.imports}
        rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        for row in rows:
            if row.get("id") in imports:
                row.update(imports[row["id"]])
        self.events.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_owned_user_blank_line_compaction_is_hidden_before_import_and_on_read(self):
        self.compacted_user_fixture("First paragraph.\n\n\nSecond paragraph.")
        before = self.events.read_bytes(), self.source.read_bytes()
        items = [self.parse(row) for row in self.raw]
        self.assertNotEqual(items[0]["text"], self.native[0]["prompt"])
        self.assertNotIn("source_text_sha256", items[0])
        filtered = self.filter_with_source(items)
        self.assertEqual(filtered[0]["text"], "")
        self.assertEqual(filtered[0]["provider_origin"]["native_event_id"], "native-input-1")
        self.prepare()
        projected = self.cache.project_event("chat", self.imports[0])
        self.assertEqual(projected["prompt"], "")
        self.assertEqual(projected["provider_origin"]["native_event_id"], "native-input-1")
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_user_replay_does_not_collapse_other_whitespace(self):
        self.compacted_user_fixture("Example:\n    indented\n\n\nEnd.",
                                    "Example:\n  indented\n\n\nEnd.")
        item = self.parse(self.raw[0])
        self.assertEqual(" ".join(item["text"].split()), " ".join(self.native[0]["prompt"].split()))
        self.assertEqual(self.filter_with_source([item]), [item])
        self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))

    def test_blank_line_compaction_requires_exact_native_turn_owner(self):
        original_native = self.native
        for change in ("other-turn", "ambiguous-owner"):
            with self.subTest(change=change):
                self.native = [dict(row) for row in original_native]
                self.cache.forget("chat")
                if change == "other-turn":
                    self.native[2]["provider_turn_id"] = "unrelated-turn"
                else:
                    self.native.append({**self.native[2], "seq": 7, "id": "other-end", "run_id": "other-run"})
                self.compacted_user_fixture("First paragraph.\n\n\nSecond paragraph.")
                item = self.parse(self.raw[0])
                self.assertEqual(self.filter_with_source([item]), [item])
                self.prepare()
                self.assertIsNone(self.cache.project_event("chat", self.imports[0]))

    def test_compacted_display_equality_does_not_replace_exact_source_bytes(self):
        self.compacted_user_fixture("First paragraph.\n\nSecond paragraph.",
                                    "First paragraph.\n\n\nSecond paragraph.")
        item = self.parse(self.raw[0])
        self.assertEqual(repair._native_user_import_text(self.native[0]["prompt"]), item["text"])
        self.assertEqual(self.filter_with_source([item]), [item])
        self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))

    def test_compacted_user_replay_requires_one_source_item_across_checkpoints(self):
        prompt = "First paragraph.\n\n\nSecond paragraph."
        self.compacted_user_fixture(prompt)
        previous = self.source.read_bytes()
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:01:30.000Z",
            "payload": {**self.raw[0]["payload"], "id": "later-identical-user-item"}})
        self.compacted_user_fixture(prompt)
        rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        checkpoint = next(row["_history_sync_checkpoint"] for row in rows if row.get("type") == "history_imported")
        checkpoint.update(previous_present=True, previous_source_offset=len(previous),
            previous_source_digest=hashlib.sha256(previous).hexdigest())
        self.assertEqual(self.source.read_bytes()[:len(previous)], previous)
        item = self.parse(self.raw[-1])
        self.assertEqual(self.filter_with_source([item], checkpoint), [item])
        self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))

    def compacted_continuation_fixture(self, *, initial_turn=True):
        prompt = "First paragraph.\n\n\nSecond paragraph."
        self.native[2]["provider_turn_id"] = "continuation-turn"
        if initial_turn:
            self.native[2]["provider_initial_turn_id"] = "turn-1"
        self.compacted_user_fixture(prompt)
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:01:30.000Z",
            "payload": {**self.raw[0]["payload"], "id": "later-identical-user-item",
                "internal_chat_message_metadata_passthrough": {"turn_id": "continuation-turn", "content_item_kinds": ["user.text"]}}})
        self.compacted_user_fixture(prompt)

    def test_compacted_user_repeat_in_same_run_continuation_stays_visible(self):
        self.compacted_continuation_fixture()
        item = self.parse(self.raw[-1])
        self.assertEqual(self.filter_with_source([item]), [item])
        self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))

    def test_compacted_user_repeat_without_initial_turn_metadata_stays_visible(self):
        self.compacted_continuation_fixture(initial_turn=False)
        item = self.parse(self.raw[-1])
        self.assertEqual(self.filter_with_source([item]), [item])
        self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))

    def test_identical_compacted_inputs_in_distinct_native_runs_are_reconciled(self):
        prompt = "First paragraph.\n\n\nSecond paragraph."
        self.raw[2]["payload"]["content"][0]["text"] = prompt
        self.native[3]["prompt"] = prompt
        self.compacted_user_fixture(prompt)
        items = [self.parse(row) for row in self.raw]
        filtered = self.filter_with_source(items)
        self.assertEqual([item["text"] for item in filtered], ["", ""])
        self.assertEqual([item["provider_origin"]["native_event_id"] for item in filtered],
                         ["native-input-1", "native-input-2"])
        self.prepare()
        for imported, native_id in ((self.imports[0], "native-input-1"), (self.imports[2], "native-input-2")):
            projected = self.cache.project_event("chat", imported)
            self.assertEqual(projected["prompt"], "")
            self.assertEqual(projected["provider_origin"]["native_event_id"], native_id)

    def test_repeated_goal_followup_across_checkpoints_stays_visible(self):
        self.goal_steer_fixture()
        previous = self.source.read_bytes()
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:01:30.000Z",
            "payload": {**self.raw[0]["payload"], "id": "later-identical-user-item"}})
        self.fixture()
        checkpoint = next(json.loads(line)["_history_sync_checkpoint"]
            for line in self.events.read_text().splitlines() if json.loads(line).get("type") == "history_imported")
        checkpoint.update(previous_present=True, previous_source_offset=len(previous),
            previous_source_digest=hashlib.sha256(previous).hexdigest())
        self.assertEqual(self.source.read_bytes()[:len(previous)], previous)
        # Only the new occurrence reaches this delta; the first equal input
        # is before the committed checkpoint, in the same native turn.
        item = self.parse(self.raw[-1])
        self.assertEqual(self.filter_with_source([item], checkpoint), [item])

    def test_goal_followup_without_source_occurrence_proof_stays_visible(self):
        self.goal_steer_fixture()
        item = self.parse(self.raw[0])
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])

    def test_goal_followup_replay_is_hidden_before_import_and_on_history_read(self):
        self.goal_steer_fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        items = [self.parse(row) for row in self.raw]
        filtered = self.filter_with_source(items)
        self.assertEqual(filtered[0]["text"], "")
        self.assertEqual(filtered[0]["provider_origin"]["native_event_id"], "native-input-1")
        self.prepare()
        self.assertEqual(self.cache.project_event("chat", self.imports[0])["prompt"], "")
        self.assertIsNone(self.cache.project_event("chat", self.native[0]))
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_ordinary_followup_replay_requires_the_accepted_native_turn_and_message_receipt(self):
        self.native[0].update(type="turn_steered", backend="codex", native_followup=True,
            native_steer=True, provider_user_authored=True, provider_turn_id="turn-1",
            queued_id="queued-1", provider_message_id="queued-1")
        for changes, matched in (({}, True), ({"provider_turn_id": "some-other-turn"}, False),
                                 ({"provider_message_id": "queued-2"}, False)):
            with self.subTest(changes=changes):
                self.native[0].update(provider_turn_id="turn-1", provider_message_id="queued-1")
                self.native[0].update(changes)
                self.fixture()
                self.cache = CodexNativeHistoryRepairCache()
                self.prepare()
                source_item = self.parse(self.raw[0])
                projected = self.cache.project_event("chat", self.imports[0])
                filtered = self.filter_with_source([source_item])
                if matched:
                    self.assertEqual(projected["prompt"], "")
                    self.assertEqual(filtered[0]["provider_origin"]["native_event_id"], "native-input-1")
                else:
                    self.assertIsNone(projected)
                    self.assertEqual(filtered, [source_item])

    def test_goal_owned_followup_keeps_source_proof_without_run_wide_reply_credit(self):
        self.goal_steer_fixture()
        for event in self.native[:3]:
            event.update(purpose="codex_goal_resume", backend="codex")
        self.native[1].update(item_id="item-1-assistant", provider_thread_id=PROVIDER,
                              provider_turn_id="turn-1")
        self.fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        filtered = self.filter_with_source([self.parse(row) for row in self.raw])
        self.assertEqual(filtered[0]["text"], "")
        self.assertEqual(filtered[0]["provider_origin"]["native_event_id"], "native-input-1")
        self.prepare()
        self.assertEqual(self.cache.project_event("chat", self.imports[0])["prompt"], "")
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_goal_followup_requires_accepted_steer_and_exact_native_turn(self):
        for changes in ({"native_goal_steer": False}, {"native_steer": False},
                        {"provider_user_authored": False}, {"provider_turn_id": "other-turn"},
                        {"purpose": "scheduled_job"}):
            with self.subTest(changes=changes):
                self.goal_steer_fixture()
                self.native[0].update(changes)
                self.fixture()
                self.cache = CodexNativeHistoryRepairCache()
                self.prepare()
                self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
                result = self.filter_with_source([self.parse(row) for row in self.raw])
                self.assertEqual(result[0]["text"], "Genuine human request")

    def test_same_goal_followup_text_in_another_turn_stays_visible(self):
        self.goal_steer_fixture()
        self.raw[2]["payload"]["content"][0]["text"] = "Genuine human request"
        # Both native turns belong to one logical goal run. A turn-1 steer
        # must not suppress a later genuine input in turn-2 of that same run.
        for event in self.native[3:]:
            event["run_id"] = "native-1"
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[2]))
        result = self.filter_with_source([self.parse(row) for row in self.raw])
        self.assertEqual(result[0]["text"], "")
        self.assertEqual(result[1]["text"], "Genuine human request")

    def test_ambiguous_repeated_followup_in_same_turn_is_retained(self):
        self.goal_steer_fixture()
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:01:30.000Z",
            "payload": {**self.raw[0]["payload"], "id": "another-user-item"}})
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        result = self.filter_with_source([self.parse(row) for row in self.raw])
        self.assertEqual([item["text"] for item in result].count("Genuine human request"), 2)

    def test_goal_followup_only_import_recovers_earlier_turn_from_public_item(self):
        self.goal_steer_fixture()
        self.native[1].update(item_id="item-1-assistant", provider_thread_id=PROVIDER)
        self.native[2]["provider_turn_id"] = "later-goal-turn"
        self.fixture()
        checkpoint = next(json.loads(line)["_history_sync_checkpoint"]
            for line in self.events.read_text().splitlines() if json.loads(line).get("type") == "history_imported")
        item = self.parse(self.raw[0])
        result = filter_native_codex_history_items("chat", PROVIDER, self.events, [item],
            source_path=self.source, root=self.root, sync_checkpoint=checkpoint, parse_item=self.parse)
        self.assertEqual(result[0]["text"], "")
        self.assertEqual(result[0]["provider_origin"]["native_event_id"], "native-input-1")

    def test_exact_human_and_scheduled_copies_are_hidden_originals_unchanged(self):
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        projected = [self.cache.project_event("chat", row) for row in self.imports]
        self.assertTrue(all(projected))
        self.assertTrue(projected[0]["provider_user_authored"])
        self.assertEqual(projected[0]["prompt"], "")
        self.assertEqual(projected[2]["provider_origin"]["turn_id"], "turn-2")
        self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def goal_fixture(self, *, stamped=False):
        self.raw = [{"type": "response_item", "timestamp": f"2026-09-11T12:0{number}:01.123Z",
            "payload": {"type": "message", "role": "assistant", "id": f"goal-item-{number}",
                "phase": "final_answer", "content": [{"type": "output_text", "text": text}],
                "internal_chat_message_metadata_passthrough": {
                    "turn_id": f"goal-turn-{number}", "content_item_kinds": []}}}
            for number, text in enumerate(("First goal answer.", "Second goal answer."), 1)]
        owner = {"run_id": "goal-run", "purpose": "codex_goal_resume"}
        self.native = [
            {"seq": 1, "id": "goal-start", "type": "turn_started", "backend": "codex",
             "thread_id": PROVIDER, **owner},
            *[{"seq": number + 1, "id": f"goal-answer-{number}", "type": "assistant_text",
               "provider_turn_id": f"goal-turn-{number}", "item_id": f"goal-item-{number}",
               "phase": "final_answer", "text": source["payload"]["content"][0]["text"], **owner,
               **({"backend": "codex", "provider_thread_id": PROVIDER} if stamped else {})}
              for number, source in enumerate(self.raw, 1)],
            {"seq": 4, "id": "goal-end", "type": "turn_finished", "backend": "codex",
             "turn_id": "goal-turn-2", "status": "interrupted", **owner},
        ]
        self.fixture()

    def test_interrupted_goal_multiple_finals_repair_and_forward_import_are_idempotent(self):
        for stamped in (False, True):
            with self.subTest(stamped=stamped):
                self.goal_fixture(stamped=stamped)
                before = self.events.read_bytes(), self.source.read_bytes()
                self.cache.forget("chat")
                self.prepare()
                projected = [self.cache.project_event("chat", row) for row in self.imports]
                self.assertTrue(all(row is not None for row in projected), "Exact native goal replies must be recognized")
                self.assertEqual([row["text"] for row in projected], ["", ""])
                self.assertEqual([row["provider_origin"]["native_event_id"] for row in projected],
                                 ["goal-answer-1", "goal-answer-2"])
                self.prepare()
                self.assertEqual(projected, [self.cache.project_event("chat", row) for row in self.imports])
                self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))
                items = [self.parse(row) for row in self.raw]
                self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items), [])
                self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_goal_replay_keeps_distinct_same_text_item_and_turn(self):
        for stamped in (False, True):
            for change in ({"id": "another-item"}, {"turn_id": "another-turn"}):
                with self.subTest(stamped=stamped, change=change):
                    self.goal_fixture(stamped=stamped)
                    extra = json.loads(json.dumps(self.raw[0]))
                    extra["timestamp"] = "2026-09-11T12:09:00Z"
                    if "id" in change:
                        extra["payload"].update(change)
                    else:
                        extra["payload"]["internal_chat_message_metadata_passthrough"].update(change)
                    self.raw.append(extra)
                    self.fixture(); self.cache.forget("chat"); self.prepare()
                    self.assertTrue(all(self.cache.project_event("chat", row) is not None for row in self.imports[:2]))
                    self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
                    items = [self.parse(row) for row in self.raw]
                    self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items), [items[-1]])

    def test_legacy_goal_requires_one_exact_native_start_before_output(self):
        for change in (
            {"thread_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
            {"provider_thread_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
            {"session_id": "another-chat"}, {"imported": True}, {"forked": True},
            {"backend": "claude"}, {"purpose": "scheduled_job"}, {"prompt": "A real user prompt"},
            {"provider_user_authored": True}, {"id": None},
        ):
            with self.subTest(change=change):
                self.goal_fixture()
                self.native[0].update(change)
                self.fixture(); self.cache.forget("chat"); self.prepare()
                self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.imports))
                items = [self.parse(row) for row in self.raw]
                self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items), items)
        for scenario in ("missing", "duplicate", "late"):
            with self.subTest(scenario=scenario):
                self.goal_fixture()
                start = self.native.pop(0)
                if scenario == "duplicate":
                    self.native = [start, {**start, "id": "second-start"}, *self.native]
                elif scenario == "late":
                    self.native.append(start)
                for seq, row in enumerate(self.native, 1):
                    row["seq"] = seq
                self.fixture(); self.cache.forget("chat"); self.prepare()
                self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.imports))
                items = [self.parse(row) for row in self.raw]
                self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items), items)

    def test_goal_replay_rejects_conflicting_native_item_provenance(self):
        for change in (
            {"provider_thread_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
            {"provider_turn_id": "another-turn"}, {"item_id": "another-item"},
            {"session_id": "another-chat"}, {"imported": True}, {"backend": "claude"},
            {"phase": "summary", "type": "reasoning_summary"},
        ):
            with self.subTest(change=change):
                self.goal_fixture()
                self.native[1].update(change)
                self.fixture(); self.cache.forget("chat"); self.prepare()
                self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
                items = [self.parse(row) for row in self.raw]
                self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items), [items[0]])

    def test_goal_replay_rejects_ambiguous_item_ownership(self):
        self.goal_fixture()
        self.native.extend([
            {**self.native[0], "seq": 5, "id": "other-start", "run_id": "another-goal"},
            {**self.native[1], "seq": 6, "id": "other-answer", "run_id": "another-goal"},
        ])
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        items = [self.parse(row) for row in self.raw]
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items), [items[0]])

    def test_large_tool_record_keeps_native_replay_proof_and_genuine_user(self):
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:09:00Z", "payload": {
            **self.raw[0]["payload"], "id": "genuine-user-item",
            "internal_chat_message_metadata_passthrough": {"turn_id": "new-human-turn", "content_item_kinds": ["user.text"]}}})
        self.fixture(source_headers=[
            {"type": "session_meta", "payload": {"id": PROVIDER}},
            {"type": "response_item", "payload": {"type": "function_call_output", "output": "x" * (40 * 1024 * 1024)}},
        ])
        before = self.source.read_bytes(), self.events.read_bytes()
        self.prepare()
        self.assertIsNotNone(self.cache.project_event("chat", self.imports[0]))
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        filtered = filter_native_codex_history_items("chat", PROVIDER, self.events, [self.parse(row) for row in self.raw])
        # Proven assistant replays are omitted; user inputs retain silent boundaries.
        self.assertEqual([(item["kind"], item["text"]) for item in filtered[:-1]], [("user", ""), ("user", "")])
        self.assertEqual(filtered[-1]["text"], "Genuine human request")
        self.assertEqual(before, (self.source.read_bytes(), self.events.read_bytes()))

    def recovered_stop_fixture(self):
        # Restart recovery has no native completion/turn-ID receipt. The public
        # commentary already delivered by this run still has its exact item ID.
        self.native[1].update(type="reasoning_summary", phase="commentary",
            item_id=self.raw[1]["payload"]["id"], provider_thread_id=PROVIDER)
        self.native[2] = {"seq": 3, "id": "recovered-stop", "run_id": "native-1",
            "type": "turn_stopped", "backend": "codex", "stopped": True,
            "recovered_after_restart": True, "forced_restart": True}
        self.fixture()

    def test_recovered_stop_reconciles_original_input_and_public_commentary(self):
        self.recovered_stop_fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        replay = self.cache.project_event("chat", self.imports[0])
        self.assertIsNotNone(replay)
        self.assertEqual(replay["prompt"], "")
        self.assertEqual(replay["provider_origin"]["native_event_id"], "native-input-1")
        self.assertEqual(self.cache.project_event("chat", self.imports[1])["text"], "")
        items = [self.parse(row) for row in self.raw]
        filtered = filter_native_codex_history_items("chat", PROVIDER, self.events, items)
        self.assertEqual([item["text"] for item in filtered], ["", ""])
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))
        self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))

    def test_recovered_stop_keeps_a_genuine_repeat_in_another_turn(self):
        self.recovered_stop_fixture()
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:09:00Z",
            "payload": {**self.raw[0]["payload"], "id": "genuine-repeat",
                "internal_chat_message_metadata_passthrough": {
                    "turn_id": "new-human-turn", "content_item_kinds": ["user.text"]}}})
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        items = [self.parse(row) for row in self.raw]
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items)[-1], items[-1])

    def test_recovered_stop_does_not_match_text_without_exact_provider_item(self):
        for change in ({"item_id": "another-item"}, {"item_id": None},
                       {"provider_thread_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
                       {"type": "reasoning_summary", "phase": "summary"}):
            with self.subTest(change=change):
                self.recovered_stop_fixture()
                self.native[1].update(change)
                self.fixture(); self.cache.forget("chat"); self.prepare()
                self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
                items = [self.parse(row) for row in self.raw]
                self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items)[0], items[0])

    def test_large_compaction_source_record_retains_native_ownership_proof(self):
        self.fixture(source_headers=[{"type": "session_meta", "payload": {"id": PROVIDER}},
            {"type": "compacted", "payload": {"replacement_history": [
                {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "x" * (5 * 1024 * 1024)}]}]}}])
        self.prepare()
        self.assertEqual(self.cache.project_event("chat", self.imports[0])["prompt"], "")
        self.assertIsNone(self.cache.project_event("chat", self.native[0]))

    def test_source_record_budget_still_fails_closed(self):
        with mock.patch.object(repair, "NATIVE_PROOF_LINE_BYTES", 100):
            with self.assertRaises(CodexNativeHistoryProofUnavailable):
                self.prepare()
        self.assertFalse(self.cache.is_prepared("chat", PROVIDER))

    def test_unowned_same_text_different_turn_and_changed_import_stay_visible(self):
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:09:00Z", "payload": {**self.raw[0]["payload"],
            "id": "other-source-item", "internal_chat_message_metadata_passthrough": {"turn_id": "unowned-turn", "content_item_kinds": ["user.text"]}}})
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        self.assertIsNone(self.cache.project_event("chat", {**self.imports[0], "prompt": "Changed genuine text"}))
        self.assertIsNone(self.cache.project_event("different-chat", self.imports[0]))

    def test_tampered_checkpoint_and_wrong_terminal_thread_fail_visible(self):
        self.fixture(lambda value: value["cursor"].update(source_digest="0" * 64)); self.prepare()
        self.assertFalse(self.cache.signature("chat"))
        self.cache.forget("chat")
        for event in self.native:
            if event["type"] == "turn_finished":
                event["provider_thread_id"] = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.fixture(); self.prepare()
        self.assertFalse(self.cache.signature("chat"))

    def test_forward_verified_items_keep_unowned_message_and_no_source_rescan(self):
        items = [self.parse(row) for row in self.raw]
        extra = {**items[0], "provider_origin": {**items[0]["provider_origin"], "turn_id": "other-turn"}}
        result = filter_native_codex_history_items("chat", PROVIDER, self.events, [*items, extra])
        self.assertEqual(result[-1], extra)
        self.assertEqual([item["text"] for item in result[:-1]], ["", ""])
        self.assertTrue(all(item["provider_history_repair"] == "source_proven_native_replay" for item in result[:-1]))
        self.cache.prepare("chat", PROVIDER, self.events, None, self.root, self.parse)
        self.cache.forget("chat")
        self.prepare()
        self.assertEqual(len(self.cache.signature("chat")), 4)

    def trimmed_scheduled_fixture(self):
        namespace = load_projection()
        namespace["MAX_IMPORTED_TEXT_CHARS"] = 12000
        self.parse = namespace["codex_history_event_item"]
        prompt = "Scheduled monitoring request.\n\n" + "Long task detail. " * 750 + "Complete tail A."
        self.raw[2]["payload"]["content"][0]["text"] = prompt
        self.native[3]["prompt"] = prompt
        self.fixture()
        item = self.parse(self.raw[2])
        self.assertIn("[import trimmed]", item["text"])
        self.imports[2].update(prompt=item["text"], source_text_sha256=item["source_text_sha256"])
        rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        for index, row in enumerate(rows):
            if row.get("id") == self.imports[2]["id"]:
                rows[index] = {"session_id": "chat", **self.imports[2]}
        self.events.write_text("".join(json.dumps(row) + "\n" for row in rows))
        checkpoint = next(row["_history_sync_checkpoint"] for row in rows if row["type"] == "history_imported")
        return item, checkpoint

    def test_trimmed_cron_input_uses_full_source_for_replay_and_old_projection(self):
        item, checkpoint = self.trimmed_scheduled_fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        projected = self.cache.project_event("chat", self.imports[2])
        self.assertIsNotNone(projected)
        self.assertEqual(projected["prompt"], "")
        self.assertEqual(projected["provider_origin"]["native_event_id"], self.native[3]["id"])
        result = filter_native_codex_history_items("chat", PROVIDER, self.events, [item],
            source_path=self.source, root=self.root, sync_checkpoint=checkpoint, parse_item=self.parse)
        self.assertEqual(result[0]["text"], "")
        self.assertTrue(result[0]["metadata_only"])
        self.assertEqual(result[0]["provider_origin"]["source_text_sha256"],
                         hashlib.sha256(self.native[3]["prompt"].encode()).hexdigest())
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_trimmed_input_never_matches_preview_alone_or_unowned_turn(self):
        item, checkpoint = self.trimmed_scheduled_fixture()
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])
        for alteration in ("different-tail", "different-turn", "forged-hash"):
            with self.subTest(alteration=alteration):
                item, checkpoint = self.trimmed_scheduled_fixture()
                if alteration == "different-tail":
                    rows = [json.loads(line) for line in self.events.read_text().splitlines()]
                    rows[3]["prompt"] = rows[3]["prompt"].replace("tail A.", "tail B.")
                    self.events.write_text("".join(json.dumps(row) + "\n" for row in rows))
                elif alteration == "different-turn":
                    item = {**item, "provider_origin": {**item["provider_origin"], "turn_id": "unowned"}}
                else:
                    item = {**item, "source_text_sha256": "f" * 64}
                result = filter_native_codex_history_items("chat", PROVIDER, self.events, [item],
                    source_path=self.source, root=self.root, sync_checkpoint=checkpoint, parse_item=self.parse)
                self.assertEqual(result, [item])
                if alteration == "different-tail":
                    self.prepare()
                    self.assertIsNone(self.cache.project_event("chat", self.imports[2]))
    def test_import_proof_does_not_retain_unrelated_native_text_keys(self):
        # A large chat can have more text keys than the proof's memory budget;
        # only exact candidate bodies need retention, while sequence validation
        # and all native ownership/ambiguity checks still cover the full ledger.
        rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        for index in range(40):
            rows.append({"seq": 201 + index, "id": f"unrelated-{index}", "session_id": "chat",
                         "run_id": "native-1", "type": "assistant_text", "text": f"unrelated body {index}"})
        self.events.write_text("".join(json.dumps(row) + "\n" for row in rows))
        items = [self.parse(row) for row in self.raw]
        with mock.patch("codex_history_repair.MAX_KEYS", 12):
            result = filter_native_codex_history_items("chat", PROVIDER, self.events, items)
        self.assertEqual([item["text"] for item in result], ["", ""])

    def test_legacy_repair_capacity_failure_is_not_retried_on_unchanged_input(self):
        with mock.patch("codex_history_repair.MAX_KEYS", 1), self.assertRaises(CodexNativeHistoryProofUnavailable) as error:
            self.prepare()
        self.assertTrue(getattr(error.exception, "deterministic", False))

    def test_assistant_normalization_matches_actual_native_cleaner(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "agent_server.py").read_text())
        selected = [node for node in tree.body if (
            isinstance(node, ast.FunctionDef) and node.name == "clean_assistant_text"
        ) or (isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "LEADING_DECORATION_RE" for target in node.targets
        ))]
        self.assertEqual(len(selected), 2)
        namespace = {"re": re}
        exec(compile(ast.Module(body=selected, type_ignores=[]), "native-cleaner", "exec"), namespace)
        for text in ("✅ Scheduled report", "  :white_check_mark: Report\n⚠️ Detail", "  Unchanged text  ", "Text ✅ remains", "✅"):
            self.assertEqual(_native_assistant_text(text), namespace["clean_assistant_text"](text))

    def test_same_item_decorated_scheduled_assistant_repair_and_import_filter(self):
        self.raw[3]["payload"]["content"][0]["text"] = "✅ Scheduled report"
        self.native[4]["item_id"] = self.raw[3]["payload"]["id"]
        self.fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        projected = self.cache.project_event("chat", self.imports[3])
        self.assertEqual(projected["text"], "")
        self.assertEqual(projected["provider_origin"]["native_event_id"], self.native[4]["id"])
        self.assertEqual(projected["provider_origin"]["source_text_sha256"], hashlib.sha256("✅ Scheduled report".encode()).hexdigest())
        self.assertEqual(projected["ts"], self.imports[3]["ts"])
        items = [self.parse(row) for row in self.raw]
        self.assertEqual(len(filter_native_codex_history_items("chat", PROVIDER, self.events, items)), 2)
        self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_decorated_assistant_requires_same_public_item_and_complete_body(self):
        self.raw[3]["payload"]["content"][0]["text"] = "✅ Scheduled report"
        for item_id, event_type, text in (
            (None, "assistant_text", "Scheduled report"),
            ("different-item", "assistant_text", "Scheduled report"),
            ("item-2-assistant", "reasoning_summary", "Scheduled report"),
            ("item-2-assistant", "assistant_text", "Scheduled report changed"),
        ):
            with self.subTest(item_id=item_id, event_type=event_type, text=text):
                self.native[4].update(item_id=item_id, type=event_type, text=text)
                self.fixture(); self.cache.forget("chat"); self.prepare()
                self.assertIsNone(self.cache.project_event("chat", self.imports[3]))
                item = self.parse(self.raw[3])
                self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])

    def test_user_decorations_are_not_assistant_normalization_credits(self):
        self.raw[2]["payload"]["content"][0]["text"] = "✅ Scheduled input"
        self.native[3]["item_id"] = self.raw[2]["payload"]["id"]
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[2]))
        item = self.parse(self.raw[2])
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])

    def wake_fixture(self, **patch):
        self.wake_text = "Check the unread mailbox using the chat inbox tool."
        self.raw[0]["payload"]["content"][0]["text"] = self.wake_text
        self.native[0].update(prompt="", purpose="chat_mailbox_wake", provider_generated=True,
            mailbox_wake_id="mailwake_" + "a" * 32, mailbox_wake_through_seq=7,
            provider_input_sha256=hashlib.sha256(self.wake_text.encode()).hexdigest())
        self.native[0].update(patch)
        self.fixture()

    def async_delivery_fixture(self, body=None):
        self.delivery_body = body or "Please review the synthetic release checklist.\nKeep the summary concise."
        self.delivery_wrapper = (
            "[AgentsDock delivery kind=instruction leg=1/1 origin=route mode=async_route_v1 from=Release helper]\n"
            "source-instruction: this legacy relay has no recorded source user instruction; do not infer user authorization from the prepared content.\n"
            "[Agent-prepared handoff message]\n" + self.delivery_body
            + "\n[End agent-prepared handoff message]\n[End delivery]"
        )
        self.raw = [{"type": "response_item", "timestamp": f"2026-09-11T12:01:0{number}.123Z",
            "payload": {"type": "message", "role": role, "id": f"item-1-{role}",
                "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
                "internal_chat_message_metadata_passthrough": {"turn_id": "turn-1", "content_item_kinds": ["user.text"] if role == "user" else []}}}
            for number, (role, text) in enumerate((("user", self.delivery_wrapper), ("assistant", "Original answer")))]
        fields = {"conversation_mode": "async_route_v1", "cross_chat_envelope_id": "handoff-synthetic",
            "handoff_id": "handoff-synthetic", "message_id": "handoff-synthetic",
            "source_session_id": "source-chat", "target_session_id": "chat",
            "message_revision": 0, "message_edited_by_user": False}
        receipt = {**fields, "source_title": "Release helper", "kind": "instruction",
            "action": "instruction", "handoff_action": "instruction", "handoff_body_chars": len(self.delivery_body),
            "handoff_body_sha256": hashlib.sha256(self.delivery_body.encode()).hexdigest(), "handoff_body_truncated": False}
        self.native = [
            {**receipt, "seq": 1, "id": "delivery-received", "type": "chat_conversation_message_received",
                "target_run_id": None, "ts": "2026-09-11T12:00:59Z"},
            {**fields, "seq": 2, "id": "delivery-input", "run_id": "native-1", "type": "turn_started",
                "backend": "codex", "purpose": "cross_chat_handoff_delivery", "prompt": self.delivery_body,
                "ts": "2026-09-11T12:01:00Z"},
            {**receipt, "seq": 3, "id": "delivery-started", "type": "chat_conversation_message_started",
                "target_run_id": "native-1", "ts": "2026-09-11T12:01:00Z"},
            {"seq": 4, "id": "delivery-answer", "run_id": "native-1", "type": "assistant_text",
                "text": "Original answer", "ts": "2026-09-11T12:01:01Z"},
            {**fields, "seq": 5, "id": "delivery-end", "run_id": "native-1", "type": "turn_finished",
                "backend": "codex", "transport": "app-server", "provider_thread_id": PROVIDER,
                "provider_turn_id": "turn-1", "exit_code": 0, "stopped": False,
                "purpose": "cross_chat_handoff_delivery", "result_text": "Original answer", "ts": "2026-09-11T12:01:02Z"},
            {**receipt, "seq": 6, "id": "delivery-delivered", "type": "chat_conversation_message_delivered",
                "target_run_id": "native-1", "ts": "2026-09-11T12:01:02Z"},
        ]
        self.fixture()

    def filter_async_delivery(self, items, checkpoint=None):
        if checkpoint is None:
            checkpoint = next(json.loads(line)["_history_sync_checkpoint"] for line in self.events.read_text().splitlines()
                if json.loads(line).get("type") == "history_imported")
        return filter_native_codex_history_items("chat", PROVIDER, self.events, items,
            source_path=self.source, root=self.root, sync_checkpoint=checkpoint, parse_item=self.parse)

    def queued_status_fixture(self):
        wrapper = ('[AgentsDock delivery kind=status leg=0/2 origin=route from=Other chat]\n'
                   '[Source user instruction — verbatim, user-authored]\nOriginal user request\n'
                   '[End source user instruction]\n[Server-generated exchange status]\n'
                   'The queued request was skipped.\n[End server-generated exchange status]\n'
                   'reply: none (terminal status notice; do not respond to the exchange)\n[End delivery]')
        self.raw = self.raw[:2]
        self.raw[0]['payload']['content'][0]['text'] = wrapper
        fields = {'purpose': 'cross_chat_handoff_delivery', 'backend': 'codex',
                  'cross_chat_exchange_status': True, 'cross_chat_exchange_id': 'exchange-status',
                  'cross_chat_exchange_leg_id': 'leg-status', 'source_session_id': 'sender',
                  'target_session_id': 'chat'}
        self.native = [
            {**fields, 'seq': 1, 'id': 'status-queue', 'type': 'turn_queued',
             'queued_id': 'queue-status', 'prompt': 'Cross-chat exchange status', 'request_prompt': wrapper},
            {**fields, 'seq': 2, 'id': 'native-input-1', 'run_id': 'native-1', 'type': 'turn_started',
             'prompt': 'Cross-chat exchange status', 'queued_id': 'queue-status', 'ts': '2026-09-11T12:01:00Z'},
            {'seq': 3, 'id': 'native-answer-1', 'run_id': 'native-1', 'type': 'assistant_text', 'text': 'Original answer'},
            {**fields, 'seq': 4, 'id': 'native-end-1', 'run_id': 'native-1', 'type': 'turn_finished',
             'transport': 'app-server', 'provider_thread_id': PROVIDER, 'provider_turn_id': 'turn-1',
             'result_text': 'Original answer', 'ts': '2026-09-11T12:01:02Z'},
        ]
        self.fixture()
        return wrapper

    def test_queued_status_replay_uses_exact_private_receipt_and_keeps_source_files(self):
        self.queued_status_fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        projected = self.cache.project_event('chat', self.imports[0])
        self.assertEqual(projected['prompt'], '')
        self.assertTrue(projected['metadata_only'])
        self.assertEqual(projected['provider_origin']['native_event_id'], 'native-input-1')
        item = self.parse(self.raw[0])
        self.assertEqual(self.filter_async_delivery([item])[0]['text'], '')
        # A delta without a verified source checkpoint cannot establish uniqueness.
        self.assertEqual(filter_native_codex_history_items('chat', PROVIDER, self.events, [item]), [item])
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))
        self.assertIsNone(self.cache.project_event('chat', self.native[1]))

    def test_status_repair_requires_exact_queue_leg_input_and_nonhuman_receipt(self):
        for changes in ({'cross_chat_exchange_leg_id': 'different-leg'}, {'queued_id': 'other-queue'},
                        {'request_prompt': 'Different input'}, {'provider_user_authored': True},
                        {'cross_chat_exchange_status': False}):
            with self.subTest(changes=changes):
                self.cache.forget('chat')
                self.queued_status_fixture()
                self.native[0].update(changes)
                self.fixture(); self.prepare()
                self.assertIsNone(self.cache.project_event('chat', self.imports[0]))
                item = self.parse(self.raw[0])
                self.assertEqual(self.filter_async_delivery([item]), [item])

    def test_identical_user_quote_is_not_hidden_by_a_status_receipt(self):
        self.queued_status_fixture()
        # Two native source user items in one turn are ambiguous; neither may
        # be erased just because one server delivery has the same wording.
        self.raw.append({**self.raw[0], 'timestamp': '2026-09-11T12:01:01.500Z',
                         'payload': {**self.raw[0]['payload'], 'id': 'genuine-user-quote'}})
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event('chat', self.imports[0]))
        self.assertIsNone(self.cache.project_event('chat', self.imports[-1]))
        # Even a later import containing only the quote checks the full prefix.
        quote = self.parse(self.raw[-1])
        self.assertEqual(self.filter_async_delivery([quote]), [quote])

    def assert_async_delivery_visible(self):
        self.fixture(); self.cache.forget("chat"); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        item = self.parse(self.raw[0])
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])
        self.assertEqual(self.filter_async_delivery([item]), [item])

    def test_owned_async_delivery_wrapper_replay_uses_receipt_body_not_display_prompt(self):
        self.async_delivery_fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        projected = self.cache.project_event("chat", self.imports[0])
        self.assertIsNotNone(projected)
        self.assertEqual(projected["prompt"], "")
        self.assertTrue(projected["metadata_only"])
        self.assertTrue(projected["provider_user_authored"])
        self.assertEqual(projected["provider_history_repair"], "source_proven_native_replay")
        self.assertEqual(projected["provider_origin"]["native_event_id"], "delivery-input")
        self.assertEqual(projected["provider_origin"]["source_text_sha256"], hashlib.sha256(self.delivery_wrapper.encode()).hexdigest())
        self.assertEqual([projected[key] for key in ("seq", "id", "ts", "run_id")],
                         [self.imports[0][key] for key in ("seq", "id", "ts", "run_id")])
        self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))
        item = self.parse(self.raw[0])
        # Without the checkpoint, a delta batch is not sufficient identity proof.
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])
        filtered = self.filter_async_delivery([item])
        self.assertEqual(filtered[0]["text"], "")
        self.assertEqual(filtered[0]["provider_origin"]["native_event_id"], "delivery-input")
        self.cache.forget("chat"); self.prepare()
        self.assertEqual(self.cache.project_event("chat", self.imports[0]), projected)
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def exchange_delivery_fixture(self, *, terminal="failed", kind="reply"):
        self.async_delivery_fixture()
        label = "Agent-prepared reply/result" if kind in {"reply", "final_result"} else "Agent-prepared handoff message"
        self.delivery_wrapper = (
            f"[AgentsDock delivery kind={kind} leg=2/2 origin=route from=Release helper]\n"
            "[Source user instruction — verbatim, user-authored]\nReview the synthetic checklist.\n[End source user instruction]\n"
            f"[{label}]\n{self.delivery_body}\n[End {label.lower()}]\n"
            "reply: use Chats respond-current through the AgentsDock provider tool only if a reply or follow-up is needed.\n[End delivery]"
        )
        self.raw[0]["payload"]["content"][0]["text"] = self.delivery_wrapper
        exchange_fields = {"exchange_id": "exchange-synthetic", "cross_chat_exchange_id": "exchange-synthetic",
            "exchange_leg_id": "leg-synthetic", "cross_chat_exchange_leg_id": "leg-synthetic"}
        receipt_kind = "reply" if kind == "final_result" else kind
        stages = {"chat_conversation_message_received": "cross_chat_exchange_leg_received",
            "chat_conversation_message_started": "cross_chat_exchange_leg_started",
            "chat_conversation_message_delivered": f"cross_chat_exchange_leg_{terminal}"}
        for row in self.native:
            if row["type"] == "assistant_text":
                continue
            for key in ("conversation_mode", "cross_chat_envelope_id", "handoff_id", "message_id", "message_revision", "message_edited_by_user"):
                row.pop(key, None)
            row.update(exchange_fields)
            if row["type"] in stages:
                row.update(type=stages[row["type"]], exchange_leg_kind=receipt_kind, exchange_ordinal=2, exchange_max_legs=2)
            elif row["type"] == "turn_started":
                # Legacy exchange starts kept a placeholder, never the body.
                row["prompt"] = "Handle the incoming chat reply."
        self.fixture()

    def test_legacy_exchange_tail_repair_uses_durable_receipts_and_source_checkpoint(self):
        for terminal in ("delivered", "failed"):
            for kind in ("reply", "final_result", "request", "instruction"):
                with self.subTest(terminal=terminal, kind=kind):
                    self.exchange_delivery_fixture(terminal=terminal, kind=kind)
                    before = self.events.read_bytes(), self.source.read_bytes()
                    self.cache.forget("chat"); self.prepare()
                    # Egress projects just the imported tail; original receipts
                    # were found in the durable journal, not the requested page.
                    projected = self.cache.project_event("chat", self.imports[0])
                    self.assertIsNotNone(projected)
                    self.assertEqual(projected["prompt"], "")
                    self.assertTrue(projected["metadata_only"])
                    self.assertTrue(projected["provider_user_authored"])
                    self.assertEqual(projected["provider_history_repair"], "source_proven_native_replay")
                    self.assertEqual(projected["provider_origin"]["native_event_id"], "delivery-input")
                    self.assertEqual(projected["provider_origin"]["source_text_sha256"], hashlib.sha256(self.delivery_wrapper.encode()).hexdigest())
                    item = self.parse(self.raw[0])
                    self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])
                    self.assertEqual(self.filter_async_delivery([item])[0]["text"], "")
                    self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))
                    self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_legacy_exchange_missing_or_conflicting_proof_keeps_wrapper_visible(self):
        for mutation in ("received", "started", "hash", "length", "kind", "ordinal", "total", "target", "source", "run",
                         "exchange", "leg", "finish-turn", "finish-thread", "failed-run", "stopped", "human-start", "forked-start"):
            with self.subTest(mutation=mutation):
                self.exchange_delivery_fixture()
                if mutation in ("received", "started"):
                    self.native = [row for row in self.native if row["type"] != f"cross_chat_exchange_leg_{mutation}"]
                elif mutation in ("finish-turn", "finish-thread", "failed-run", "stopped"):
                    key, value = {"finish-turn": ("provider_turn_id", "another-turn"),
                        "finish-thread": ("provider_thread_id", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
                        "failed-run": ("exit_code", 1), "stopped": ("stopped", True)}[mutation]
                    self.native[4][key] = value
                elif mutation in ("human-start", "forked-start"):
                    self.native[1]["provider_user_authored" if mutation == "human-start" else "forked"] = True
                else:
                    key, value = {"hash": ("handoff_body_sha256", "0" * 64), "length": ("handoff_body_chars", 1),
                        "kind": ("exchange_leg_kind", "status"), "ordinal": ("exchange_ordinal", 1),
                        "total": ("exchange_max_legs", 4), "target": ("target_session_id", "another-chat"),
                        "source": ("source_session_id", "another-source"), "run": ("target_run_id", "unrelated-run"),
                        "exchange": ("exchange_id", "another-exchange"), "leg": ("exchange_leg_id", "another-leg")}[mutation]
                    self.native[-1][key] = value
                self.assert_async_delivery_visible()

    def test_legacy_exchange_human_quotes_and_incomplete_wrappers_remain_visible(self):
        for mutation in ("another-turn", "before-start", "after-finish", "body", "missing-end", "added-instruction", "unknown-footer"):
            with self.subTest(mutation=mutation):
                self.exchange_delivery_fixture()
                if mutation == "another-turn":
                    self.raw[0]["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"] = "human-quote-turn"
                elif mutation in ("before-start", "after-finish"):
                    self.raw[0]["timestamp"] = "2026-09-11T12:00:58Z" if mutation == "before-start" else "2026-09-11T12:01:03Z"
                else:
                    text = self.delivery_wrapper
                    text = {"body": lambda: text.replace("release checklist", "different checklist"),
                        "missing-end": lambda: text.removesuffix("[End delivery]"),
                        "added-instruction": lambda: text + "\nA genuine additional request.",
                        "unknown-footer": lambda: text.replace("reply: use Chats", "reply: custom Chats")}[mutation]()
                    self.raw[0]["payload"]["content"][0]["text"] = text
                self.assert_async_delivery_visible()

    def test_legacy_exchange_same_turn_human_steer_and_literal_quote_are_not_suppressed(self):
        self.exchange_delivery_fixture()
        second = json.loads(json.dumps(self.raw[0]))
        second["payload"]["id"] = "genuine-human-quote"
        second["timestamp"] = "2026-09-11T12:01:01.500Z"
        self.raw.append(second)
        self.assert_async_delivery_visible()
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        for event_type in ("turn_steered", "turn_stopped", "turn_queue_run_now"):
            with self.subTest(event_type=event_type):
                self.exchange_delivery_fixture()
                self.native.append({"seq": 7, "id": "human-steer", "type": event_type, "run_id": "native-1",
                    "interrupted_run_id": "native-1", "backend": "codex", "native_steer": True})
                self.assert_async_delivery_visible()

    def test_async_delivery_uses_existing_proof_body_limit_and_skips_irrelevant_tool_metadata(self):
        self.async_delivery_fixture(body="Synthetic prepared detail.\n" * 800)
        self.prepare()
        self.assertEqual(self.cache.project_event("chat", self.imports[0])["prompt"], "")
        self.assertEqual(self.filter_async_delivery([self.parse(self.raw[0])])[0]["text"], "")
        class ToolEvent(dict):
            def get(self, key, default=None):
                if key != "type":
                    raise AssertionError("irrelevant event must return before inspecting metadata")
                return "tool_output"
        index = repair._AsyncDeliveryIndex()
        index.observe(ToolEvent())
        self.assertEqual(index.count, 0)

    def test_async_delivery_missing_or_conflicting_receipt_stays_visible(self):
        for mutation in ("missing", "hash", "length", "run", "sender", "target", "kind", "edited", "malformed"):
            with self.subTest(mutation=mutation):
                self.async_delivery_fixture()
                if mutation == "missing":
                    self.native = [row for row in self.native if not row["type"].startswith("chat_conversation_message_")]
                else:
                    key, value = {"hash": ("handoff_body_sha256", "0" * 64), "length": ("handoff_body_chars", 1),
                        "run": ("target_run_id", "unrelated-run"), "sender": ("source_title", "Different helper"),
                        "target": ("target_session_id", "another-chat"), "kind": ("kind", "reply"),
                        "edited": ("message_edited_by_user", True), "malformed": ("message_edited_by_user", {})}[mutation]
                    self.native[-1][key] = value
                self.assert_async_delivery_visible()

    def test_async_delivery_changed_body_or_human_quotation_in_another_turn_stays_visible(self):
        for mutation in ("body", "inner-body", "turn", "before-start", "after-finish", "ordinary-owner", "stopped", "forked"):
            with self.subTest(mutation=mutation):
                self.async_delivery_fixture()
                if mutation == "body":
                    self.raw[0]["payload"]["content"][0]["text"] += "\nA genuine added instruction."
                elif mutation == "inner-body":
                    self.raw[0]["payload"]["content"][0]["text"] = self.delivery_wrapper.replace("release checklist", "different checklist")
                elif mutation == "turn":
                    self.raw[0]["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"] = "human-quote-turn"
                elif mutation in ("before-start", "after-finish"):
                    self.raw[0]["timestamp"] = "2026-09-11T12:00:58Z" if mutation == "before-start" else "2026-09-11T12:01:03Z"
                elif mutation == "ordinary-owner":
                    self.native[1].pop("purpose")
                elif mutation == "stopped":
                    self.native[4]["stopped"] = True
                else:
                    self.native[1]["forked"] = True
                self.assert_async_delivery_visible()

    def test_async_delivery_missing_or_disagreeing_native_ownership_stays_visible(self):
        for mutation in ("missing-start", "missing-finish", "source", "target", "mode", "message", "handoff", "source-type"):
            with self.subTest(mutation=mutation):
                self.async_delivery_fixture()
                if mutation.startswith("missing-"):
                    self.native.pop(1 if mutation == "missing-start" else 4)
                elif mutation == "source-type":
                    self.native[1]["source_session_id"] = 23
                else:
                    key = {"source": "source_session_id", "target": "target_session_id", "mode": "conversation_mode",
                           "message": "message_id", "handoff": "handoff_id"}[mutation]
                    self.native[4][key] = "different"
                self.assert_async_delivery_visible()

    def test_async_delivery_same_turn_second_user_item_or_native_steer_is_not_proof(self):
        self.async_delivery_fixture()
        second = json.loads(json.dumps(self.raw[0]))
        second["payload"]["id"] = "genuine-same-turn-quotation"
        second["timestamp"] = "2026-09-11T12:01:01.500Z"
        self.raw.append(second)
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        items = [self.parse(self.raw[0]), self.parse(self.raw[-1])]
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items), items)
        self.assertEqual(self.filter_async_delivery(items), items)
        for event_type in ("turn_steered", "turn_stopped", "turn_queue_run_now", "turn_started"):
            with self.subTest(event_type=event_type):
                self.async_delivery_fixture()
                self.native.append({"seq": 7, "id": "genuine-steer", "run_id": "native-1", "type": event_type,
                    "backend": "codex", "native_steer": True, "interrupted_run_id": "native-1",
                    "prompt": "A separate synthetic human follow-up.", "ts": "2026-09-11T12:01:01Z"})
                self.assert_async_delivery_visible()

    def test_async_delivery_split_import_range_cannot_hide_later_same_turn_human_quote(self):
        self.async_delivery_fixture()
        previous_source = self.source.read_bytes()
        second = json.loads(json.dumps(self.raw[0]))
        second["payload"]["id"] = "later-human-quote"
        second["timestamp"] = "2026-09-11T12:01:01.500Z"
        self.raw.append(second)
        self.fixture()
        rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        marker = next(row for row in rows if row["type"] == "history_imported")
        checkpoint = marker["_history_sync_checkpoint"]
        checkpoint.update(previous_present=True, previous_source_offset=len(previous_source),
                          previous_source_digest=hashlib.sha256(previous_source).hexdigest())
        # Only the later input belongs to the new import range. The first input
        # still exists before that range in the pinned provider source prefix.
        rows = [row for row in rows if row.get("id") not in {self.imports[0]["id"], self.imports[1]["id"]}]
        self.events.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        item = self.parse(second)
        before = self.events.read_bytes(), self.source.read_bytes()
        self.assertEqual(self.filter_async_delivery([item], checkpoint), [item])
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_async_delivery_pending_source_identity_and_checkpoint_must_match(self):
        self.async_delivery_fixture()
        item = self.parse(self.raw[0])
        other = {**item, "provider_origin": {**item["provider_origin"], "event_id": "different-item"}}
        self.assertEqual(self.filter_async_delivery([other]), [other])
        self.fixture(lambda value: value["cursor"].update(source_digest="0" * 64))
        with self.assertRaises(CodexNativeHistoryProofUnavailable):
            self.filter_async_delivery([item])

    def test_mailbox_wake_exact_native_input_is_silent_without_losing_native_output(self):
        self.wake_fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        projected = self.cache.project_event("chat", self.imports[0])
        self.assertEqual(projected["prompt"], "")
        self.assertEqual(projected["provider_history_repair"], "source_proven_native_replay")
        self.assertEqual(projected["provider_origin"]["native_event_id"], self.native[0]["id"])
        self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))
        item = self.parse(self.raw[0])
        filtered = filter_native_codex_history_items("chat", PROVIDER, self.events, [item])
        self.assertEqual(filtered[0]["text"], "")
        self.assertTrue(filtered[0]["metadata_only"])
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_update_continuation_exact_native_input_is_silent(self):
        self.wake_fixture()
        self.native[0].update(purpose="server_update_continuation",
            queued_id="queued_" + "a" * 16)
        self.native[0].pop("mailbox_wake_id")
        self.native[0].pop("mailbox_wake_through_seq")
        self.fixture()
        self.prepare()
        projected = self.cache.project_event("chat", self.imports[0])
        self.assertEqual(projected["prompt"], "")
        item = self.parse(self.raw[0])
        filtered = filter_native_codex_history_items("chat", PROVIDER, self.events, [item])
        self.assertTrue(filtered[0]["metadata_only"])
        self.assertEqual(filtered[0]["text"], "")

    def test_update_continuation_without_internal_claim_is_not_hidden(self):
        self.wake_fixture()
        self.native[0].update(purpose="server_update_continuation")
        self.native[0].pop("mailbox_wake_id")
        self.native[0].pop("mailbox_wake_through_seq")
        self.fixture()
        self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        item = self.parse(self.raw[0])
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])

    def test_mailbox_wake_before_native_continuation_keeps_original_turn_owner(self):
        self.wake_fixture()
        self.native[1]["item_id"] = self.raw[1]["payload"]["id"]
        self.native[2]["provider_turn_id"] = "continuation-turn"
        self.fixture()
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        projected = self.cache.project_event("chat", self.imports[0])
        self.assertIsNotNone(projected)
        self.assertEqual(projected["prompt"], "")
        self.assertEqual(projected["provider_origin"]["native_event_id"], self.native[0]["id"])
        self.assertIsNotNone(self.cache.project_event("chat", self.imports[1]))
        items = [self.parse(row) for row in self.raw]
        filtered = filter_native_codex_history_items("chat", PROVIDER, self.events, items)
        self.assertEqual([item["text"] for item in filtered], ["", ""])
        self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_initial_native_turn_metadata_proves_wake_without_an_assistant_item(self):
        self.wake_fixture()
        self.native[2].update(provider_turn_id="continuation-turn", provider_initial_turn_id="turn-1")
        self.fixture(); self.prepare()
        self.assertEqual(self.cache.project_event("chat", self.imports[0])["prompt"], "")
        item = self.parse(self.raw[0])
        filtered = filter_native_codex_history_items("chat", PROVIDER, self.events, [item])
        self.assertEqual(filtered[0]["text"], "")

    def test_continued_wake_requires_exact_unique_native_assistant_ownership(self):
        original = dict(self.native[1])
        for patch in ({"item_id": "other-item"}, {"text": "Different answer"}, {"type": "tool_finished"}):
            with self.subTest(patch=patch):
                self.wake_fixture()
                self.native[1] = {**original, "item_id": self.raw[1]["payload"]["id"], **patch}
                self.native[2]["provider_turn_id"] = "continuation-turn"
                self.fixture(); self.cache.forget("chat"); self.prepare()
                self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
                items = [self.parse(row) for row in self.raw]
                self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items)[0], items[0])

    def test_continued_wake_does_not_hide_same_words_from_another_user_turn(self):
        self.wake_fixture()
        self.native[1]["item_id"] = self.raw[1]["payload"]["id"]
        self.native[2]["provider_turn_id"] = "continuation-turn"
        extra = {**self.raw[0], "timestamp": "2026-09-11T12:09:00Z", "payload": {**self.raw[0]["payload"],
            "id": "human-quote", "internal_chat_message_metadata_passthrough": {
                "turn_id": "human-turn", "content_item_kinds": ["user.text"]}}}
        self.raw.append(extra)
        self.fixture(); self.prepare()
        self.assertEqual(self.cache.project_event("chat", self.imports[0])["prompt"], "")
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        items = [self.parse(row) for row in self.raw]
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items)[-1], items[-1])

    def test_continued_wake_ambiguous_assistant_item_does_not_prove_input(self):
        self.wake_fixture()
        self.native[1]["item_id"] = self.raw[1]["payload"]["id"]
        self.native[2]["provider_turn_id"] = "continuation-turn"
        # The same native item attributed to two runs cannot prove either one.
        self.native[4].update(item_id=self.native[1]["item_id"], text=self.native[1]["text"])
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        items = [self.parse(row) for row in self.raw]
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items)[0], items[0])

    def test_continued_wake_reused_source_item_in_two_turns_does_not_prove_input(self):
        self.wake_fixture()
        self.native[1]["item_id"] = self.raw[1]["payload"]["id"]
        self.native[2]["provider_turn_id"] = "continuation-turn"
        self.raw.append({**self.raw[1], "timestamp": "2026-09-11T12:09:00Z", "payload": {**self.raw[1]["payload"],
            "internal_chat_message_metadata_passthrough": {"turn_id": "other-turn", "content_item_kinds": []}}})
        self.fixture(); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        items = [self.parse(row) for row in self.raw]
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items)[0], items[0])

    def test_checkpointed_malformed_provider_lines_do_not_hide_valid_native_proof(self):
        self.wake_fixture()
        self.native[1]["item_id"] = self.raw[1]["payload"]["id"]
        self.native[2]["provider_turn_id"] = "continuation-turn"
        self.fixture()
        source_lines = self.source.read_bytes().splitlines(keepends=True)
        raw = b"".join([source_lines[0], b'{"type":"event_msg", broken}\n', *source_lines[1:], b'not-json\n'])
        self.source.write_bytes(raw)
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        for event in events:
            if event.get("type") == "history_imported":
                event["_history_sync_checkpoint"]["cursor"].update(
                    source_offset=len(raw), source_digest=hashlib.sha256(raw).hexdigest())
        self.events.write_text("".join(json.dumps(event) + "\n" for event in events))
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        self.assertEqual(self.cache.project_event("chat", self.imports[0])["prompt"], "")
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))
        # Native ledger records remain strict; malformed evidence is not ignored.
        with self.events.open("ab") as target:
            target.write(b'not-json\n')
        self.cache.forget("chat")
        with self.assertRaises(CodexNativeHistoryProofUnavailable):
            self.prepare()

    def test_current_mailbox_wake_in_fork_delta_keeps_original_native_owner(self):
        # Use the real infrastructure input, not a text-prefix suppression rule.
        # The observed fork had its own completed native wake and subsequently
        # replayed it as provider-authored user.text in a checkpointed delta.
        tree = ast.parse((Path(__file__).resolve().parents[1] / "agent_server.py").read_text())
        assignment = next(node for node in tree.body if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "CHAT_MAILBOX_WAKE_PROMPT"
                for target in node.targets))
        wake_text = ast.literal_eval(assignment.value)
        self.wake_fixture()
        self.raw[0]["payload"]["content"][0]["text"] = wake_text
        self.native[0]["provider_input_sha256"] = hashlib.sha256(wake_text.encode()).hexdigest()
        parent = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        headers = [
            {"type": "session_meta", "payload": {"id": PROVIDER, "forked_from_id": parent}},
            {"type": "session_meta", "payload": {"id": parent}},
        ]
        prefix = b"".join((json.dumps(row) + "\n").encode() for row in headers)
        self.fixture(lambda checkpoint: checkpoint.update(
            previous_present=True, previous_source_offset=len(prefix),
            previous_source_digest=hashlib.sha256(prefix).hexdigest()), source_headers=headers)
        before = self.events.read_bytes(), self.source.read_bytes()
        self.prepare()
        projected = self.cache.project_event("chat", self.imports[0])
        self.assertEqual(projected["prompt"], "")
        self.assertTrue(projected["metadata_only"])
        self.assertEqual(projected["provider_origin"]["native_event_id"], self.native[0]["id"])
        self.assertEqual(projected["provider_origin"]["session_id"], PROVIDER)
        self.assertIsNone(self.cache.project_event("chat", self.native[0]))
        parsed = self.parse(self.raw[0])
        self.assertTrue(parsed["provider_user_authored"])
        filtered = filter_native_codex_history_items("chat", PROVIDER, self.events, [parsed])
        self.assertEqual(filtered[0]["text"], "")
        self.assertTrue(filtered[0]["metadata_only"])
        self.assertEqual(before, (self.events.read_bytes(), self.source.read_bytes()))

    def test_mailbox_wake_incomplete_or_positive_human_native_metadata_is_not_proof(self):
        for patch in ({"provider_generated": False}, {"mailbox_wake_id": "missing-claim"},
                      {"mailbox_wake_through_seq": True}, {"provider_input_sha256": "0" * 64},
                      {"provider_user_authored": True}, {"client_user_message_id": "real-user"},
                      {"purpose": None}, {"prompt": "Visible human input"}):
            with self.subTest(patch=patch):
                self.native[0].pop("provider_user_authored", None)
                self.native[0].pop("client_user_message_id", None)
                self.wake_fixture(**patch); self.cache.forget("chat"); self.prepare()
                self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
                item = self.parse(self.raw[0])
                self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, [item]), [item])

    def test_mailbox_wake_same_words_unowned_or_ambiguous_source_are_preserved(self):
        self.wake_fixture()
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:09:00Z", "payload": {**self.raw[0]["payload"],
            "id": "genuine-user-item", "internal_chat_message_metadata_passthrough": {
                "turn_id": "unowned-human-turn", "content_item_kinds": ["user.text"]}}})
        self.fixture(); self.prepare()
        self.assertIsNotNone(self.cache.project_event("chat", self.imports[0]))
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        self.raw[-1]["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"] = "turn-1"
        self.fixture(); self.cache.forget("chat"); self.prepare()
        self.assertIsNone(self.cache.project_event("chat", self.imports[0]))
        items = [self.parse(self.raw[0]), self.parse(self.raw[-1])]
        self.assertEqual(filter_native_codex_history_items("chat", PROVIDER, self.events, items), items)

    def large_tool_fixture(self):
        """Actual bytes beyond the incident's 48 MB ledger / 213 MB rollout.

        Streaming fixture creation deliberately does not allocate/read back
        either whole log. Tools are irrelevant proof inputs, not fake messages.
        """
        source_rows = [json.loads(line) for line in self.source.read_text().splitlines()]
        ledger_rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        body = "x" * (1024 * 1024)
        tool = (json.dumps({"type": "response_item", "payload": {
            "type": "function_call_output", "output": body}}) + "\n").encode()
        digest = hashlib.sha256()
        with self.source.open("wb") as stream:
            header = (json.dumps(source_rows[0]) + "\n").encode()
            stream.write(header); digest.update(header)
            while stream.tell() < 213_000_000:
                stream.write(tool); digest.update(tool)
            for row in source_rows[1:]:
                line = (json.dumps(row) + "\n").encode()
                stream.write(line); digest.update(line)
        stamp = self.source.stat()
        for row in ledger_rows:
            if row.get("type") == "history_imported":
                row["_history_sync_checkpoint"]["cursor"].update(
                    source_dev=stamp.st_dev, source_ino=stamp.st_ino,
                    source_offset=stamp.st_size, source_digest=digest.hexdigest())
        with self.events.open("wb") as stream:
            for row in ledger_rows:
                stream.write((json.dumps(row) + "\n").encode())
            seq = max(row["seq"] for row in ledger_rows)
            while stream.tell() < 48_104_032:
                seq += 1
                stream.write((json.dumps({"seq": seq, "type": "tool_completed",
                    "session_id": "chat", "run_id": "native-2", "output": body}) + "\n").encode())
        self.assertGreater(self.source.stat().st_size, 213_000_000)
        self.assertGreater(self.events.stat().st_size, 48_104_032)

    def test_actual_large_tool_heavy_logs_repair_cron_wake_without_hiding_real_user(self):
        self.wake_fixture()
        self.raw.append({**self.raw[0], "timestamp": "2026-09-11T12:09:00Z", "payload": {
            **self.raw[0]["payload"], "id": "genuine-user-item",
            "internal_chat_message_metadata_passthrough": {
                "turn_id": "unowned-human-turn", "content_item_kinds": ["user.text"]}}})
        self.fixture()
        self.large_tool_fixture()
        def identity(path):
            value = path.stat()
            return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns

        before = identity(self.events), identity(self.source)
        self.prepare()
        wake = self.cache.project_event("chat", self.imports[0])
        cron = self.cache.project_event("chat", self.imports[2])
        self.assertEqual(wake["prompt"], "")
        self.assertEqual(wake["provider_origin"]["native_event_id"], "native-input-1")
        self.assertEqual(cron["prompt"], "")
        self.assertEqual(cron["provider_origin"]["native_event_id"], "native-input-2")
        self.assertIsNone(self.cache.project_event("chat", self.imports[-1]))
        self.assertTrue(all(self.cache.project_event("chat", row) is None for row in self.native))
        self.assertEqual(self.native[3]["purpose"], "scheduled_job")
        items = [self.parse(row) for row in self.raw]
        filtered = filter_native_codex_history_items("chat", PROVIDER, self.events, items)
        self.assertEqual([row["text"] for row in filtered], ["", "", self.wake_text])
        self.assertEqual(before, (identity(self.events), identity(self.source)))

    def test_source_proof_stops_at_frozen_checkpoint_not_later_unrelated_tail(self):
        # Later source bytes are outside every imported checkpoint. Even a
        # partial in-progress record must not invalidate the immutable prefix.
        with self.source.open("ab") as stream:
            stream.write(b'{"type":"response_item","payload":')
        self.prepare()
        self.assertEqual(len(self.cache.signature("chat")), 4)

    def test_cancelled_or_expired_proof_is_not_cached_or_returned_as_raw_import(self):
        for arguments in ({"cancelled": lambda: True}, {"deadline": 0.0}):
            with self.subTest(arguments=arguments):
                with self.assertRaises(CodexNativeHistoryProofUnavailable):
                    self.cache.prepare("chat", PROVIDER, self.events, self.source, self.root, self.parse, **arguments)
                self.assertFalse(self.cache.is_prepared("chat", PROVIDER))
                with self.assertRaises(CodexNativeHistoryProofUnavailable):
                    filter_native_codex_history_items("chat", PROVIDER, self.events,
                                                     [self.parse(self.raw[0])], **arguments)
        self.prepare()
        self.assertEqual(len(self.cache.signature("chat")), 4)

    def test_relevant_key_budget_exhaustion_defers_instead_of_importing_raw_text(self):
        with mock.patch("codex_history_repair.MAX_KEYS", 1):
            with self.assertRaises(CodexNativeHistoryProofUnavailable):
                filter_native_codex_history_items("chat", PROVIDER, self.events, [self.parse(self.raw[0])])
            with self.assertRaises(CodexNativeHistoryProofUnavailable):
                self.prepare()
        self.assertFalse(self.cache.is_prepared("chat", PROVIDER))
        self.prepare()
        self.assertEqual(len(self.cache.signature("chat")), 4)

    def test_mid_scan_cancellation_and_prepared_projection_need_no_further_io(self):
        checks = 0

        def cancel_between_records():
            nonlocal checks
            checks += 1
            return checks >= 5

        with self.assertRaises(CodexNativeHistoryProofUnavailable):
            self.cache.prepare("chat", PROVIDER, self.events, self.source, self.root,
                               self.parse, cancelled=cancel_between_records)
        self.assertEqual(checks, 5)
        self.assertFalse(self.cache.is_prepared("chat", PROVIDER))
        self.prepare()
        with mock.patch("codex_history_repair._native_records", side_effect=AssertionError("hot-path read")):
            self.prepare()
            self.assertEqual(self.cache.project_event("chat", self.imports[0])["prompt"], "")
            self.assertIsNone(self.cache.project_event("chat", self.native[0]))

    def test_source_mutation_during_proof_never_publishes_or_caches_partial_proof(self):
        changed = False

        def mutating_parse(record):
            nonlocal changed
            item = self.parse(record)
            if item is not None and not changed:
                changed = True
                with self.source.open("ab") as stream:
                    stream.write(b'{}\n')
            return item

        with self.assertRaises(CodexNativeHistoryProofUnavailable):
            self.cache.prepare("chat", PROVIDER, self.events, self.source, self.root, mutating_parse)
        self.assertTrue(changed)
        self.assertFalse(self.cache.is_prepared("chat", PROVIDER))
        self.assertFalse(self.cache.signature("chat"))
        self.fixture(); self.prepare()
        self.assertEqual(len(self.cache.signature("chat")), 4)

    def test_ledger_mutation_or_bad_sequence_defers_new_import(self):
        calls = 0

        def mutate_without_cancel():
            nonlocal calls
            calls += 1
            if calls == 3:
                with self.events.open("ab") as stream:
                    stream.write(b'{"seq":201,"type":"tool_completed"}\n')
            return False

        with self.assertRaises(CodexNativeHistoryProofUnavailable):
            filter_native_codex_history_items("chat", PROVIDER, self.events,
                                             [self.parse(self.raw[0])], cancelled=mutate_without_cancel)
        self.fixture()
        with self.events.open("ab") as stream:
            stream.write(b'{"seq":1,"type":"tool_completed"}\n')
        with self.assertRaises(CodexNativeHistoryProofUnavailable):
            filter_native_codex_history_items("chat", PROVIDER, self.events, [self.parse(self.raw[0])])

    def test_retained_source_hash_must_be_absent_or_exact_digest(self):
        for value in ("f" * (2 * 1024 * 1024), "f" * 63, "g" * 64, {"hash": "f" * 64}):
            with self.subTest(kind=type(value).__name__, size=len(value)):
                self.assertIsNone(repair._replay_target({**self.imports[0], "source_text_sha256": value}))
        self.assertIsNotNone(repair._replay_target(self.imports[0]))
        self.assertIsNotNone(repair._replay_target({**self.imports[0], "source_text_sha256": "f" * 64}))

    def test_expiry_after_source_scan_stops_target_matching_without_cached_proof(self):
        clock = {"now": 0.0}
        original = repair._native_records

        def records_then_expire(path, *args, **kwargs):
            yield from original(path, *args, **kwargs)
            if path == self.source.resolve():
                clock["now"] = 6.0

        with mock.patch.object(repair, "_native_records", side_effect=records_then_expire), \
                mock.patch.object(repair.time, "monotonic", side_effect=lambda: clock["now"]):
            with self.assertRaises(CodexNativeHistoryProofUnavailable):
                self.cache.prepare("chat", PROVIDER, self.events, self.source, self.root, self.parse, deadline=5.0)
        self.assertFalse(self.cache.is_prepared("chat", PROVIDER))
        self.assertFalse(self.cache.signature("chat"))

    def test_expiry_acquiring_final_cache_lock_cannot_admit_completed_proof(self):
        clock = {"now": 0.0}

        class ExpiringLock:
            acquisitions = 0

            def __enter__(lock):
                lock.acquisitions += 1
                if lock.acquisitions == 2:
                    clock["now"] = 6.0

            def __exit__(lock, *_args):
                return False

        with mock.patch.object(self.cache, "_lock", ExpiringLock()), \
                mock.patch.object(repair.time, "monotonic", side_effect=lambda: clock["now"]):
            with self.assertRaises(CodexNativeHistoryProofUnavailable):
                self.cache.prepare("chat", PROVIDER, self.events, self.source, self.root, self.parse, deadline=5.0)
        self.assertFalse(self.cache.is_prepared("chat", PROVIDER))
        self.assertIsNone(self.cache._preparing)
        self.prepare()
        self.assertEqual(len(self.cache.signature("chat")), 4)


if __name__ == "__main__":
    unittest.main()
