import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import agent_server
import httpx


class CompactTimelinePagingTests(unittest.IsolatedAsyncioTestCase):
    def test_plaintext_is_retained_in_trace_without_displacing_summary_preview(self):
        for scheduled in (False, True):
            with self.subTest(scheduled=scheduled):
                metadata = {"run_id": "channel-run"}
                if scheduled:
                    metadata.update(job_id="job-channel", job_title="Check", purpose="scheduled_job")
                self.write_events([
                    self.event(1, "turn_started", prompt="Question", **metadata),
                    self.event(2, "reasoning_summary", phase="summary", text="Public summary", **metadata),
                    self.event(3, "reasoning_text", phase="reasoning", text="Provider plaintext", **metadata),
                    self.event(4, "assistant_text", text="Answer", **metadata),
                    self.event(5, "turn_finished", result_text="Answer", **metadata),
                ])
                agent_server.TIMELINE_INDEX_CACHE.clear()
                page = agent_server.read_semantic_timeline_page(self.session_id, limit=2, tail=True)
                if not scheduled:
                    self.assertTrue(any(event["type"] == "reasoning_summary" for event in page["events"]))
                self.assertFalse(any(event["type"] == "reasoning_text" for event in page["events"]))
                trace = agent_server.read_indexed_run_trace(self.session_id, "channel-run", anchor_seq=5)
                self.assertEqual([event["type"] for event in trace["events"]], ["reasoning_summary", "reasoning_text"])
                self.assertEqual(agent_server.timeline_index_event_text(trace["events"][1]), "")

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.previous_state_dir = agent_server.STATE_DIR
        agent_server.STATE_DIR = Path(self.temporary.name)
        agent_server.FORK_INTERNAL_RUN_CACHE.clear()
        agent_server.FORK_INTERNAL_RUN_LOCKS.clear()
        agent_server.TIMELINE_INDEX_CACHE.clear()
        agent_server.TIMELINE_INDEX_LOCKS.clear()
        self.session_id = "compact-history-chat"
        path = agent_server.events_path(self.session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(self.event(seq, event_type)) + "\n" for seq, event_type in enumerate([
                "turn_started",
                "raw_event",
                "reasoning_summary",
                "assistant_text",
                "tool_started",
                "artifact_created",
                "tool_finished",
                "job_started",
                "process_started",
                "error",
                "provider_session",
                "turn_finished",
                "cwd_fallback",
                "file_uploaded",
                "history_imported",
                "handoff_digest_received",
                "backend_changed",
                "turn_stopped",
                "session_created",
                "job_finished",
                "code_diff",
                "queue_snapshot",
            ], start=1)),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        agent_server.FORK_INTERNAL_RUN_CACHE.clear()
        agent_server.FORK_INTERNAL_RUN_LOCKS.clear()
        agent_server.TIMELINE_INDEX_CACHE.clear()
        agent_server.TIMELINE_INDEX_LOCKS.clear()
        agent_server.EVENT_SEQ_CACHE.pop(self.session_id, None)
        agent_server.HISTORY_SEARCH_DIRTY.discard(self.session_id)
        agent_server.STATE_DIR = self.previous_state_dir
        self.temporary.cleanup()

    def test_client_safe_job_projection_is_immutable(self) -> None:
        for prompt in (None, 42):
            with self.subTest(prompt=prompt):
                job = {"id": "job-1", "title": "Data Repeater"}
                if prompt is not None:
                    job["prompt"] = prompt
                event = self.event(23, "job_created", job=job)

                projected = agent_server.client_safe_event(event)

                self.assertIsNot(projected, event)
                self.assertIsNot(projected["job"], job)
                self.assertEqual(projected["job"]["prompt"], "")
                if prompt is None:
                    self.assertNotIn("prompt", job)
                else:
                    self.assertEqual(job["prompt"], prompt)

    def test_history_projects_promptless_job_for_older_clients(self) -> None:
        path = agent_server.events_path(self.session_id)
        stored = self.event(1, "job_created", job={"id": "job-1", "title": "Data Repeater"})
        path.write_text(json.dumps(stored) + "\n", encoding="utf-8")

        events = agent_server.read_visible_events_page(self.session_id, limit=100, tail=False)[0]

        self.assertEqual(events[0]["job"]["prompt"], "")
        persisted = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("prompt", persisted["job"])

    async def test_append_event_broadcasts_compatible_job_without_persisting_prompt(self) -> None:
        broadcast = AsyncMock()
        with patch.object(agent_server.HUB, "broadcast", new=broadcast), patch.object(
            agent_server,
            "ensure_dirs",
        ):
            event = await agent_server.append_event(self.session_id, "job_created", {
                "job": {"id": "job-1", "title": "Data Repeater"},
                "job_id": "job-1",
            })

        live_event = broadcast.await_args.args[1]
        self.assertEqual(live_event["job"]["prompt"], "")
        self.assertNotIn("prompt", event["job"])
        persisted = json.loads(agent_server.events_path(self.session_id).read_text(encoding="utf-8").splitlines()[-1])
        self.assertNotIn("prompt", persisted["job"])

    def test_all_raw_event_readers_project_legacy_imported_provider_prompts(self) -> None:
        authority = agent_server.cross_chat_provider_authority_block(
            [],
            agent_server.cross_chat_authority_path(
                "run_raw_egress",
                "0123456789abcdef0123456789abcdef",
            ),
            self.session_id,
            {"publish"},
            "blocked",
            compact=True,
        )
        notice = (
            "<task-notification>\n"
            "<task-id>task_raw1</task-id>\n"
            "<tool-use-id>toolu_raw_egress_123</tool-use-id>\n"
            "<status>completed</status>\n"
            "<summary>Provider-only completion</summary>\n"
            "</task-notification>"
        )
        marked_notice = notice.replace("Provider-only", "User-pasted")
        native_prompt = "Native user evidence" + authority
        stored = [
            self.event(
                1,
                "turn_started",
                run_id="import_raw_projection",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                prompt="Imported question" + authority,
            ),
            self.event(
                2,
                "assistant_text",
                run_id="import_raw_projection",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                text="Imported answer",
            ),
            self.event(
                3,
                "turn_started",
                run_id="import_raw_projection",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                prompt=notice,
            ),
            self.event(
                4,
                "assistant_text",
                run_id="import_raw_projection",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                text="Answer after provider-only boundary",
            ),
            self.event(
                5,
                "turn_started",
                run_id="import_raw_projection",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                provider_history_sanitized=True,
                prompt=marked_notice,
            ),
            self.event(
                6,
                "turn_started",
                run_id="native_user",
                backend=agent_server.BACKEND_CLAUDE,
                prompt=native_prompt,
            ),
        ]
        self.write_events(stored)

        direct_authority = agent_server.client_safe_event(stored[0])
        direct_notice = agent_server.client_safe_event(stored[2])
        self.assertEqual(direct_authority["prompt"], "Imported question")
        self.assertEqual(direct_notice["prompt"], "")
        self.assertNotIn(
            agent_server.TIMELINE_IMPORTED_PROMPT_HIDDEN_FIELD,
            direct_notice,
        )

        pages = (
            agent_server.read_events(self.session_id, limit=20),
            agent_server.read_client_events_page(self.session_id, limit=20)[0],
            agent_server.read_visible_events_page(self.session_id, limit=20)[0],
            agent_server.read_visible_events_after_page(
                self.session_id,
                after=0,
                limit=20,
            )[0],
        )
        for page in pages:
            with self.subTest(reader=len(page)):
                by_seq = {event["seq"]: event for event in page}
                self.assertEqual(by_seq[1]["prompt"], "Imported question")
                self.assertEqual(by_seq[3]["prompt"], "")
                self.assertEqual(by_seq[4]["text"], "Answer after provider-only boundary")
                self.assertEqual(by_seq[5]["prompt"], marked_notice)
                self.assertEqual(by_seq[6]["prompt"], native_prompt)
                self.assertNotIn("AgentsDock provider authority", by_seq[1]["prompt"])
                self.assertNotIn(
                    agent_server.TIMELINE_IMPORTED_PROMPT_HIDDEN_FIELD,
                    by_seq[3],
                )

        head_at_empty_boundary = agent_server.read_client_events_page(
            self.session_id,
            after=2,
            limit=1,
        )
        tail_at_empty_boundary = agent_server.read_client_events_page(
            self.session_id,
            before=4,
            limit=1,
            tail=True,
        )
        self.assertEqual(
            [(event["seq"], event.get("prompt")) for event in head_at_empty_boundary[0]],
            [(3, "")],
        )
        self.assertEqual(head_at_empty_boundary[2:], (4, 0, 3))
        self.assertEqual(
            [(event["seq"], event.get("prompt")) for event in tail_at_empty_boundary[0]],
            [(3, "")],
        )
        self.assertEqual(tail_at_empty_boundary[2:], (3, 2, 0))

    def test_catchup_keeps_empty_provider_boundary_and_advances_cursor(self) -> None:
        notice = (
            "<task-notification>\n"
            "<task-id>task_ws1</task-id>\n"
            "<tool-use-id>toolu_ws_egress_123</tool-use-id>\n"
            "<output-file>/tmp/ws-result.json</output-file>\n"
            "<status>completed</status>\n"
            "<summary><result>done</result><usage>1</usage></summary>\n"
            "</task-notification>"
        )
        self.write_events([
            self.event(
                1,
                "turn_started",
                run_id="import_ws_projection",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                prompt=notice,
            ),
            self.event(
                2,
                "assistant_text",
                run_id="import_ws_projection",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                text="Answer remains routed after the empty boundary",
            ),
        ])

        first, continuation, exhausted = agent_server.read_event_catchup_batch(
            self.session_id,
            after=0,
            through=2,
            limit=1,
        )
        self.assertFalse(exhausted)
        self.assertEqual([event["seq"] for event in first], [1])
        self.assertEqual(first[0]["prompt"], "")
        self.assertEqual(continuation[4], 1)

        second, continuation, exhausted = agent_server.read_event_catchup_batch(
            self.session_id,
            after=1,
            through=2,
            offset=continuation,
            limit=1,
        )
        self.assertTrue(exhausted)
        self.assertEqual([event["seq"] for event in second], [2])
        self.assertEqual(
            second[0]["text"],
            "Answer remains routed after the empty boundary",
        )
        self.assertEqual(continuation[4], 2)

    async def test_live_broadcast_projects_legacy_imported_provider_prompt(self) -> None:
        notice = (
            "<task-notification>\n"
            "<task-id>task_live</task-id>\n"
            "<tool-use-id>toolu_live_egress_123</tool-use-id>\n"
            "<status>completed</status>\n"
            "<summary>Provider-only completion</summary>\n"
            "</task-notification>"
        )
        broadcast = AsyncMock()
        with patch.object(agent_server.HUB, "broadcast", new=broadcast):
            stored = await agent_server.append_event(
                self.session_id,
                "turn_started",
                {
                    "run_id": "import_live_projection",
                    "backend": agent_server.BACKEND_CLAUDE,
                    "imported": True,
                    "prompt": notice,
                },
            )

        self.assertEqual(stored["prompt"], notice)
        projected = broadcast.await_args.args[1]
        self.assertEqual(projected["prompt"], "")
        self.assertNotIn(
            agent_server.TIMELINE_IMPORTED_PROMPT_HIDDEN_FIELD,
            projected,
        )

    def test_compact_filter_preserves_conversation_system_job_and_file_events(self) -> None:
        default_page = agent_server.read_visible_events_page(
            self.session_id,
            limit=100,
            tail=False,
        )
        compact_page = agent_server.read_visible_events_page(
            self.session_id,
            limit=100,
            tail=False,
            compact=True,
        )

        default_types = [event["type"] for event in default_page[0]]
        self.assertNotIn("raw_event", default_types)
        self.assertIn("reasoning_summary", default_types)
        self.assertIn("tool_started", default_types)
        self.assertIn("code_diff", default_types)

        compact_types = [event["type"] for event in compact_page[0]]
        self.assertEqual(compact_types, [
            "turn_started",
            "assistant_text",
            "artifact_created",
            "job_started",
            "error",
            "turn_finished",
            "file_uploaded",
            "handoff_digest_received",
            "turn_stopped",
            "job_finished",
            "queue_snapshot",
        ])
        self.assertEqual(compact_page[1:], (22, 11, 0, 0))

    def test_compact_before_and_after_pages_count_only_compact_events(self) -> None:
        before_page = agent_server.read_visible_events_page(
            self.session_id,
            before=18,
            limit=3,
            tail=True,
            compact=True,
        )
        self.assertEqual([event["seq"] for event in before_page[0]], [12, 14, 16])
        self.assertEqual(before_page[1:], (22, 8, 5, 0))

        after_page = agent_server.read_visible_events_after_page(
            self.session_id,
            after=10,
            limit=3,
            compact=True,
        )
        self.assertEqual([event["seq"] for event in after_page[0]], [12, 14, 16])
        self.assertEqual(after_page[1:], (22, 6, 0, 3))

    def test_empty_delta_skips_fork_scan_and_preserves_rollback_sequence(self) -> None:
        with patch.object(agent_server, "fork_internal_run_ids") as fork_scan:
            for after in (22, 30):
                with self.subTest(after=after):
                    self.assertEqual(
                        agent_server.read_visible_events_after_page(self.session_id, after=after),
                        ([], 22, 0, 0, 0),
                    )
            fork_scan.assert_not_called()

    def test_ordinary_delta_and_visible_catchup_skip_fork_scan(self) -> None:
        with patch.object(agent_server, "fork_internal_run_ids") as fork_scan:
            delta = agent_server.read_visible_events_after_page(self.session_id, after=18)
            catchup, continuation, exhausted = agent_server.read_event_catchup_batch(
                self.session_id, after=18, through=22, visible=True,
            )
            fork_scan.assert_not_called()
        self.assertEqual([event["seq"] for event in delta[0]], [19, 20, 21, 22])
        self.assertEqual(delta[1:], (22, 4, 0, 0))
        self.assertEqual([event["seq"] for event in catchup], [19, 20, 21, 22])
        self.assertEqual(continuation[4], 22)
        self.assertTrue(exhausted)

    def test_legacy_fork_digest_runs_do_not_count_as_visible_page_events(self) -> None:
        path = agent_server.events_path(self.session_id)
        events = [
            self.event(1, "turn_started", run_id="digest-run", purpose="handoff_digest", forked=True, prompt="Generate digest"),
            self.event(2, "reasoning_summary", run_id="digest-run", forked=True, text="Private digest reasoning"),
            self.event(3, "assistant_text", run_id="digest-run", forked=True, text="Private digest body"),
            self.event(4, "turn_started", run_id="normal-run", forked=True, prompt="Retained question"),
            self.event(5, "assistant_text", run_id="normal-run", forked=True, text="Retained answer"),
        ]
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        agent_server.FORK_INTERNAL_RUN_CACHE.clear()

        page = agent_server.read_visible_events_page(self.session_id, limit=100, tail=False)
        after_page = agent_server.read_visible_events_after_page(self.session_id, after=1, limit=100)
        catchup, continuation, exhausted = agent_server.read_event_catchup_batch(
            self.session_id, after=1, through=5, visible=True,
        )
        generic = agent_server.read_events(self.session_id, limit=100, visible=True)

        self.assertEqual([event["seq"] for event in page[0]], [4, 5])
        self.assertEqual(page[1:], (5, 2, 0, 0))
        self.assertEqual([event["seq"] for event in after_page[0]], [4, 5])
        self.assertEqual(after_page[1:], (5, 2, 0, 0))
        self.assertEqual([event["seq"] for event in catchup], [4, 5])
        self.assertEqual(continuation[4], 5)
        self.assertTrue(exhausted)
        self.assertEqual([event["seq"] for event in generic], [4, 5])

    def test_semantic_page_counts_a_recurring_job_once_and_bounds_its_history(self) -> None:
        events = [
            self.event(1, "turn_started", run_id="human-old", prompt="Old question"),
            self.event(2, "turn_finished", run_id="human-old", result_text="Old answer"),
            self.event(3, "job_created", job_id="job-1", job={
                "id": "job-1", "title": "Capacity monitor", "run_count": 0,
            }),
        ]
        seq = 3
        expected_job_events = 1
        for run_number in range(1, 13):
            run_id = f"job-run-{run_number}"
            common = {
                "run_id": run_id,
                "purpose": "scheduled_job",
                "job_id": "job-1",
                "job_title": "Capacity monitor",
            }
            seq += 1
            events.append(self.event(seq, "turn_started", prompt="Check capacity", **common))
            seq += 1
            events.append(self.event(seq, "reasoning_summary", text="Checking capacity", **common))
            seq += 1
            events.append(self.event(seq, "assistant_text", text=f"Status {run_number}", **common))
            if run_number == 12:
                seq += 1
                events.append(self.event(seq, "artifact_created", artifact={
                    "id": "latest-report", "filename": "latest.txt",
                }, **common))
                seq += 1
                events.append(self.event(seq, "code_diff", diff_files=[{
                    "path": "status.py", "additions": 1, "deletions": 0,
                }], **common))
                expected_job_events += 2
            seq += 1
            events.append(self.event(seq, "turn_finished", result_text=f"Status {run_number}", **common))
            expected_job_events += 4
        seq += 1
        events.append(self.event(seq, "turn_started", run_id="human-new", prompt="Latest question"))
        seq += 1
        events.append(self.event(seq, "turn_finished", run_id="human-new", result_text="Latest answer"))
        self.write_events(events)

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=2,
            tail=True,
        )

        self.assertEqual(page["semantic_total"], 3)
        self.assertEqual(page["semantic_item_count"], 2)
        self.assertEqual(page["semantic_omitted_before"], 1)
        summaries = [event for event in page["events"] if event["type"] == "job_summary"]
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertEqual(summary["job_id"], "job-1")
        self.assertEqual(summary["job_run_count"], 12)
        self.assertEqual(summary["job_event_count"], expected_job_events)
        self.assertTrue(summary["job_history_truncated"])
        self.assertEqual(page["next_semantic_before"], summary["seq"])
        self.assertEqual(summary["job_start_seq"], 3)
        self.assertEqual(summary["job_end_seq"], seq - 2)
        self.assertEqual(summary["job_timeline_group_id"], "job:job-1")

        representative_runs = {
            event["run_id"]
            for event in page["events"]
            if event["type"] == "turn_finished" and str(event.get("run_id") or "").startswith("job-run-")
        }
        self.assertEqual(representative_runs, {f"job-run-{number}" for number in range(6, 13)})
        self.assertIn("artifact_created", [event["type"] for event in page["events"]])
        self.assertIn("code_diff", [event["type"] for event in page["events"]])
        self.assertIn("human-new", [event.get("run_id") for event in page["events"]])
        self.assertNotIn("human-old", [event.get("run_id") for event in page["events"]])

        older = agent_server.read_semantic_timeline_page(
            self.session_id,
            semantic_before=page["next_semantic_before"],
            limit=2,
            tail=True,
        )
        self.assertEqual(older["semantic_item_count"], 1)
        self.assertEqual(older["semantic_omitted_before"], 0)
        self.assertEqual({event.get("run_id") for event in older["events"]}, {"human-old"})
        self.assertFalse(any(event["type"] == "job_summary" for event in older["events"]))

    def test_semantic_page_preserves_all_turn_artifacts_before_optional_trace_details(self) -> None:
        run_id = "artifact-heavy-run"
        events = [
            self.event(1, "turn_started", run_id=run_id, prompt="Render every example"),
        ]
        for seq in range(2, 7):
            events.append(self.event(
                seq,
                "artifact_created",
                run_id=run_id,
                artifact={
                    "id": f"video-{seq}",
                    "filename": f"example-{seq}.mp4",
                    "content_type": "video/mp4",
                },
            ))
        events.extend([
            self.event(7, "file_uploaded", run_id=run_id, file={
                "id": "uploaded-source",
                "filename": "source.json",
                "content_type": "application/json",
            }),
            self.event(8, "code_diff", run_id=run_id, diff_files=[{
                "path": "render.py",
                "additions": 2,
                "deletions": 1,
            }]),
            self.event(9, "tool_started", run_id=run_id),
            self.event(10, "reasoning_summary", run_id=run_id, text="Finalizing media"),
            self.event(11, "assistant_text", run_id=run_id, text="All videos are ready."),
            self.event(12, "turn_finished", run_id=run_id, result_text="All videos are ready."),
        ])
        self.write_events(events)

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )

        artifact_events = [
            event for event in page["events"]
            if event["type"] == "artifact_created"
        ]
        self.assertEqual(
            [(event["artifact"]["id"], event["seq"]) for event in artifact_events],
            [(f"video-{seq}", seq) for seq in range(2, 7)],
        )
        self.assertIn("file_uploaded", [event["type"] for event in page["events"]])
        self.assertIn("code_diff", [event["type"] for event in page["events"]])
        self.assertIn("turn_started", [event["type"] for event in page["events"]])
        self.assertIn("turn_finished", [event["type"] for event in page["events"]])
        self.assertGreater(
            len(page["events"]),
            agent_server.SEMANTIC_TIMELINE_EVENT_BUDGET_PER_ITEM,
        )
        self.assertNotIn("tool_started", [event["type"] for event in page["events"]])
        self.assertEqual(
            [
                (event["seq"], event["type"])
                for event in page["events"]
                if event["type"] in {"reasoning_summary", "tool_started", "tool_finished"}
            ],
            [(10, "reasoning_summary")],
        )

    def test_semantic_media_overflow_is_bounded_but_preserves_thirteen_videos(self) -> None:
        for artifact_count in (13, 80):
            with self.subTest(artifact_count=artifact_count):
                run_id = f"media-run-{artifact_count}"
                events = [
                    self.event(
                        1,
                        "turn_started",
                        run_id=run_id,
                        prompt="Render examples",
                    ),
                ]
                for seq in range(2, artifact_count + 2):
                    events.append(self.event(
                        seq,
                        "artifact_created",
                        run_id=run_id,
                        artifact={
                            "id": f"video-{seq}",
                            "filename": f"example-{seq}.mp4",
                            "content_type": "video/mp4",
                        },
                    ))
                events.append(self.event(
                    artifact_count + 2,
                    "turn_finished",
                    run_id=run_id,
                    result_text="Done",
                ))
                self.write_events(events)

                page = agent_server.read_semantic_timeline_page(
                    self.session_id,
                    limit=1,
                    tail=True,
                )
                artifacts = [
                    event
                    for event in page["events"]
                    if event["type"] == "artifact_created"
                ]

                self.assertEqual(
                    len(artifacts),
                    min(
                        artifact_count,
                        agent_server.SEMANTIC_TIMELINE_ESSENTIAL_LIMIT_PER_ITEM,
                    ),
                )
                if artifact_count == 13:
                    self.assertEqual(
                        {event["artifact"]["id"] for event in artifacts},
                        {f"video-{seq}" for seq in range(2, 15)},
                    )
                self.assertLessEqual(
                    len(page["events"]),
                    agent_server.SEMANTIC_TIMELINE_EVENT_BUDGET_PER_ITEM
                    + agent_server.SEMANTIC_TIMELINE_ESSENTIAL_LIMIT_PER_ITEM,
                )

    def test_semantic_media_page_cap_is_fair_across_multiple_turns(self) -> None:
        events: list[dict[str, object]] = []
        seq = 0
        run_ids = [f"media-run-{index}" for index in range(5)]
        for run_id in run_ids:
            seq += 1
            events.append(self.event(
                seq,
                "turn_started",
                run_id=run_id,
                prompt="Render examples",
            ))
            for artifact_index in range(40):
                seq += 1
                events.append(self.event(
                    seq,
                    "artifact_created",
                    run_id=run_id,
                    artifact={
                        "id": f"{run_id}-video-{artifact_index}",
                        "filename": f"{artifact_index}.mp4",
                        "content_type": "video/mp4",
                    },
                ))
            seq += 1
            events.append(self.event(
                seq,
                "turn_finished",
                run_id=run_id,
                result_text="Done",
            ))
        self.write_events(events)

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=5,
            tail=True,
        )
        counts = {
            run_id: sum(
                event["type"] == "artifact_created"
                and event.get("run_id") == run_id
                for event in page["events"]
            )
            for run_id in run_ids
        }
        base_budget = (
            len(run_ids)
            * agent_server.SEMANTIC_TIMELINE_EVENT_BUDGET_PER_ITEM
        )

        self.assertTrue(all(count > 0 for count in counts.values()))
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)
        self.assertTrue(all(
            count <= agent_server.SEMANTIC_TIMELINE_ESSENTIAL_LIMIT_PER_ITEM
            for count in counts.values()
        ))
        self.assertLessEqual(
            len(page["events"]),
            base_budget
            + agent_server.SEMANTIC_TIMELINE_ESSENTIAL_PAGE_OVERFLOW_LIMIT,
        )

    def test_emergency_alerts_remain_exact_semantic_landmarks_inside_turns_and_jobs(self) -> None:
        events = [
            self.event(1, "turn_started", run_id="chat-run", prompt="Watch production"),
            self.event(
                2,
                "emergency_alert_raised",
                run_id="chat-run",
                emergency_alert_id="emergency_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                message="Chat run needs acknowledgement.",
            ),
            self.event(3, "turn_finished", run_id="chat-run", result_text="Paused."),
            self.event(4, "job_started", run_id="job-run", job_id="job-1", job_title="Watchdog"),
            self.event(
                5,
                "emergency_alert_raised",
                run_id="job-run",
                purpose="scheduled_job",
                job_id="job-1",
                emergency_alert_id="emergency_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                message="Scheduled run needs acknowledgement.",
            ),
            self.event(6, "job_finished", run_id="job-run", job_id="job-1", job_title="Watchdog"),
        ]
        self.write_events(events)

        index = agent_server.build_timeline_index(self.session_id)
        emergency_landmarks = [
            landmark
            for landmark in index["landmarks"]
            if landmark["title"] == "Emergency Alert Raised"
        ]
        self.assertEqual(
            [(landmark["key"], landmark["start_seq"]) for landmark in emergency_landmarks],
            [("event:event-2", 2), ("event:event-5", 5)],
        )

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=False,
        )
        self.assertEqual(
            [
                event["emergency_alert_id"]
                for event in page["events"]
                if event["type"] == "emergency_alert_raised"
            ],
            [
                "emergency_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "emergency_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            ],
        )

    def test_provider_resets_survive_bounded_history_reload_and_pagination(self) -> None:
        for context in ("chat", "scheduled", "digest"):
            with self.subTest(context=context):
                metadata = {"run_id": "opencode-reset-run", "backend": "opencode"}
                if context == "scheduled":
                    metadata.update(job_id="reset-job", purpose="scheduled_job")
                elif context == "digest":
                    metadata.update(
                        digest_job_id="reset-digest", purpose="handoff_digest",
                        source_session_id=self.session_id, target_session_id="target-chat",
                    )
                reset = self.event(
                    2, "provider_session_reset", **metadata,
                    previous_provider_session_id="ses_before_reset",
                    message="The interrupted provider context was quarantined.",
                )
                events = [
                    self.event(1, "turn_started", **metadata), reset,
                    *[self.event(seq, "tool_finished", **metadata, tool={"name": "read"})
                      for seq in range(3, 27)],
                    self.event(27, "turn_finished", **metadata, result_text="Completed after reset"),
                ]
                self.write_events(events)
                index = agent_server.build_timeline_index(self.session_id)
                landmark = next(item for item in index["landmarks"] if item["key"] == "event:event-2")
                self.assertEqual(landmark["kind"], "system")
                self.assertEqual(landmark["title"], "Provider Context Reset")
                self.assertEqual(landmark["start_seq"], 2)
                for clear_cache in (False, True):
                    if clear_cache:
                        agent_server.TIMELINE_INDEX_CACHE.clear()
                    page = agent_server.read_semantic_timeline_page(
                        self.session_id, after=1, semantic_before=3, limit=1, tail=False,
                    )
                    self.assertEqual(page["semantic_item_count"], 1)
                    self.assertEqual(page["events"], [reset])
                    safe = agent_server.client_safe_event(page["events"][0])
                    self.assertEqual(safe["backend"], "opencode")
                    self.assertEqual(safe["previous_provider_session_id"], "ses_before_reset")
                    self.assertEqual(safe["message"], reset["message"])

    def test_provider_reset_rebuilds_pre_reset_projection_cache(self) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="reset-cache-run", backend="opencode"),
            self.event(2, "provider_session_reset", run_id="reset-cache-run", backend="opencode",
                       previous_provider_session_id="ses_before_reset", message="Provider context reset"),
            self.event(3, "turn_finished", run_id="reset-cache-run", backend="opencode"),
        ])
        agent_server.build_timeline_index(self.session_id)
        cached = agent_server.timeline_index_cached_entry(self.session_id)
        self.assertIsNotNone(cached)
        cached["projection_version"] = 6
        cached["payload"] = {"landmarks": [{"key": "old-reset-hidden-sentinel"}]}
        rebuilt = agent_server.build_timeline_index(self.session_id)
        self.assertNotIn("old-reset-hidden-sentinel", json.dumps(rebuilt))
        self.assertIn("event:event-2", [item["key"] for item in rebuilt["landmarks"]])

    def test_semantic_cursor_keeps_interleaved_job_segments_chronological(self) -> None:
        events: list[dict[str, object]] = []
        seq = 0
        for job_id, run_id in (
            ("job-1", "job-1-run-1"),
            ("job-2", "job-2-run-1"),
            ("job-1", "job-1-run-2"),
        ):
            common = {
                "run_id": run_id,
                "purpose": "scheduled_job",
                "job_id": job_id,
                "job_title": job_id,
            }
            seq += 1
            events.append(self.event(seq, "turn_started", prompt="Poll", **common))
            seq += 1
            events.append(self.event(seq, "turn_finished", result_text=run_id, **common))
        self.write_events(events)

        latest = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
        latest_summary = next(event for event in latest["events"] if event["type"] == "job_summary")
        self.assertEqual(latest["semantic_total"], 3)
        self.assertEqual(latest_summary["job_id"], "job-1")
        self.assertEqual(latest_summary["job_run_count"], 1)
        self.assertEqual(
            latest_summary["job_timeline_group_id"],
            "job:job-1:segment:5",
        )
        self.assertTrue(all(
            event.get("job_timeline_group_id")
            == latest_summary["job_timeline_group_id"]
            for event in latest["events"]
            if event.get("purpose") == "scheduled_job"
        ))

        older = agent_server.read_semantic_timeline_page(
            self.session_id,
            semantic_before=latest["next_semantic_before"],
            limit=1,
            tail=True,
        )
        older_summary = next(event for event in older["events"] if event["type"] == "job_summary")
        self.assertEqual(older_summary["job_id"], "job-2")
        self.assertFalse(any(event.get("job_id") == "job-1" for event in older["events"]))

        oldest = agent_server.read_semantic_timeline_page(
            self.session_id,
            semantic_before=older["next_semantic_before"],
            limit=1,
            tail=True,
        )
        oldest_summary = next(
            event for event in oldest["events"] if event["type"] == "job_summary"
        )
        self.assertEqual(oldest_summary["job_id"], "job-1")
        self.assertEqual(oldest_summary["job_timeline_group_id"], "job:job-1")

    def test_reused_job_run_id_still_respects_an_intervening_chat_boundary(self) -> None:
        common = {
            "run_id": "reused-run",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Monitor",
        }
        self.write_events([
            self.event(1, "turn_started", prompt="First poll", **common),
            self.event(2, "turn_finished", result_text="First result", **common),
            self.event(3, "turn_started", run_id="human", prompt="Question"),
            self.event(4, "turn_finished", run_id="human", result_text="Answer"),
            self.event(5, "turn_started", prompt="Second poll", **common),
            self.event(6, "turn_finished", result_text="Second result", **common),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=True,
        )
        summaries = [
            event for event in page["events"] if event["type"] == "job_summary"
        ]

        self.assertEqual(page["semantic_total"], 3)
        self.assertEqual(
            [summary["job_timeline_group_id"] for summary in summaries],
            ["job:job-1", "job:job-1:segment:5"],
        )
        self.assertEqual(
            [summary.get("result_text") for summary in summaries],
            ["First result", "Second result"],
        )

    def test_provisional_job_start_keeps_its_segment_when_run_id_is_reused(self) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="reused-run", prompt="First poll"),
            self.event(2, "job_ran", run_id="reused-run", job_id="job-1"),
            self.event(
                3,
                "turn_finished",
                run_id="reused-run",
                job_id="job-1",
                result_text="First result",
            ),
            self.event(4, "turn_started", run_id="human", prompt="Question"),
            self.event(5, "turn_finished", run_id="human", result_text="Answer"),
            self.event(6, "turn_started", run_id="reused-run", prompt="Second poll"),
            self.event(7, "job_ran", run_id="reused-run", job_id="job-1"),
            self.event(
                8,
                "turn_finished",
                run_id="reused-run",
                job_id="job-1",
                result_text="Second result",
            ),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=True,
        )
        summaries = [
            event for event in page["events"] if event["type"] == "job_summary"
        ]

        self.assertEqual(page["semantic_total"], 3)
        self.assertEqual(
            [summary["job_timeline_group_id"] for summary in summaries],
            ["job:job-1", "job:job-1:segment:6"],
        )
        self.assertEqual(
            [summary["job_run_count"] for summary in summaries],
            [1, 1],
        )
        self.assertEqual(
            [summary.get("result_text") for summary in summaries],
            ["First result", "Second result"],
        )

    def test_recycled_run_late_completion_stays_with_its_occurrence_segment(self) -> None:
        common = {
            "run_id": "reused-run",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Monitor",
        }
        first = {**common, "job_scheduled_run_at": 1_700_000_000.0}
        second = {**common, "job_scheduled_run_at": 1_700_000_060.0}
        self.write_events([
            self.event(1, "turn_started", prompt="First poll", **first),
            self.event(2, "turn_started", run_id="human", prompt="Question"),
            self.event(3, "turn_finished", run_id="human", result_text="Answer"),
            self.event(4, "turn_started", prompt="Second poll", **second),
        ])

        # Seed the append-only cache while both recycled-ID attempts are live.
        agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=True,
        )
        path = agent_server.events_path(self.session_id)
        with path.open("a", encoding="utf-8") as destination:
            destination.write("".join(json.dumps(event) + "\n" for event in [
                self.event(5, "assistant_text", text="First late output", **first),
                self.event(6, "turn_finished", result_text="First late result", **first),
                self.event(7, "turn_finished", result_text="Second result", **second),
            ]))

        latest = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )
        latest_summary = next(
            event for event in latest["events"] if event["type"] == "job_summary"
        )
        self.assertEqual(
            latest_summary["job_timeline_group_id"],
            "job:job-1:segment:4",
        )
        self.assertEqual(latest_summary.get("result_text"), "Second result")
        self.assertEqual([
            event.get("result_text")
            for event in latest["events"]
            if event["type"] == "turn_finished"
        ], ["Second result"])

        middle = agent_server.read_semantic_timeline_page(
            self.session_id,
            semantic_before=latest["next_semantic_before"],
            limit=1,
            tail=True,
        )
        oldest = agent_server.read_semantic_timeline_page(
            self.session_id,
            semantic_before=middle["next_semantic_before"],
            limit=1,
            tail=True,
        )
        oldest_summary = next(
            event for event in oldest["events"] if event["type"] == "job_summary"
        )
        self.assertEqual(oldest_summary["job_timeline_group_id"], "job:job-1")
        self.assertEqual(oldest_summary.get("result_text"), "First late result")
        self.assertEqual([
            event.get("result_text")
            for event in oldest["events"]
            if event["type"] == "turn_finished"
        ], ["First late result"])

        first_history = agent_server.read_scheduled_job_runs(
            self.session_id,
            "job-1",
            timeline_group_id="job:job-1",
        )
        second_history = agent_server.read_scheduled_job_runs(
            self.session_id,
            "job-1",
            timeline_group_id="job:job-1:segment:4",
        )
        self.assertEqual(first_history["total"], 1)
        self.assertEqual(second_history["total"], 1)
        self.assertEqual(first_history["runs"][0].get("result_text"), "First late result")
        self.assertEqual(second_history["runs"][0].get("result_text"), "Second result")

        incremental_cards = [
            (
                event["job_timeline_group_id"],
                event.get("result_text"),
                event["job_run_count"],
            )
            for event in agent_server.read_semantic_timeline_page(
                self.session_id,
                limit=10,
                tail=True,
            )["events"]
            if event["type"] == "job_summary"
        ]
        agent_server.TIMELINE_INDEX_CACHE.pop(self.session_id, None)
        rebuilt_cards = [
            (
                event["job_timeline_group_id"],
                event.get("result_text"),
                event["job_run_count"],
            )
            for event in agent_server.read_semantic_timeline_page(
                self.session_id,
                limit=10,
                tail=True,
            )["events"]
            if event["type"] == "job_summary"
        ]
        self.assertEqual(rebuilt_cards, incremental_cards)
        self.assertEqual(
            rebuilt_cards,
            [
                ("job:job-1", "First late result", 1),
                ("job:job-1:segment:4", "Second result", 1),
            ],
        )

    def test_consecutive_recycled_run_id_counts_and_retains_each_attempt(self) -> None:
        common = {
            "run_id": "reused-run",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Monitor",
        }
        self.write_events([
            self.event(1, "turn_started", prompt="First poll", **common),
            self.event(2, "turn_finished", result_text="First result", **common),
            self.event(3, "turn_started", prompt="Second poll", **common),
            self.event(4, "turn_finished", result_text="Second result", **common),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=True,
        )
        summary = next(
            event for event in page["events"] if event["type"] == "job_summary"
        )
        history = agent_server.read_scheduled_job_runs(
            self.session_id,
            "job-1",
            timeline_group_id="job:job-1",
        )
        representative_results = [
            event.get("result_text")
            for event in page["events"]
            if event["type"] == "turn_finished"
        ]

        self.assertEqual(summary["job_run_count"], history["total"])
        self.assertEqual(summary["job_run_count"], 2)
        self.assertEqual(
            representative_results,
            ["First result", "Second result"],
        )

    def test_semantic_job_summary_uses_a_newer_runless_error_as_latest_status(self) -> None:
        common = {
            "run_id": "job-run-1",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Capacity monitor",
        }
        self.write_events([
            self.event(1, "turn_started", prompt="Check capacity", **common),
            self.event(2, "turn_finished", result_text="All good", **common),
            self.event(3, "job_error", job_id="job-1", message="Capacity monitor failed"),
        ])

        page = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
        summary = next(event for event in page["events"] if event["type"] == "job_summary")

        self.assertEqual(page["semantic_total"], 1)
        self.assertEqual(summary["message"], "Capacity monitor failed")
        self.assertEqual(summary["error"], "Capacity monitor failed")
        self.assertTrue(summary["is_error"])
        self.assertNotIn("result_text", summary)
        self.assertIn("job_error", [event["type"] for event in page["events"]])

    def test_semantic_job_summary_preserves_partial_output_and_explicit_status(self) -> None:
        for terminal_type, expected_status in (
            ("turn_stopped", "stopped"),
            ("job_error", "failed"),
        ):
            with self.subTest(terminal_type=terminal_type):
                common = {
                    "run_id": f"{expected_status}-run",
                    "purpose": "scheduled_job",
                    "job_id": "job-1",
                    "job_title": "Capacity monitor",
                }
                terminal_fields = (
                    {"message": "Provider failed"}
                    if terminal_type == "job_error"
                    else {}
                )
                self.write_events([
                    self.event(1, "turn_started", prompt="Check", **common),
                    self.event(
                        2,
                        "assistant_text",
                        text="Useful partial output",
                        **common,
                    ),
                    self.event(3, terminal_type, **terminal_fields, **common),
                ])

                page = agent_server.read_semantic_timeline_page(
                    self.session_id,
                    limit=1,
                    tail=True,
                )
                summary = next(
                    event
                    for event in page["events"]
                    if event["type"] == "job_summary"
                )

                self.assertEqual(summary["text"], "Useful partial output")
                self.assertEqual(summary["job_latest_run_id"], common["run_id"])
                self.assertEqual(summary["job_latest_status_run_id"], common["run_id"])
                self.assertEqual(summary["job_latest_status"], expected_status)
                self.assertEqual(summary["job_latest_status_type"], terminal_type)
                self.assertEqual(summary["job_latest_status_seq"], 3)
                self.assertEqual(summary["job_status"], expected_status)
                self.assertEqual(summary["job_status_run_id"], common["run_id"])
                self.assertEqual(summary["job_status_type"], terminal_type)
                self.assertEqual(summary["job_status_seq"], 3)
                if expected_status == "stopped":
                    self.assertTrue(summary["stopped"])
                else:
                    self.assertTrue(summary["is_error"])
                    self.assertEqual(summary["message"], "Provider failed")

    def test_native_steer_preserves_interrupted_job_trace_and_stopped_status(self) -> None:
        scheduled = {
            "run_id": "job-run",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Status check",
        }
        self.write_events([
            self.event(1, "turn_started", prompt="Check status", **scheduled),
            self.event(
                2,
                "reasoning_summary",
                phase="commentary",
                text="Checking the current status.",
                **scheduled,
            ),
            self.event(3, "tool_started", tool={"name": "exec"}, **scheduled),
            self.event(
                4,
                "turn_stopped",
                native_steer=True,
                superseded_by_run_id="user-run",
                **scheduled,
            ),
            self.event(
                5,
                "turn_started",
                run_id="user-run",
                native_steer=True,
                steer_interrupted_run_id="job-run",
                prompt="New user request",
            ),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=2,
            tail=True,
        )
        summary = next(
            event for event in page["events"] if event["type"] == "job_summary"
        )

        self.assertEqual(summary["job_latest_status"], "stopped")
        self.assertEqual(summary["job_latest_status_type"], "turn_stopped")
        self.assertTrue(summary["stopped"])
        self.assertTrue(any(
            event["type"] == "turn_stopped"
            and event.get("run_id") == "job-run"
            for event in page["events"]
        ))
        self.assertTrue(any(
            event["type"] == "reasoning_summary"
            and event.get("run_id") == "job-run"
            for event in page["events"]
        ))
        trace = agent_server.read_indexed_run_trace(
            self.session_id,
            "job-run",
            anchor_seq=4,
        )
        self.assertEqual(
            [event["type"] for event in trace["events"]],
            ["reasoning_summary", "tool_started"],
        )

    def test_native_steer_stop_uses_legacy_run_to_job_mapping(self) -> None:
        self.write_events([
            self.event(
                1,
                "turn_started",
                run_id="legacy-job-run",
                prompt="Check status",
            ),
            self.event(
                2,
                "job_ran",
                run_id="legacy-job-run",
                job_id="job-1",
                job_title="Status check",
            ),
            self.event(
                3,
                "reasoning_summary",
                run_id="legacy-job-run",
                text="Checking status.",
            ),
            self.event(
                4,
                "turn_stopped",
                run_id="legacy-job-run",
                native_steer=True,
                superseded_by_run_id="user-run",
            ),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )
        summary = next(
            event for event in page["events"] if event["type"] == "job_summary"
        )

        self.assertEqual(summary["job_id"], "job-1")
        self.assertEqual(summary["job_latest_status"], "stopped")
        self.assertTrue(any(
            event["type"] == "turn_stopped"
            and event.get("run_id") == "legacy-job-run"
            for event in page["events"]
        ))

    def test_semantic_job_summary_uses_partial_output_from_the_latest_run(self) -> None:
        first = {
            "run_id": "completed-run",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Capacity monitor",
        }
        latest = {
            "run_id": "stopped-run",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Capacity monitor",
        }
        self.write_events([
            self.event(1, "turn_started", prompt="Check", **first),
            self.event(2, "turn_finished", result_text="Old completed output", **first),
            self.event(3, "turn_started", prompt="Check", **latest),
            self.event(4, "assistant_text", text="Latest partial output", **latest),
            self.event(5, "turn_stopped", **latest),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )
        summary = next(
            event for event in page["events"] if event["type"] == "job_summary"
        )

        self.assertEqual(summary["text"], "Latest partial output")
        self.assertNotIn("result_text", summary)
        self.assertEqual(summary["job_latest_run_id"], "stopped-run")
        self.assertEqual(summary["job_latest_status"], "stopped")

    def test_semantic_job_summary_uses_a_newer_runless_defer_as_latest_status(self) -> None:
        common = {
            "run_id": "job-run-1",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Capacity monitor",
        }
        self.write_events([
            self.event(1, "turn_started", prompt="Check capacity", **common),
            self.event(2, "turn_finished", result_text="All good", **common),
            self.event(3, "job_deferred", job_id="job-1", message="Capacity monitor deferred"),
        ])

        page = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
        summary = next(event for event in page["events"] if event["type"] == "job_summary")

        self.assertEqual(page["semantic_total"], 1)
        self.assertEqual(summary["message"], "Capacity monitor deferred")
        self.assertNotIn("result_text", summary)
        self.assertIn("job_deferred", [event["type"] for event in page["events"]])

    def test_semantic_job_summary_retains_latest_result_after_marker_only_stopped_run(self) -> None:
        first_run = {
            "run_id": "job-run-170",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Capacity monitor",
        }
        latest_run = {
            "run_id": "job-run-171",
            "purpose": "scheduled_job",
            "job_id": "job-1",
            "job_title": "Capacity monitor",
        }
        events = [
            self.event(1, "turn_started", prompt="Check capacity", **first_run),
            self.event(
                2,
                "turn_finished",
                result_text="Latest completed capacity result",
                **first_run,
            ),
        ]
        # Reproduce a busy recurring job whose bounded optional history is
        # dominated by runless deferrals before the next run starts.
        for seq in range(3, 70):
            events.append(self.event(
                seq,
                "job_deferred",
                job_id="job-1",
                job_title="Capacity monitor",
                message="Capacity monitor deferred",
            ))
        events.extend([
            self.event(70, "turn_started", prompt="Check capacity", **latest_run),
            self.event(
                71,
                "job_ran",
                message="Scheduled job ran: Capacity monitor",
                **latest_run,
            ),
            self.event(72, "turn_stopped", **latest_run),
            self.event(73, "turn_finished", result_text="", **latest_run),
            self.event(
                74,
                "job_finished",
                job_id="job-1",
                job_title="Capacity monitor",
            ),
        ])
        self.write_events(events)

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )
        summary = next(event for event in page["events"] if event["type"] == "job_summary")

        self.assertEqual(summary["job_run_count"], 2)
        self.assertEqual(summary["result_text"], "Latest completed capacity result")
        self.assertNotEqual(summary.get("message"), "Scheduled job ran: Capacity monitor")

    def test_semantic_page_retroactively_folds_a_legacy_late_job_link(self) -> None:
        initial_turn = [
            self.event(1, "turn_started", run_id="legacy-job-run", prompt="Legacy poll"),
            self.event(2, "reasoning_summary", run_id="legacy-job-run", text="Checking"),
            self.event(3, "assistant_text", run_id="legacy-job-run", text="Healthy"),
            self.event(4, "turn_finished", run_id="legacy-job-run", result_text="Healthy"),
        ]
        self.write_events(initial_turn)
        before_link = agent_server.build_timeline_index(self.session_id)
        self.assertEqual(len(before_link["landmarks"]), 1)

        late_link = self.event(5, "job_ran", run_id="legacy-job-run", job_id="job-legacy", job={
                "id": "job-legacy", "title": "Legacy monitor", "run_count": 1,
            })
        with agent_server.events_path(self.session_id).open("a", encoding="utf-8") as destination:
            destination.write(json.dumps(late_link) + "\n")

        page = agent_server.read_semantic_timeline_page(self.session_id, limit=10, tail=True)

        self.assertEqual(page["semantic_total"], 1)
        self.assertEqual(page["semantic_item_count"], 1)
        summary = next(event for event in page["events"] if event["type"] == "job_summary")
        self.assertEqual(summary["job_id"], "job-legacy")
        self.assertEqual(summary["job_run_count"], 1)
        self.assertEqual(summary["job_event_count"], 5)
        self.assertEqual(summary["job_start_seq"], 1)
        self.assertEqual(summary["job_end_seq"], 5)
        returned_run_events = [
            event
            for event in page["events"]
            if event.get("run_id") == "legacy-job-run"
        ]
        self.assertTrue(returned_run_events)
        self.assertTrue(all(
            event.get("job_id") == "job-legacy"
            and event.get("purpose") == "scheduled_job"
            for event in returned_run_events
        ))
        self.assertFalse(any(
            event["type"] == "turn_started" and event.get("prompt") == "Legacy poll"
            for event in page["events"]
        ))

    def test_semantic_cursor_uses_the_same_start_anchor_as_rendered_item_order(self) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="long-run", prompt="Long turn"),
            self.event(2, "error", message="Intervening error"),
            self.event(3, "assistant_text", run_id="long-run", text="Recovered"),
            self.event(4, "turn_finished", run_id="long-run", result_text="Recovered"),
            self.event(5, "turn_started", run_id="latest-run", prompt="Latest"),
            self.event(6, "turn_finished", run_id="latest-run", result_text="Done"),
        ])

        latest = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
        self.assertEqual(latest["next_semantic_before"], 5)
        middle = agent_server.read_semantic_timeline_page(
            self.session_id,
            semantic_before=latest["next_semantic_before"],
            limit=1,
            tail=True,
        )
        self.assertEqual(middle["next_semantic_before"], 2)
        self.assertEqual([event["type"] for event in middle["events"]], ["error"])
        oldest = agent_server.read_semantic_timeline_page(
            self.session_id,
            semantic_before=middle["next_semantic_before"],
            limit=1,
            tail=True,
        )
        self.assertEqual({event.get("run_id") for event in oldest["events"]}, {"long-run"})
        self.assertIsNone(oldest["next_semantic_before"])

    def test_semantic_response_is_bounded_and_keeps_every_selected_item_represented(self) -> None:
        events = [
            self.event(1, "turn_started", run_id="large-run", prompt="Large turn"),
        ]
        final_large_seq = agent_server.MAX_EVENT_RESPONSE_LIMIT + 152
        for seq in range(2, final_large_seq):
            events.append(self.event(
                seq,
                "reasoning_summary",
                run_id="large-run",
                text=f"Trace {seq}",
            ))
        events.extend([
            self.event(final_large_seq, "turn_finished", run_id="large-run", result_text="Large done"),
            self.event(final_large_seq + 1, "turn_started", run_id="latest-run", prompt="Latest turn"),
            self.event(final_large_seq + 2, "turn_finished", run_id="latest-run", result_text="Latest done"),
        ])
        self.write_events(events)

        page = agent_server.read_semantic_timeline_page(self.session_id, limit=2, tail=True)

        self.assertEqual(page["semantic_item_count"], 2)
        self.assertLessEqual(len(page["events"]), agent_server.MAX_EVENT_RESPONSE_LIMIT)
        self.assertLessEqual(
            len(page["events"]),
            page["semantic_item_count"]
            * agent_server.SEMANTIC_TIMELINE_EVENT_BUDGET_PER_ITEM,
        )
        represented_runs = {
            str(event.get("run_id") or "")
            for event in page["events"]
        }
        self.assertIn("large-run", represented_runs)
        self.assertIn("latest-run", represented_runs)
        self.assertIn(1, [event["seq"] for event in page["events"]])
        self.assertIn(final_large_seq, [event["seq"] for event in page["events"]])

    def test_semantic_scan_projects_only_events_in_selected_units(self) -> None:
        events = []
        for index in range(100):
            seq = index * 2 + 1
            events.extend([
                self.event(seq, "turn_started", run_id=f"run-{index}", prompt=f"Question {index}"),
                self.event(seq + 1, "turn_finished", run_id=f"run-{index}", result_text=f"Answer {index}"),
            ])
        self.write_events(events)

        original_projection = agent_server.client_safe_event
        with patch.object(
            agent_server,
            "client_safe_event",
            wraps=original_projection,
        ) as projection:
            page = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)

        self.assertEqual(page["semantic_item_count"], 1)
        self.assertEqual(projection.call_count, 2)

    def test_timeline_index_does_not_retain_duplicate_search_payloads(self) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="run-1", prompt="Question"),
            self.event(2, "reasoning_summary", run_id="run-1", text="Private trace"),
            self.event(3, "turn_finished", run_id="run-1", result_text="Answer"),
        ])

        agent_server.build_timeline_index(self.session_id)
        records = agent_server.TIMELINE_INDEX_CACHE[self.session_id]["records"]

        self.assertTrue(records)
        self.assertTrue(all("search_entries" not in record for record in records))
        self.assertTrue(all("_search_values" not in record for record in records))

    def test_semantic_job_summary_id_stays_stable_across_incremental_refresh(self) -> None:
        first_run = [
            self.event(
                1,
                "turn_started",
                run_id="job-run-1",
                purpose="scheduled_job",
                job_id="job-1",
                job_title="Capacity monitor",
                prompt="Check capacity",
            ),
            self.event(
                2,
                "turn_finished",
                run_id="job-run-1",
                purpose="scheduled_job",
                job_id="job-1",
                job_title="Capacity monitor",
                result_text="First result",
            ),
        ]
        self.write_events(first_run)
        first = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
        first_summary = next(event for event in first["events"] if event["type"] == "job_summary")

        path = agent_server.events_path(self.session_id)
        second_run = [
            self.event(
                3,
                "turn_started",
                run_id="job-run-2",
                purpose="scheduled_job",
                job_id="job-1",
                job_title="Capacity monitor",
                prompt="Check capacity",
            ),
            self.event(
                4,
                "turn_finished",
                run_id="job-run-2",
                purpose="scheduled_job",
                job_id="job-1",
                job_title="Capacity monitor",
                result_text="Second result",
            ),
        ]
        with path.open("a", encoding="utf-8") as destination:
            destination.write("".join(json.dumps(event) + "\n" for event in second_run))

        refreshed = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
        summaries = [event for event in refreshed["events"] if event["type"] == "job_summary"]

        self.assertEqual(len(summaries), 1)
        self.assertEqual(first_summary["id"], "job_summary:job-1")
        self.assertEqual(summaries[0]["id"], first_summary["id"])
        self.assertEqual(summaries[0]["seq"], first_summary["seq"])
        self.assertEqual(summaries[0]["job_start_seq"], 1)
        self.assertEqual(summaries[0]["job_end_seq"], 4)
        self.assertEqual(summaries[0]["job_run_count"], 2)
        self.assertEqual(summaries[0]["job_event_count"], 4)

    def test_semantic_paging_ignores_renderer_hidden_lifecycle_events(self) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="human-run", prompt="Question"),
            self.event(2, "turn_finished", run_id="human-run", result_text="Answer"),
            self.event(3, "job_started", run_id="job-run", job_id="job-1"),
            self.event(4, "job_finished", run_id="job-run", job_id="job-1"),
            self.event(5, "turn_queue_updated"),
            self.event(6, "turn_queue_reordered"),
            self.event(7, "turn_queue_run_now"),
            self.event(8, "subagent_state"),
            self.event(9, "job_updated", job_id="job-1"),
            self.event(10, "job_deleted", job_id="job-1"),
        ])

        page = agent_server.read_semantic_timeline_page(self.session_id, limit=10, tail=True)
        summary = next(event for event in page["events"] if event["type"] == "job_summary")

        self.assertEqual(page["semantic_total"], 2)
        self.assertEqual(page["semantic_item_count"], 2)
        self.assertEqual(summary["seq"], 3)
        self.assertEqual(summary["job_end_seq"], 4)
        self.assertEqual(summary["job_event_count"], 2)
        self.assertFalse({
            "turn_queue_updated",
            "turn_queue_reordered",
            "turn_queue_run_now",
            "subagent_state",
            "job_updated",
            "job_deleted",
        }.intersection(event["type"] for event in page["events"]))

    def test_semantic_paging_projects_codex_lifecycle_without_polluting_pages(
        self,
    ) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="human-run", prompt="Question"),
            self.event(2, "turn_finished", run_id="human-run", result_text="Answer"),
            self.event(
                3,
                "codex_thread_status",
                status={"type": "active"},
                message="Codex is working.",
            ),
            self.event(
                4,
                "codex_goal_updated",
                goal={"status": "inProgress"},
            ),
            self.event(5, "codex_goal_cleared"),
            self.event(
                6,
                "codex_goal_budget_limited",
                message="The persistent goal reached its time limit.",
            ),
            self.event(
                7,
                "codex_compaction_started",
                operation_id="compact-explicit",
                message="Codex started compacting this thread's context.",
            ),
            self.event(
                8,
                "codex_compaction_completed",
                operation_id="compact-explicit",
                status="completed",
                message="Context compaction completed.",
            ),
            self.event(
                9,
                "turn_stopped",
                run_id="superseded-run",
                native_steer=True,
                superseded_by_run_id="steered-run",
            ),
            self.event(
                10,
                "codex_compaction_completed",
                turn_id="automatic-turn",
                item_id="automatic-item",
                status="completed",
                message="Codex completed automatic context compaction.",
            ),
            self.event(
                11,
                "codex_thread_status",
                status={"type": "idle"},
                message="Codex is idle.",
            ),
        ])

        index = agent_server.build_timeline_index(self.session_id)
        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=True,
        )
        raw_page = agent_server.read_visible_events_page(
            self.session_id,
            limit=100,
            tail=False,
        )[0]

        self.assertEqual(
            [landmark["key"] for landmark in index["landmarks"]],
            [
                "turn:human-run",
                "codex:goal-budget",
                "codex:compaction:compact-explicit",
                "codex:compaction:automatic-turn",
            ],
        )
        self.assertEqual(page["semantic_total"], 4)
        self.assertEqual(page["semantic_item_count"], 4)
        lifecycle_events = [
            event
            for event in page["events"]
            if event["type"].startswith("codex_")
        ]
        self.assertEqual(
            [(event["seq"], event["type"]) for event in lifecycle_events],
            [
                (6, "codex_goal_budget_limited"),
                (7, "codex_compaction_started"),
                (8, "codex_compaction_completed"),
                (10, "codex_compaction_completed"),
            ],
        )
        self.assertFalse({
            "codex_thread_status",
            "codex_goal_updated",
            "codex_goal_cleared",
            "turn_stopped",
        }.intersection(event["type"] for event in page["events"]))
        # Semantic projection is additive: durable/raw history remains
        # backward-compatible for clients that do not request semantic pages.
        self.assertTrue({
            "codex_thread_status",
            "codex_goal_updated",
            "codex_goal_cleared",
            "codex_compaction_started",
            "turn_stopped",
        }.issubset(event["type"] for event in raw_page))

    def test_semantic_paging_hides_compactions_owned_by_known_subagents(self) -> None:
        self.write_events([
            self.event(
                1,
                "codex_compaction_started",
                compaction_id="native:child-thread:child-turn:child-item",
                thread_id="child-thread",
                turn_id="child-turn",
                item_id="child-item",
            ),
            self.event(
                2,
                "codex_compaction_completed",
                compaction_id="native:child-thread:child-turn:child-item",
                thread_id="child-thread",
                turn_id="child-turn",
                item_id="child-item",
            ),
            self.event(
                3,
                "codex_compaction_started",
                compaction_id="native:pruned-child:child-turn:child-item",
                thread_id="pruned-child",
                turn_id="child-turn",
                item_id="child-item",
                token_usage_before={"thread_id": "root-thread"},
            ),
            self.event(
                4,
                "codex_compaction_completed",
                compaction_id="native:pruned-child:child-turn:child-item",
                thread_id="pruned-child",
                turn_id="child-turn",
                item_id="child-item",
                token_usage_before={"thread_id": "root-thread"},
            ),
            self.event(
                5,
                "codex_compaction_started",
                compaction_id="native:root-thread:root-turn:root-item",
                thread_id="root-thread",
                turn_id="root-turn",
                item_id="root-item",
            ),
            self.event(
                6,
                "codex_compaction_completed",
                compaction_id="native:root-thread:root-turn:root-item",
                thread_id="root-thread",
                turn_id="root-turn",
                item_id="root-item",
            ),
        ])
        sessions = {
            self.session_id: {
                "id": self.session_id,
                "backend": agent_server.BACKEND_CODEX,
                "codex_thread_id": "root-thread",
                "codex_subagents": {
                    "child-thread": {
                        "backend": agent_server.BACKEND_CODEX,
                        "subagent_id": "child-thread",
                    },
                },
            },
        }

        with patch.object(agent_server.STORE, "sessions", sessions):
            index = agent_server.build_timeline_index(self.session_id)
            page = agent_server.read_semantic_timeline_page(
                self.session_id,
                limit=10,
                tail=True,
            )

        self.assertEqual(
            [landmark["key"] for landmark in index["landmarks"]],
            ["codex:compaction:native:root-thread:root-turn:root-item"],
        )
        self.assertEqual(
            [event["thread_id"] for event in page["events"]],
            ["root-thread", "root-thread"],
        )

    async def test_semantic_session_get_recovers_runless_parent_compaction(self) -> None:
        session = {"id": self.session_id, "backend": "codex"}
        self.write_events([
            self.event(1, "turn_started", run_id="parent-run"),
            self.event(2, "provider_session", run_id="parent-run", provider_session_id="parent"),
        ])
        path = f"/api/sessions/{self.session_id}"
        transport = httpx.ASGITransport(app=agent_server.app)
        with (
            patch.object(agent_server.STORE, "sessions", {self.session_id: session}),
            patch.object(agent_server, "AGENT_TOKEN", "test-token"),
            patch.object(agent_server, "schedule_provider_history_sync"),
        ):
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://127.0.0.1",
                headers={"X-AgentsDock-Token": "test-token"},
            ) as client:
                warm = await client.get(path, params={"page_mode": "semantic"})
                warm.raise_for_status()
                with agent_server.events_path(self.session_id).open("a", encoding="utf-8") as journal:
                    for seq, thread, sample in [(3, "child", "child"), (4, "parent", "child")]:
                        event = self.event(
                            seq, "codex_compaction_completed", thread_id=thread, item_id=thread,
                            status="failed", error=f"{thread} diagnostic",
                            token_usage_before={"thread_id": sample},
                        )
                        journal.write(json.dumps(event) + "\n")
                raw = await client.get(path)
                raw.raise_for_status()
                self.assertEqual(
                    [e["error"] for e in raw.json()["events"] if e["type"] == "codex_compaction_completed"],
                    ["child diagnostic", "parent diagnostic"],
                )
                for cold in (False, True):
                    if cold:
                        agent_server.TIMELINE_INDEX_CACHE.clear()
                    semantic = await client.get(path, params={"page_mode": "semantic"})
                    semantic.raise_for_status()
                    self.assertEqual(
                        [e["error"] for e in semantic.json()["events"] if e["type"] == "codex_compaction_completed"],
                        ["parent diagnostic"],
                    )

    def test_compaction_ownership_is_scoped_to_its_run_in_journal_order(self) -> None:
        def receipt(seq, thread, sample, **fields):
            return self.event(
                seq, "codex_compaction_completed", thread_id=thread, item_id=f"item-{seq}",
                token_usage_after={"thread_id": sample}, **fields,
            )

        self.write_events([
            # A newer snapshot root cannot establish ownership of this historical event.
            receipt(1, "legacy", "legacy"),
            receipt(2, "unbound", "other"),
            self.event(3, "turn_started", run_id="old"),
            self.event(4, "provider_session", run_id="old", backend="codex", thread_id="old-root"),
            receipt(5, "old-root", "sample-from-child", run_id="old"),
            self.event(6, "turn_finished", run_id="old"),
            receipt(7, "unbound-again", "unbound-again"),
            self.event(8, "turn_started", run_id="current"),
            self.event(9, "provider_session", run_id="current", provider_session_id="new-root"),
            receipt(10, "old-root", "sample-from-child", run_id="old"),
            receipt(11, "foreign", "foreign", run_id="current"),
            receipt(12, "new-root", "sample-from-child"),
            self.event(13, "turn_finished", run_id="current"),
            # Session metadata can corroborate its own root on unbound receipts.
            receipt(14, "new-root", "sample-from-child"),
            # Neither a future binding on this run nor a Claude provider ID
            # establishes a Codex owner at the earlier journal position.
            self.event(15, "turn_started", run_id="recovered"),
            self.event(16, "provider_session", run_id="recovered", backend="claude", provider_session_id="claude-id"),
            receipt(17, "unbound-yet", "unbound-yet"),
            self.event(18, "provider_session", run_id="recovered", backend="codex", provider_session_id="later-root"),
            receipt(19, "unbound-yet", "unbound-yet"),
            receipt(20, "later-root", "child-sample"),
            self.event(21, "turn_stopped", run_id="recovered"),
            receipt(22, "after-stop", "after-stop"),
            self.event(23, "turn_started", run_id="failed"),
            self.event(24, "provider_session", run_id="failed", provider_session_id="failed-root"),
            self.event(25, "turn_finished", run_id="failed", status="failed", error="turn error"),
            receipt(26, "after-error", "after-error"),
        ])
        session = {"id": self.session_id, "backend": "codex", "codex_thread_id": "new-root"}
        with patch.object(agent_server.STORE, "sessions", {self.session_id: session}):
            page = agent_server.read_semantic_timeline_page(self.session_id, limit=30, tail=True)
        self.assertEqual(
            [e["seq"] for e in page["events"] if e["type"] == "codex_compaction_completed"],
            [1, 5, 7, 10, 12, 14, 17, 20, 22, 26],
        )

    def test_semantic_paging_recovers_pruned_child_ownership_from_timeline(self) -> None:
        self.write_events([
            self.event(
                1,
                "codex_compaction_started",
                compaction_id="native:old-child:child-turn:child-item",
                thread_id="old-child",
                turn_id="child-turn",
                item_id="child-item",
                token_usage_before={"thread_id": "old-child"},
            ),
            self.event(
                2,
                "codex_compaction_completed",
                compaction_id="native:old-child:child-turn:child-item",
                thread_id="old-child",
                turn_id="child-turn",
                item_id="child-item",
                token_usage_after={"thread_id": "old-child"},
            ),
            # This durable audit event can occur later in the file and remains
            # authoritative after the bounded session snapshot prunes a child.
            self.event(
                3,
                "subagent_state",
                backend=agent_server.BACKEND_CODEX,
                subagent_id="old-child",
                subagent_status="completed",
            ),
            self.event(
                4,
                "codex_compaction_started",
                compaction_id="native:root-thread:root-turn:root-item",
                thread_id="root-thread",
                turn_id="root-turn",
                item_id="root-item",
            ),
            self.event(
                5,
                "codex_compaction_completed",
                compaction_id="native:root-thread:root-turn:root-item",
                thread_id="root-thread",
                turn_id="root-turn",
                item_id="root-item",
            ),
        ])
        sessions = {
            self.session_id: {
                "id": self.session_id,
                "backend": agent_server.BACKEND_CODEX,
                "codex_thread_id": "root-thread",
                # Simulate a restart after this child fell out of the bounded
                # codex_subagents snapshot.
                "codex_subagents": {},
            },
        }

        with patch.object(agent_server.STORE, "sessions", sessions):
            index = agent_server.build_timeline_index(self.session_id)
            agent_server.TIMELINE_INDEX_CACHE.clear()
            rebuilt = agent_server.build_timeline_index(self.session_id)

        expected = ["codex:compaction:native:root-thread:root-turn:root-item"]
        self.assertEqual(
            [landmark["key"] for landmark in index["landmarks"]],
            expected,
        )
        self.assertEqual(
            [landmark["key"] for landmark in rebuilt["landmarks"]],
            expected,
        )

    def test_codex_lifecycle_landmarks_update_incrementally(self) -> None:
        self.write_events([
            self.event(
                1,
                "codex_goal_updated",
                goal={"status": "inProgress"},
            ),
            self.event(
                2,
                "codex_compaction_started",
                operation_id="compact-incremental",
                message="Compaction started.",
            ),
        ])
        first = agent_server.build_timeline_index(self.session_id)

        with agent_server.events_path(self.session_id).open(
            "a",
            encoding="utf-8",
        ) as destination:
            destination.write(json.dumps(self.event(
                3,
                "codex_goal_cleared",
            )) + "\n")
            destination.write(json.dumps(self.event(
                4,
                "codex_goal_budget_limited",
                message="The persistent goal reached its time limit.",
            )) + "\n")
            destination.write(json.dumps(self.event(
                5,
                "codex_compaction_completed",
                operation_id="compact-incremental",
                status="completed",
                message="Compaction completed.",
            )) + "\n")

        refreshed = agent_server.build_timeline_index(self.session_id)
        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=True,
        )

        self.assertEqual(
            [(item["key"], item["start_seq"]) for item in first["landmarks"]],
            [("codex:compaction:compact-incremental", 2)],
        )
        self.assertEqual(
            [
                (item["key"], item["start_seq"])
                for item in refreshed["landmarks"]
            ],
            [
                ("codex:compaction:compact-incremental", 2),
                ("codex:goal-budget", 4),
            ],
        )
        self.assertEqual(page["semantic_total"], 2)
        self.assertEqual(
            [(event["seq"], event["type"]) for event in page["events"]],
            [
                (2, "codex_compaction_started"),
                (4, "codex_goal_budget_limited"),
                (5, "codex_compaction_completed"),
            ],
        )

    def test_compaction_stays_at_arrival_and_completion_beats_late_start(
        self,
    ) -> None:
        self.write_events([
            self.event(
                1,
                "turn_started",
                run_id="before-run",
                prompt="Before compaction",
            ),
            self.event(
                2,
                "turn_finished",
                run_id="before-run",
                result_text="Before answer",
            ),
            self.event(
                3,
                "codex_compaction_started",
                operation_id="compact-race",
                message="Compaction started.",
            ),
            self.event(
                4,
                "turn_started",
                run_id="after-run",
                prompt="After compaction started",
            ),
            self.event(
                5,
                "turn_finished",
                run_id="after-run",
                result_text="After answer",
            ),
            self.event(
                6,
                "codex_compaction_completed",
                operation_id="compact-race",
                status="completed",
                message="Compaction completed.",
            ),
            self.event(
                7,
                "codex_compaction_started",
                operation_id="compact-race",
                message="Duplicate start delivered late.",
            ),
        ])

        index = agent_server.build_timeline_index(self.session_id)
        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=True,
        )

        compaction = next(
            item
            for item in index["landmarks"]
            if item["key"] == "codex:compaction:compact-race"
        )
        self.assertEqual(compaction["start_seq"], 3)
        self.assertEqual(compaction["preview"], "Compaction completed.")
        self.assertEqual(
            [item["key"] for item in index["landmarks"]],
            [
                "turn:before-run",
                "codex:compaction:compact-race",
                "turn:after-run",
            ],
        )
        self.assertEqual(
            [
                (event["seq"], event["type"])
                for event in page["events"]
                if str(event["type"]).startswith("codex_compaction_")
            ],
            [
                (3, "codex_compaction_started"),
                (6, "codex_compaction_completed"),
            ],
        )

    def test_native_steer_retires_incremental_turn_routing(self) -> None:
        self.write_events([
            self.event(
                1,
                "turn_started",
                run_id="run-0",
                prompt="Initial request",
            ),
        ])
        agent_server.build_timeline_index(self.session_id)

        path = agent_server.events_path(self.session_id)
        for index in range(1, 11):
            previous_run = f"run-{index - 1}"
            current_run = f"run-{index}"
            with path.open("a", encoding="utf-8") as destination:
                destination.write(json.dumps(self.event(
                    index * 2,
                    "turn_stopped",
                    run_id=previous_run,
                    native_steer=True,
                    superseded_by_run_id=current_run,
                )) + "\n")
                destination.write(json.dumps(self.event(
                    index * 2 + 1,
                    "turn_started",
                    run_id=current_run,
                    prompt=f"Steer {index}",
                )) + "\n")

            index_payload = agent_server.build_timeline_index(self.session_id)
            cache = agent_server.TIMELINE_INDEX_CACHE[self.session_id]
            self.assertEqual(
                cache["current_turn_by_run"],
                {current_run: f"turn:{current_run}"},
            )
            self.assertEqual(cache["active_turn_key"], f"turn:{current_run}")
            self.assertEqual(len(index_payload["landmarks"]), index + 1)

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=20,
            tail=True,
        )
        self.assertFalse(
            any(event["type"] == "turn_stopped" for event in page["events"])
        )

    def test_completed_turn_keeps_one_trace_anchor_in_semantic_page(self) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="completed-run", prompt="Question"),
            self.event(
                2,
                "reasoning_summary",
                run_id="completed-run",
                phase="commentary",
                text="Checking the implementation.",
            ),
            self.event(3, "tool_started", run_id="completed-run", tool={"name": "exec"}),
            self.event(4, "tool_finished", run_id="completed-run", tool={"name": "exec"}),
            self.event(5, "turn_finished", run_id="completed-run", result_text="Answer"),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )

        self.assertIn("turn_started", [event["type"] for event in page["events"]])
        self.assertIn("turn_finished", [event["type"] for event in page["events"]])
        anchors = [
            event
            for event in page["events"]
            if event["type"] in {"reasoning_summary", "tool_started", "tool_finished"}
            and event.get("run_id") == "completed-run"
        ]
        self.assertTrue(anchors)
        self.assertEqual(anchors[-1]["type"], "tool_finished")

    def test_claude_report_survives_tools_and_short_final_in_compact_history(self) -> None:
        reports = [
            ("assistant_text", {}, "Complete report from a native text block."),
            ("reasoning_summary", {"phase": "commentary"}, "# Report\n\nDetailed findings."),
            ("reasoning_summary", {"phase": "commentary"}, "Findings\n\n| Item | Result |\n| A | OK |"),
            ("reasoning_summary", {"phase": "commentary"}, "完整报告。" * 300),
        ]
        for event_type, extra, report in reports:
            with self.subTest(event_type=event_type, extra=extra, size=len(report)):
                common = {"run_id": "report-run", "backend": "claude"}
                events = [
                    self.event(1, "turn_started", prompt="Write a report, then save it.", **common),
                    self.event(2, event_type, text=report, **extra, **common),
                    *[self.event(seq, "tool_finished", tool_id=f"tool-{seq}", output="saved", **common)
                      for seq in range(3, 18)],
                    self.event(18, "turn_finished", result_text="Saved.", **common),
                ]
                self.write_events(events)
                stored = agent_server.events_path(self.session_id).read_bytes()
                for _ in range(2):
                    page = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
                    self.assertIn(events[1], page["events"])
                    self.assertEqual([event["seq"] for event in page["events"]],
                                     sorted(event["seq"] for event in page["events"]))
                    self.assertEqual(sum(event["seq"] == 2 for event in page["events"]), 1)
                self.assertEqual(agent_server.events_path(self.session_id).read_bytes(), stored)

    def test_report_retention_does_not_promote_thinking_or_other_provider_commentary(self) -> None:
        for backend, event_type, phase in [
            ("claude", "reasoning_summary", None),
            ("claude", "reasoning_summary", "summary"),
            ("claude", "reasoning_text", "reasoning"),
            ("codex", "reasoning_summary", "commentary"),
            ("cursor", "reasoning_summary", "commentary"),
        ]:
            with self.subTest(backend=backend, event_type=event_type, phase=phase):
                common = {"run_id": "trace-run", "backend": backend}
                self.write_events([
                    self.event(1, "turn_started", **common),
                    self.event(2, event_type, phase=phase, text="# Not a public report\n\n" + "Details. " * 200, **common),
                    *[self.event(seq, "tool_finished", tool_id=f"tool-{seq}", **common)
                      for seq in range(3, 18)],
                    self.event(18, "turn_finished", result_text="Done.", **common),
                ])
                page = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
                self.assertNotIn(2, [event["seq"] for event in page["events"]])
                trace = agent_server.read_indexed_run_trace(self.session_id, "trace-run", anchor_seq=18)
                self.assertIn(2, [event["seq"] for event in trace["events"]])

    def test_claude_reports_keep_the_existing_per_turn_response_cap(self) -> None:
        for event_type in ("reasoning_summary", "assistant_text"):
            with self.subTest(event_type=event_type):
                common = {"run_id": "many-reports", "backend": "claude"}
                self.write_events([
                    self.event(1, "turn_started", **common),
                    *[self.event(seq, event_type, phase="commentary", text=f"# Report {seq}", **common)
                      for seq in range(2, 102)],
                    self.event(102, "tool_finished", tool_id="save", **common),
                    self.event(103, "turn_finished", result_text="Saved.", **common),
                ])
                page = agent_server.read_semantic_timeline_page(self.session_id, limit=1, tail=True)
                reports = [event for event in page["events"] if event["type"] == event_type]
                self.assertEqual(len(reports), agent_server.SEMANTIC_TIMELINE_ESSENTIAL_LIMIT_PER_ITEM)
                self.assertLessEqual(len(page["events"]),
                                     agent_server.SEMANTIC_TIMELINE_EVENT_BUDGET_PER_ITEM
                                     + agent_server.SEMANTIC_TIMELINE_ESSENTIAL_LIMIT_PER_ITEM + 1)

    def test_claude_reports_survive_older_page_navigation_and_cold_index(self) -> None:
        events = []
        report_seqs = []
        for index, event_type in enumerate(("assistant_text", "reasoning_summary", "assistant_text")):
            start = index * 20 + 1
            common = {"run_id": f"report-{index}", "backend": "claude"}
            report_seqs.append(start + 1)
            events.extend([
                self.event(start, "turn_started", prompt=f"Report {index}", **common),
                self.event(start + 1, event_type, phase="commentary", text=f"# Report {index}", **common),
                *[self.event(seq, "tool_finished", tool_id=f"tool-{seq}", **common)
                  for seq in range(start + 2, start + 17)],
                self.event(start + 17, "turn_finished", result_text="Saved.", **common),
            ])
        self.write_events(events)
        for _ in range(2):
            agent_server.TIMELINE_INDEX_CACHE.clear()
            cursor = None
            seen = []
            for index in reversed(range(3)):
                page = agent_server.read_semantic_timeline_page(
                    self.session_id, semantic_before=cursor, limit=1, tail=True,
                )
                self.assertEqual({event.get("run_id") for event in page["events"]}, {f"report-{index}"})
                seqs = [event["seq"] for event in page["events"]]
                self.assertEqual(seqs, sorted(set(seqs)))
                self.assertIn(report_seqs[index], seqs)
                seen.extend(seqs)
                cursor = page["next_semantic_before"]
            self.assertIsNone(cursor)
            self.assertEqual(len(seen), len(set(seen)))

    def test_claude_report_remains_after_stop_error_or_empty_final(self) -> None:
        for terminal, payload in [
            ("turn_stopped", {}),
            ("error", {"message": "Synthetic tool failure"}),
            ("turn_finished", {"result_text": ""}),
        ]:
            with self.subTest(terminal=terminal):
                common = {"run_id": "partial-report", "backend": "claude"}
                self.write_events([
                    self.event(1, "turn_started", **common),
                    self.event(2, "assistant_text", text="# Completed portion\n\nKeep this public output.", **common),
                    *[self.event(seq, "tool_finished", tool_id=f"tool-{seq}", **common)
                      for seq in range(3, 18)],
                    self.event(18, terminal, **payload, **common),
                ])
                # Errors are their own semantic item; include both the report
                # turn and its error rather than selecting only the last item.
                page = agent_server.read_semantic_timeline_page(
                    self.session_id, limit=2 if terminal == "error" else 1, tail=True,
                )
                self.assertEqual(sum(event["seq"] == 2 for event in page["events"]), 1)
                self.assertIn(18, [event["seq"] for event in page["events"]])

    def test_trace_anchor_ignores_later_provider_session(self) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="provider-run", prompt="Question"),
            self.event(2, "reasoning_summary", run_id="provider-run", text="Thinking"),
            self.event(3, "tool_finished", run_id="provider-run", tool={"name": "exec"}),
            self.event(
                4,
                "provider_session",
                run_id="provider-run",
                provider_session_id="provider-thread",
            ),
            self.event(5, "turn_finished", run_id="provider-run", result_text="Answer"),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )

        provider = next(event for event in page["events"] if event["type"] == "provider_session")
        self.assertFalse(agent_server.semantic_timeline_event_is_trace_anchor(provider))
        anchors = [
            event
            for event in page["events"]
            if agent_server.semantic_timeline_event_is_trace_anchor(event)
        ]
        self.assertEqual(
            [(event["seq"], event["type"]) for event in anchors],
            [(3, "tool_finished")],
        )

    def test_media_heavy_turns_each_keep_a_trace_anchor_after_essentials(self) -> None:
        events: list[dict[str, object]] = []
        seq = 0
        run_ids = [f"trace-media-run-{index}" for index in range(3)]
        for run_id in run_ids:
            seq += 1
            events.append(self.event(seq, "turn_started", run_id=run_id, prompt="Render"))
            seq += 1
            events.append(self.event(seq, "reasoning_summary", run_id=run_id, text="Planning"))
            for artifact_index in range(2):
                seq += 1
                events.append(self.event(
                    seq,
                    "artifact_created",
                    run_id=run_id,
                    artifact={
                        "id": f"{run_id}-video-{artifact_index}",
                        "filename": f"{artifact_index}.mp4",
                        "content_type": "video/mp4",
                    },
                ))
            seq += 1
            events.append(self.event(seq, "turn_finished", run_id=run_id, result_text="Done"))
        self.write_events(events)

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=len(run_ids),
            tail=True,
        )

        for run_id in run_ids:
            self.assertEqual(sum(
                event["type"] == "artifact_created" and event.get("run_id") == run_id
                for event in page["events"]
            ), 2)
            self.assertTrue(any(
                event["type"] == "reasoning_summary" and event.get("run_id") == run_id
                for event in page["events"]
            ))
        self.assertLessEqual(
            len(page["events"]),
            len(run_ids) * (agent_server.SEMANTIC_TIMELINE_EVENT_BUDGET_PER_ITEM + 1),
        )

    def test_native_steer_preserves_completed_commentary_in_semantic_page(self) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="run-a", prompt="Initial request"),
            self.event(2, "reasoning_summary", run_id="run-a", text="Private reasoning"),
            self.event(
                3,
                "reasoning_summary",
                run_id="run-a",
                item_id="commentary-1",
                phase="commentary",
                text="First completed commentary.",
            ),
            self.event(4, "tool_started", run_id="run-a", tool={"name": "exec"}),
            self.event(
                5,
                "reasoning_summary",
                run_id="run-a",
                item_id="commentary-2",
                phase="commentary",
                text="Second completed commentary.",
            ),
            self.event(6, "tool_finished", run_id="run-a", tool={"name": "exec"}),
            self.event(
                7,
                "reasoning_summary",
                run_id="run-a",
                item_id="commentary-3",
                phase="commentary",
                text="Third completed commentary.",
            ),
            self.event(
                8,
                "reasoning_summary",
                run_id="run-a",
                item_id="commentary-4",
                phase="commentary",
                text="Fourth completed commentary.",
            ),
            self.event(
                9,
                "turn_stopped",
                run_id="run-a",
                native_steer=True,
                superseded_by_run_id="run-b",
            ),
            self.event(
                10,
                "turn_started",
                run_id="run-b",
                native_steer=True,
                steer_interrupted_run_id="run-a",
                prompt="Steered request",
            ),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=2,
            tail=True,
        )

        commentary = [
            event
            for event in page["events"]
            if event["type"] == "reasoning_summary"
            and event.get("phase") == "commentary"
        ]
        self.assertEqual(
            [event["item_id"] for event in commentary],
            ["commentary-1", "commentary-2", "commentary-3", "commentary-4"],
        )
        self.assertFalse(
            any(event["type"] == "turn_stopped" for event in page["events"])
        )
        self.assertEqual(
            next(
                event
                for event in page["events"]
                if event["type"] == "turn_started"
                and event.get("run_id") == "run-b"
            )["steer_interrupted_run_id"],
            "run-a",
        )

    def test_stopped_finish_native_steer_preserves_completed_commentary_in_semantic_page(
        self,
    ) -> None:
        self.write_events([
            self.event(1, "turn_started", run_id="run-a", prompt="Initial request"),
            self.event(2, "reasoning_summary", run_id="run-a", text="Private reasoning"),
            self.event(
                3,
                "reasoning_summary",
                run_id="run-a",
                item_id="commentary-1",
                phase="commentary",
                text="Completed commentary 1.",
            ),
            self.event(4, "tool_started", run_id="run-a", tool={"name": "exec"}),
            self.event(
                5,
                "reasoning_summary",
                run_id="run-a",
                item_id="commentary-2",
                phase="commentary",
                text="Completed commentary 2.",
            ),
            self.event(6, "tool_finished", run_id="run-a", tool={"name": "exec"}),
            self.event(
                7,
                "reasoning_summary",
                run_id="run-a",
                item_id="commentary-3",
                phase="commentary",
                text="Completed commentary 3.",
            ),
            self.event(
                8,
                "reasoning_summary",
                run_id="run-a",
                item_id="commentary-4",
                phase="commentary",
                text="Completed commentary 4.",
            ),
            self.event(
                9,
                "turn_finished",
                run_id="run-a",
                result_text="",
                stopped=True,
            ),
            self.event(
                10,
                "turn_started",
                run_id="run-b",
                native_steer=True,
                steer_interrupted_run_id="run-a",
                prompt="Steered request",
            ),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=2,
            tail=True,
        )

        commentary = [
            event
            for event in page["events"]
            if event["type"] == "reasoning_summary"
            and event.get("phase") == "commentary"
        ]
        self.assertEqual(
            [event["item_id"] for event in commentary],
            [
                "commentary-1",
                "commentary-2",
                "commentary-3",
                "commentary-4",
            ],
        )
        stopped_finish = next(
            event
            for event in page["events"]
            if event["type"] == "turn_finished"
            and event.get("run_id") == "run-a"
        )
        self.assertIs(stopped_finish.get("stopped"), True)
        self.assertEqual(stopped_finish.get("result_text"), "")
        self.assertEqual(
            next(
                event
                for event in page["events"]
                if event["type"] == "turn_started"
                and event.get("run_id") == "run-b"
            )["steer_interrupted_run_id"],
            "run-a",
        )

    def test_active_turn_preserves_completed_commentary_after_compaction(
        self,
    ) -> None:
        events = [
            self.event(
                1,
                "turn_started",
                run_id="active-run",
                prompt="Keep reporting progress",
            ),
            self.event(
                2,
                "reasoning_summary",
                run_id="active-run",
                item_id="commentary-1",
                phase="commentary",
                text="First completed commentary.",
            ),
            self.event(
                3,
                "tool_started",
                run_id="active-run",
                tool={"name": "exec"},
            ),
            self.event(
                4,
                "reasoning_summary",
                run_id="active-run",
                item_id="commentary-2",
                phase="commentary",
                text="Second completed commentary.",
            ),
            self.event(
                5,
                "codex_compaction_completed",
                turn_id="active-compaction",
                item_id="automatic-compaction",
                status="completed",
                message="Codex completed automatic context compaction.",
            ),
        ]
        seq = len(events)
        for commentary_index in range(3, 9):
            seq += 1
            events.append(self.event(
                seq,
                "reasoning_summary",
                run_id="active-run",
                item_id=f"commentary-{commentary_index}",
                phase="commentary",
                text=f"Completed commentary {commentary_index}.",
            ))
            seq += 1
            events.append(self.event(
                seq,
                "tool_finished",
                run_id="active-run",
                tool={"name": "exec"},
            ))
        self.write_events(events)

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=2,
            tail=True,
        )

        commentary = [
            event
            for event in page["events"]
            if event["type"] == "reasoning_summary"
            and event.get("phase") == "commentary"
        ]
        self.assertEqual(
            [event["item_id"] for event in commentary],
            [f"commentary-{index}" for index in range(1, 9)],
        )
        self.assertIn(
            "codex_compaction_completed",
            [event["type"] for event in page["events"]],
        )
        self.assertFalse(
            any(
                event["type"].startswith("turn_")
                and event["type"] != "turn_started"
                for event in page["events"]
            )
        )

    def test_genuine_stop_preserves_completed_commentary_in_semantic_page(
        self,
    ) -> None:
        self.write_events([
            self.event(
                1,
                "turn_started",
                run_id="stopped-run",
                prompt="Initial request",
            ),
            self.event(
                2,
                "reasoning_summary",
                run_id="stopped-run",
                text="Private reasoning remains lazy trace detail.",
            ),
            self.event(
                3,
                "reasoning_summary",
                run_id="stopped-run",
                item_id="commentary-before-stop",
                phase="commentary",
                text="Completed commentary before Stop.",
            ),
            self.event(
                4,
                "tool_started",
                run_id="stopped-run",
                tool={"name": "exec"},
            ),
            self.event(
                5,
                "turn_stopped",
                run_id="stopped-run",
                message="Stopped by user.",
            ),
            # App-server can flush completed trace items after acknowledging
            # interruption. They remain part of the same retired logical turn.
            self.event(
                6,
                "reasoning_summary",
                run_id="stopped-run",
                item_id="commentary-after-stop-a",
                phase="commentary",
                text="First completed commentary during Stop.",
            ),
            self.event(
                7,
                "reasoning_summary",
                run_id="stopped-run",
                item_id="commentary-after-stop-b",
                phase="commentary",
                text="Second completed commentary during Stop.",
            ),
            self.event(
                8,
                "turn_finished",
                run_id="stopped-run",
                result_text="",
                stopped=True,
            ),
        ])

        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )

        commentary = [
            event
            for event in page["events"]
            if event["type"] == "reasoning_summary"
            and event.get("phase") == "commentary"
        ]
        self.assertEqual(
            [event["item_id"] for event in commentary],
            [
                "commentary-before-stop",
                "commentary-after-stop-a",
                "commentary-after-stop-b",
            ],
        )
        self.assertTrue(
            any(event["type"] == "turn_stopped" for event in page["events"])
        )
        self.assertEqual(page["semantic_item_count"], 1)

    async def test_endpoint_keeps_default_payload_and_offloads_visible_scans(self) -> None:
        session = {
            "id": self.session_id,
            "title": "Compact history",
            "backend": "codex",
            "created_at": "2026-07-19T00:00:00Z",
            "updated_at": "2026-07-19T00:00:00Z",
        }
        original_to_thread = asyncio.to_thread
        offload = AsyncMock(side_effect=original_to_thread)
        with patch.dict(agent_server.STORE.sessions, {self.session_id: session}, clear=True), patch.object(
            agent_server.asyncio,
            "to_thread",
            new=offload,
        ):
            default_response = await agent_server.get_session(
                self.session_id,
                limit=100,
                tail=False,
            )
            visible_response = await agent_server.get_session(
                self.session_id,
                limit=100,
                tail=False,
                visible=True,
            )
            compact_response = await agent_server.get_session(
                self.session_id,
                after=10,
                limit=3,
                tail=False,
                compact=True,
            )

        self.assertIn("raw_event", [event["type"] for event in default_response["events"]])
        self.assertIn("reasoning_summary", [event["type"] for event in visible_response["events"]])
        self.assertNotIn("raw_event", [event["type"] for event in visible_response["events"]])
        self.assertEqual([event["seq"] for event in compact_response["events"]], [12, 14, 16])
        # Opening serves the existing projection; slow metadata repair runs
        # in background maintenance rather than ahead of each page read.
        self.assertEqual(offload.await_count, 3)
        self.assertIs(offload.await_args_list[0].args[0], agent_server.read_client_events_page)
        self.assertIs(offload.await_args_list[1].args[0], agent_server.read_visible_events_page)
        self.assertIs(offload.await_args_list[2].args[0], agent_server.read_visible_events_after_page)
        self.assertTrue(offload.await_args_list[2].kwargs["compact"])

    async def test_endpoint_exposes_additive_semantic_paging_fields(self) -> None:
        session = {
            "id": self.session_id,
            "title": "Semantic history",
            "backend": "codex",
            "created_at": "2026-07-19T00:00:00Z",
            "updated_at": "2026-07-19T00:00:00Z",
        }
        self.write_events([
            self.event(1, "turn_started", run_id="run-1", prompt="Question"),
            self.event(2, "turn_finished", run_id="run-1", result_text="Answer"),
        ])
        with patch.dict(agent_server.STORE.sessions, {self.session_id: session}, clear=True):
            response = await agent_server.get_session(
                self.session_id,
                limit=1,
                tail=True,
                page_mode="semantic",
            )

        self.assertEqual(response["semantic_item_count"], 1)
        self.assertEqual(response["semantic_total"], 1)
        self.assertEqual(response["semantic_omitted_before"], 0)
        self.assertEqual(response["semantic_omitted_after"], 0)
        self.assertIsNone(response["next_semantic_before"])
        self.assertEqual(response["event_count"], 1)
        self.assertEqual([event["seq"] for event in response["events"]], [1, 2])

    def test_semantic_index_projects_legacy_imported_provider_prompts(self) -> None:
        authority = agent_server.cross_chat_provider_authority_block(
            [],
            agent_server.cross_chat_authority_path(
                "run_timeline_sanitizer",
                "fedcba9876543210fedcba9876543210",
            ),
            self.session_id,
            {"publish"},
            "blocked",
            compact=True,
        )
        generated_notice = (
            "<task-notification>\n"
            "<task-id>task_generated</task-id>\n"
            "<tool-use-id>toolu_task_generated</tool-use-id>\n"
            "<status>completed</status>\n"
            "<summary>Provider-only completion</summary>\n"
            "</task-notification>"
        )
        human_notice = generated_notice.replace(
            "Provider-only completion",
            "Human pasted evidence",
        )
        events = [
            self.event(
                1,
                "turn_started",
                run_id="import_legacy_prompts",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                prompt="Actual imported question" + authority,
            ),
            self.event(
                2,
                "assistant_text",
                run_id="import_legacy_prompts",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                text="First answer",
            ),
            self.event(
                3,
                "turn_started",
                run_id="import_legacy_prompts",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                prompt=generated_notice,
            ),
            self.event(
                4,
                "assistant_text",
                run_id="import_legacy_prompts",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                text="Background answer stays visible",
            ),
            self.event(
                5,
                "turn_started",
                run_id="import_legacy_prompts",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                provider_history_sanitized=True,
                prompt=human_notice,
            ),
            self.event(
                6,
                "assistant_text",
                run_id="import_legacy_prompts",
                backend=agent_server.BACKEND_CLAUDE,
                text="Human evidence response",
            ),
            self.event(
                7,
                "turn_started",
                run_id="import_authority_only",
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                prompt=authority.strip(),
            ),
        ]
        self.write_events(events)

        index = agent_server.build_timeline_index(self.session_id)
        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=10,
            tail=False,
        )
        assistant_only_tail = agent_server.read_semantic_timeline_page(
            self.session_id,
            semantic_before=5,
            limit=1,
            tail=True,
        )

        self.assertEqual(index["event_count"], 5)
        self.assertEqual(len(index["landmarks"]), 3)
        serialized_landmarks = json.dumps(index["landmarks"])
        self.assertNotIn("AgentsDock provider authority", serialized_landmarks)
        self.assertNotIn("Provider-only completion", serialized_landmarks)
        self.assertTrue(any(
            str(landmark.get("title") or "").startswith("<task-notification>")
            for landmark in index["landmarks"]
        ))
        self.assertEqual(
            [event["seq"] for event in page["events"]],
            [1, 2, 4, 5, 6],
        )
        imported_user = next(
            event for event in page["events"] if event["seq"] == 1
        )
        self.assertEqual(imported_user["prompt"], "Actual imported question")
        human_user = next(
            event for event in page["events"] if event["seq"] == 5
        )
        self.assertEqual(human_user["prompt"], human_notice)
        self.assertIn(
            "Background answer stays visible",
            [str(event.get("text") or "") for event in page["events"]],
        )
        self.assertEqual(
            [event["seq"] for event in assistant_only_tail["events"]],
            [4],
        )

        cached = agent_server.timeline_index_cached_entry(self.session_id)
        self.assertIsNotNone(cached)
        cached["projection_version"] = 1
        cached["payload"] = {
            "session_id": self.session_id,
            "landmarks": [{"title": "stale-projection-sentinel"}],
            "latest_seq": 7,
            "event_count": 1,
            "generated_at": "2026-07-19T00:00:00Z",
        }
        rebuilt = agent_server.build_timeline_index(self.session_id)
        self.assertNotIn("stale-projection-sentinel", json.dumps(rebuilt))
        self.assertEqual(len(rebuilt["landmarks"]), 3)

    def test_hidden_imported_notice_before_real_turn_keeps_semantic_key_parity(self) -> None:
        generated_notice = (
            "<task-notification>\n"
            "<task-id>task_first</task-id>\n"
            "<tool-use-id>toolu_task_first</tool-use-id>\n"
            "<status>completed</status>\n"
            "<summary>Provider-only completion</summary>\n"
            "</task-notification>"
        )
        run_id = "import_hidden_first"
        self.write_events([
            self.event(
                1,
                "turn_started",
                run_id=run_id,
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                prompt=generated_notice,
            ),
            self.event(
                2,
                "turn_started",
                run_id=run_id,
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                provider_history_sanitized=True,
                prompt="Real imported question",
            ),
            self.event(
                3,
                "assistant_text",
                run_id=run_id,
                backend=agent_server.BACKEND_CLAUDE,
                imported=True,
                text="Real imported answer",
            ),
        ])

        index = agent_server.build_timeline_index(self.session_id)
        page = agent_server.read_semantic_timeline_page(
            self.session_id,
            limit=1,
            tail=True,
        )

        self.assertEqual(len(index["landmarks"]), 1)
        self.assertEqual(index["landmarks"][0]["key"], f"turn:{run_id}:start-2")
        self.assertEqual([event["seq"] for event in page["events"]], [2, 3])

    def write_events(self, events: list[dict[str, object]]) -> None:
        agent_server.events_path(self.session_id).write_text(
            "".join(json.dumps(event) + "\n" for event in events),
            encoding="utf-8",
        )
        agent_server.TIMELINE_INDEX_CACHE.clear()

    def event(self, seq: int, event_type: str, **fields: object) -> dict[str, object]:
        event: dict[str, object] = {
            "id": f"event-{seq}",
            "session_id": self.session_id,
            "seq": seq,
            "type": event_type,
            "ts": f"2026-07-19T00:00:{seq:02d}Z",
        }
        if event_type == "turn_started":
            event["prompt"] = "Start the conversation"
        elif event_type in {"assistant_text", "reasoning_summary"}:
            event["text"] = event_type
        elif event_type == "turn_finished":
            event["result_text"] = "Done"
        elif event_type in {"artifact_created", "file_uploaded"}:
            event["file"] = {"id": f"file-{seq}", "filename": f"file-{seq}.txt"}
        elif event_type.startswith("job_"):
            event["job_id"] = "job-1"
        elif event_type == "raw_event":
            event["raw"] = "provider packet"
        event.update(fields)
        return event


if __name__ == "__main__":
    unittest.main()
