"""Independent durable side chats; no live provider, credentials or main chat."""
import asyncio
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException

import side_questions as side


class MultipleSideChatsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "side.sqlite3"
        self.calls, self.handles, self.notices = [], [], []
        self.gates, self.progress = {}, {}
        test = self

        class Handle:
            def __init__(self, marker):
                self.marker, self.closed = marker, False

            async def ask(self, question, *, history, on_progress=None):
                test.calls.append((self.marker, question, deepcopy(history)))
                test.progress[question] = on_progress
                await test.gates.setdefault(question, asyncio.Event()).wait()
                return {"answer": "answer: " + question, "backend": "codex"}

            async def close(self):
                self.closed = True

        async def factory(session, **options):
            state = options["persisted_state"] or {"backend": "codex", "codex": {"thread_id": uuid.uuid4().hex}}
            await options["persist_state"](state)
            handle = Handle(state["codex"]["thread_id"])
            self.handles.append(handle)
            return handle

        self.factory = factory
        self.runtime = side.SideQuestions(native_factory=factory, storage_path=self.path,
                                           notify=self.notify)
        self.addAsyncCleanup(self.runtime.close)
        app = FastAPI()

        def authorize(request):
            if not request.headers.get("x-agentsdock-token"):
                raise HTTPException(401, "unauthorized")

        app.include_router(side.create_side_question_router(authorize=authorize,
            session_exists=lambda session: session == "main", runtime=self.runtime))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                       headers={"x-agentsdock-token": "owner"})
        self.addAsyncCleanup(self.client.aclose)
        self.base = "/api/sessions/main/side-chat"

    async def notify(self, session, event):
        self.notices.append(deepcopy(event))

    async def get(self, chat_id=None):
        result = await self.client.get(self.base + ("s/" + chat_id if chat_id else ""))
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    async def create(self, chat_id="second"):
        result = await self.client.post(self.base + "s", json={"side_chat_id": chat_id})
        self.assertEqual(result.status_code, 201, result.text)
        return result.json()

    async def send(self, snapshot, request, question):
        result = await self.client.post(self.base, json={"request_id": request, "question": question,
            "side_chat_id": snapshot["side_chat_id"], "after_request_id": snapshot["last_request_id"]})
        self.assertEqual(result.status_code, 202, result.text)
        for _ in range(100):
            if question in self.progress:
                break
            await asyncio.sleep(0)
        self.assertIn(question, self.progress)
        return result.json()

    async def finish(self, question):
        self.gates[question].set()
        for _ in range(100):
            if all(task.done() for task in self.runtime.synced.tasks.values()):
                return
            await asyncio.sleep(0)

    async def test_create_list_read_keep_default_and_owner_isolation(self):
        first = await self.get()
        second = await self.create()
        self.assertEqual(await self.create(), second)
        self.assertEqual(await self.get(), first)
        self.assertEqual(await self.get(second["side_chat_id"]), second)
        listing = await self.client.get(self.base + "s")
        self.assertEqual([chat["side_chat_id"] for chat in listing.json()["side_chats"]],
                         [first["side_chat_id"], second["side_chat_id"]])
        self.assertEqual(listing.headers["cache-control"], "no-store")
        denied = await self.client.get(self.base + "s/second", headers={"x-agentsdock-token": "other"})
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(self.handles, [])
        self.assertTrue(all(event.get("side_chat_id") for event in self.notices))

    async def test_concurrent_chats_keep_history_progress_and_cancellation_independent(self):
        first, second = await self.get(), await self.create()
        await self.send(first, "r1", "one")
        await self.send(second, "r2", "two")
        self.assertEqual(len(self.runtime.synced.tasks), 2)
        self.assertNotEqual(self.calls[0][0], self.calls[1][0])
        await self.progress["two"]([{"id": "tool", "kind": "tool", "text": "Two only", "status": "running"}])
        self.assertNotIn("activity", (await self.get())["exchanges"][0])
        stopped = await self.client.delete(self.base + "/requests/r1", params={"side_chat_id": first["side_chat_id"]})
        self.assertEqual(stopped.status_code, 200)
        self.assertEqual((await self.get("second"))["exchanges"][0]["status"], "running")
        await self.finish("two")
        second = await self.get("second")
        await self.send(second, "r3", "follow-up")
        self.assertEqual(self.calls[-1][2], [{"question": "two", "response": "answer: two"}])
        self.assertEqual(self.calls[-1][0], self.calls[1][0])
        await self.finish("follow-up")
        self.assertEqual((await self.get())["exchanges"][0]["status"], "cancelled")

    async def test_clear_only_selected_chat_and_fences_late_requests_and_progress(self):
        first, second = await self.get(), await self.create()
        await self.send(first, "r1", "one")
        await self.send(second, "r2", "two")
        cleared = await self.client.delete(self.base + "/second")
        self.assertEqual(cleared.status_code, 200, cleared.text)
        replacement = cleared.json()
        self.assertNotEqual(replacement["side_chat_id"], "second")
        self.assertEqual(replacement["conversation_id"], second["conversation_id"])
        self.assertEqual((await self.get())["exchanges"][0]["status"], "running")
        await self.progress["two"]([{"id": "late", "kind": "answer", "text": "late", "status": "running"}])
        again = await self.client.delete(self.base + "/second")
        self.assertEqual(again.json()["side_chat_id"], replacement["side_chat_id"])
        stale = await self.client.post(self.base, json={"request_id": "late", "question": "late",
                                                       "side_chat_id": "second"})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual((await self.get(replacement["side_chat_id"]))["exchanges"], [])
        listing = (await self.client.get(self.base + "s")).json()["side_chats"]
        self.assertEqual([chat["side_chat_id"] for chat in listing], [first["side_chat_id"], replacement["side_chat_id"]])
        await self.finish("one")

    async def test_delete_running_tab_retires_only_its_work_and_fences_replays(self):
        first, second = await self.get(), await self.create()
        await self.send(first, "r1", "keep working")
        await self.send(second, "r2", "remove this")
        url = self.base + "s/second/conversation"
        denied = await self.client.delete(url, headers={"x-agentsdock-token": "other"})
        self.assertEqual(denied.status_code, 404)
        result = await self.client.delete(url)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["side_chats"], [await self.get(first["side_chat_id"])])
        self.assertEqual(result.json()["side_chats"][0]["exchanges"][0]["status"], "running")
        self.assertFalse(self.handles[0].closed)
        self.assertTrue(self.handles[1].closed)
        self.assertIn(self.handles[1].marker, self.runtime.provider_thread_ids())
        self.assertEqual(self.notices[-1]["type"], "side_chat_updated")
        self.assertNotIn("side_chat_id", self.notices[-1])
        notices = len(self.notices)
        await self.progress["remove this"]([{"id": "late", "kind": "answer", "text": "gone"}])
        self.assertEqual(len(self.notices), notices)
        await self.finish("keep working")
        await self.runtime.close()
        self.assertEqual((await self.client.get(self.base + "s/second")).status_code, 410)
        replay = await self.client.post(self.base + "s", json={"side_chat_id": "second"})
        self.assertEqual(replay.status_code, 410)
        late = await self.client.post(self.base, json={"request_id": "r2", "question": "remove this", "side_chat_id": "second"})
        self.assertEqual(late.status_code, 409)
        self.assertEqual((await self.client.delete(url)).json()["side_chats"], [await self.get()])
        self.assertEqual(len(self.calls), 2)

    async def test_delete_default_selects_surviving_running_sibling_and_last_delete_replaces_slot(self):
        first, second = await self.get(), await self.create()
        await self.send(first, "r1", "first")
        await self.send(second, "r2", "second")
        second = await self.get("second")
        removed = await self.client.delete(self.base + "s/" + first["side_chat_id"] + "/conversation")
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json()["side_chats"], [second])
        self.assertTrue(self.handles[0].closed)
        self.assertFalse(self.handles[1].closed)
        self.assertEqual(await self.get(), second)
        await self.finish("second")
        await self.runtime.close()
        self.assertEqual((await self.get())["side_chat_id"], "second")
        removed_last = await self.client.delete(self.base + "s/second/conversation")
        self.assertEqual(removed_last.status_code, 200, removed_last.text)
        [blank] = removed_last.json()["side_chats"]
        self.assertEqual(blank["exchanges"], [])
        self.assertNotIn(blank["side_chat_id"], {first["side_chat_id"], second["side_chat_id"]})
        self.assertNotIn(blank["conversation_id"], {first["conversation_id"], second["conversation_id"]})
        self.assertEqual(await self.get(), blank)
        self.assertEqual((await self.client.delete(self.base + "s/second/conversation")).json()["side_chats"], [blank])
        cleared = await self.client.delete(self.base + "/" + blank["side_chat_id"])
        self.assertEqual(cleared.json()["conversation_id"], blank["conversation_id"])

    async def test_two_clients_delete_same_generation_while_third_lists(self):
        owner = hashlib.sha256(b"owner").hexdigest()
        default, second = await self.get(), await self.create()
        for target in (second, default):
            chat_id = target["side_chat_id"]
            key = self.runtime.synced.store.key_for_id(owner, "main", chat_id)
            before = (await self.client.get(self.base + "s")).json()["side_chats"]
            looked_up = asyncio.Event()
            counts = 0
            lookup = self.runtime.synced.store.key_for_id

            def seen(*args):
                nonlocal counts
                counts += 1
                if counts == 2:
                    looked_up.set()
                return lookup(*args)

            async with self.runtime.synced._lock(key):
                with patch.object(self.runtime.synced.store, "key_for_id", side_effect=seen):
                    deletes = [asyncio.create_task(self.client.delete(self.base + "s/" + chat_id + "/conversation"))
                               for _ in range(2)]
                    await asyncio.wait_for(looked_up.wait(), 2)
                listing = asyncio.create_task(self.client.get(self.base + "s"))
                await asyncio.sleep(0)
            left, right, listed = await asyncio.gather(*deletes, listing)
            self.assertEqual(left.status_code, 200, left.text)
            self.assertEqual(right.status_code, 200, right.text)
            self.assertEqual(left.json(), right.json())
            self.assertEqual(listed.status_code, 200, listed.text)
            after = left.json()["side_chats"]
            self.assertIn(listed.json()["side_chats"], (before, after))
            self.assertNotIn(chat_id, [chat["side_chat_id"] for chat in after])

    async def test_provider_finishing_open_after_deletion_is_closed_exactly_once(self):
        from unittest.mock import AsyncMock
        second = await self.create()
        started = asyncio.Event()
        handle = AsyncMock()

        async def open_native(session, **options):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                # Model a native opener that finishes allocating despite cancellation.
                return handle

        self.runtime.synced.native_factory = open_native
        result = await self.client.post(self.base, json={"request_id": "r2", "question": "opening",
                                                        "side_chat_id": second["side_chat_id"]})
        self.assertEqual(result.status_code, 202, result.text)
        await asyncio.wait_for(started.wait(), 2)
        deleted = await self.client.delete(self.base + "s/second/conversation")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        handle.ask.assert_not_awaited()
        handle.close.assert_awaited_once()
        self.assertFalse(self.runtime.synced.handles)
        self.assertFalse(self.runtime.synced.tasks)

    async def test_local_and_provider_delete_have_distinct_receipts_and_parent_ownership(self):
        await self.get()
        await self.create("local-tab")
        await self.create("provider-tab")
        owner = hashlib.sha256(b"owner").hexdigest()
        runtime = self.runtime.synced
        native = runtime.delete_native_forks = AsyncMock()
        for chat_id in ("local-tab", "provider-tab"):
            document = runtime.store.load(owner, "main", chat_id)
            document["_provider_state"] = {"backend": "codex", "parent_id": "parent", "codex": {"thread_id": chat_id + "-fork"}}
            runtime.store.save(owner, "main", document, chat_key=chat_id)
        url = self.base + "s/local-tab/conversation/"
        self.assertEqual((await self.client.delete(url + "weird")).status_code, 400)
        self.assertEqual((await self.client.delete(url + "local")).status_code, 200)
        self.assertEqual((await self.client.delete(url + "local")).status_code, 200)
        self.assertEqual((await self.client.delete(url + "provider")).status_code, 409)
        native.assert_not_awaited()
        url = self.base + "s/provider-tab/conversation/"
        self.assertEqual((await self.client.delete(url + "provider")).status_code, 200)
        self.assertEqual((await self.client.delete(url + "provider")).status_code, 200)
        native.assert_awaited_once_with("main", {"provider-tab-fork": "parent"})
        self.assertEqual((await self.client.delete(url + "local")).status_code, 409)
        runtime.store.close()
        self.assertEqual(self.runtime.session_codex_forks("main"), {"local-tab-fork": "parent"})
        self.assertEqual(self.runtime.session_codex_forks("other"), {})
        self.runtime.delete_history("main")
        self.assertEqual(self.runtime.session_codex_forks("main"), {})

    async def test_tab_reports_and_preserves_all_native_forks_when_provider_binding_changes(self):
        await self.get()
        tab = await self.create("switched")
        self.assertNotIn("has_codex_forks", tab)
        runtime = self.runtime.synced
        owner = hashlib.sha256(b"owner").hexdigest()
        key = runtime.store.key_for_id(owner, "main", "switched")
        first = {"backend": "codex", "parent_id": "parent-one", "codex": {"thread_id": "fork-one"}}
        second = {"backend": "codex", "parent_id": "parent-two", "codex": {"thread_id": "fork-two"}}
        claude = {"backend": "claude", "parent_id": "claude-parent"}
        await runtime._provider_state(key, "switched", first)
        opened = await self.get("switched")
        self.assertIs(opened["has_codex_forks"], True)
        self.assertEqual(opened["revision"], tab["revision"] + 1)
        self.assertEqual(self.notices[-1]["revision"], opened["revision"])
        await runtime._provider_state(key, "switched", first)
        await runtime._provider_state(key, "switched", second)
        await runtime._provider_state(key, "switched", claude)
        runtime.store.close()
        self.assertEqual(await self.get("switched"), opened)
        self.assertEqual(runtime.store.load(*key)["_provider_state"], claude)
        forks = {"fork-one": "parent-one", "fork-two": "parent-two"}
        self.assertEqual(self.runtime.session_codex_forks("main"), forks)
        runtime.delete_native_forks = AsyncMock()
        url = self.base + "s/switched/conversation/provider"
        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 200, response.text)
        runtime.delete_native_forks.assert_awaited_once_with("main", forks)

    async def test_delayed_fork_after_local_delete_remains_attributable_to_its_parent(self):
        target = await self.create("target")
        runtime = self.runtime.synced
        runtime.delete_native_forks = AsyncMock()
        owner = hashlib.sha256(b"owner").hexdigest()
        key = runtime.store.key_for_id(owner, "main", target["side_chat_id"])
        url = self.base + "s/target/conversation/local"
        self.assertEqual((await self.client.delete(url)).status_code, 200)
        with self.assertRaises(side.SideQuestionError):
            await runtime._provider_state(key, target["side_chat_id"], {"parent_id": "parent", "codex": {"thread_id": "late-fork"}})
        self.assertEqual(self.runtime.session_codex_forks("main"), {"late-fork": "parent"})
        runtime.delete_native_forks.assert_not_awaited()

    async def test_stale_delete_after_clear_and_delete_on_storage_failure(self):
        first = await self.get()
        await self.send(first, "r1", "first")
        url = self.base + "s/" + first["side_chat_id"] + "/conversation"
        with patch.object(self.runtime.synced.store, "delete_conversation", side_effect=sqlite3.OperationalError("full")):
            result = await self.client.delete(url)
        self.assertEqual(result.status_code, 503)
        self.assertFalse(self.handles[0].closed)
        self.assertEqual((await self.get())["exchanges"][0]["status"], "running")
        cleared = await self.client.delete(self.base + "/" + first["side_chat_id"])
        self.assertEqual((await self.client.delete(url)).status_code, 409)
        self.assertEqual(await self.get(), cleared.json())
        current_url = self.base + "s/" + cleared.json()["side_chat_id"] + "/conversation"
        deleted = await self.client.delete(current_url)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        [blank] = deleted.json()["side_chats"]
        self.assertNotEqual(blank["conversation_id"], first["conversation_id"])
        await self.runtime.close()
        self.assertEqual(await self.get(), blank)
        self.assertEqual((await self.client.delete(url)).json()["side_chats"], [blank])

    async def test_provider_delete_retries_after_restart_preserves_siblings_and_cleared_generation(self):
        owner = hashlib.sha256(b"owner").hexdigest()
        kept = await self.get()
        await self.create("target")
        store = self.runtime.synced.store
        def bind(child):
            row = store.load(owner, "main", "target")
            row["_provider_state"] = {"backend": "codex", "parent_id": "main-native", "codex": {"thread_id": child}}
            store.save(owner, "main", row, chat_key="target")
        bind("first-fork")
        next_generation = (await self.client.delete(self.base + "/target")).json()["side_chat_id"]
        bind("second-fork")
        remove = self.runtime.synced.delete_native_forks = AsyncMock(side_effect=RuntimeError("upstream details"))
        url = self.base + "s/" + next_generation + "/conversation"
        failure = await self.client.delete(url)
        self.assertEqual(failure.status_code, 502)
        self.assertNotIn("upstream", failure.text)
        self.assertEqual((await self.get(next_generation))["side_chat_id"], next_generation)
        self.assertEqual((await self.get())["side_chat_id"], kept["side_chat_id"])
        remove.assert_awaited_once_with("main", {"first-fork": "main-native", "second-fork": "main-native"})
        await self.runtime.close()
        self.runtime.synced = side.SyncedSideChats(self.path, native_factory=self.factory,
                                                  delete_native_forks=AsyncMock(), notify=self.notify)
        self.assertEqual((await self.client.delete(url)).status_code, 200)
        self.runtime.synced.delete_native_forks.assert_awaited_once_with("main", {"first-fork": "main-native", "second-fork": "main-native"})
        self.assertEqual((await self.client.delete(url)).status_code, 200)
        self.assertEqual(self.runtime.synced.delete_native_forks.await_count, 1)

    async def test_clear_recovers_after_failed_delete_without_resuming_a_partly_deleted_fork(self):
        owner = hashlib.sha256(b"owner").hexdigest()
        await self.get()
        await self.create("retry")
        runtime = self.runtime.synced
        document = runtime.store.load(owner, "main", "retry")
        document["_provider_state"] = {"backend": "codex", "parent_id": "parent", "codex": {"thread_id": "uncertain"}}
        runtime.store.save(owner, "main", document, chat_key="retry")
        runtime.delete_native_forks = AsyncMock(side_effect=RuntimeError("failure"))
        self.assertEqual((await self.client.delete(self.base + "s/retry/conversation")).status_code, 502)
        self.assertEqual((await self.client.post(self.base, json={"request_id": "new", "side_chat_id": "retry",
                                                                "question": "keep working"})).status_code, 409)
        cleared = await self.client.delete(self.base + "/retry")
        self.assertEqual(cleared.status_code, 200)
        new_id = cleared.json()["side_chat_id"]
        document = runtime.store.load(owner, "main", "retry")
        self.assertIsNone(document["_provider_state"])
        self.assertNotIn("_deleting_native", document)
        runtime.delete_native_forks = AsyncMock()
        self.assertEqual((await self.client.delete(self.base + f"s/{new_id}/conversation")).status_code, 200)
        runtime.delete_native_forks.assert_awaited_once_with("main", {"uncertain": "parent"})

    async def test_late_fork_id_after_clear_is_only_retained_for_later_delete(self):
        owner = hashlib.sha256(b"owner").hexdigest()
        await self.get()
        await self.create("race")
        cleared = (await self.client.delete(self.base + "/race")).json()
        runtime = self.runtime.synced
        state = {"backend": "codex", "parent_id": "parent", "codex": {"thread_id": "late-fork"}}
        with self.assertRaises(side.SideQuestionError):
            await runtime._provider_state((owner, "main", "race"), "race", state)
        self.assertIsNone(runtime.store.load(owner, "main", "race")["_provider_state"])
        snapshot = await self.get(cleared["side_chat_id"])
        self.assertIs(snapshot["has_codex_forks"], True)
        self.assertEqual(snapshot["revision"], cleared["revision"] + 1)
        self.assertIn("late-fork", runtime.store.provider_thread_ids())
        runtime.delete_native_forks = AsyncMock()
        url = self.base + "s/" + cleared["side_chat_id"] + "/conversation"
        self.assertEqual((await self.client.delete(url)).status_code, 200)
        runtime.delete_native_forks.assert_awaited_once_with("main", {"late-fork": "parent"})

    async def test_claude_side_question_and_empty_tab_have_no_native_fork(self):
        await self.get()
        await self.create("claude")
        owner = hashlib.sha256(b"owner").hexdigest()
        store = self.runtime.synced.store
        doc = store.load(owner, "main", "claude")
        doc["_provider_state"] = {"backend": "claude", "parent_id": "parent-claude-session"}
        store.save(owner, "main", doc, chat_key="claude")
        self.assertNotIn("has_codex_forks", await self.get("claude"))
        self.runtime.synced.delete_native_forks = AsyncMock()
        self.assertEqual((await self.client.delete(self.base + "s/claude/conversation")).status_code, 200)
        self.runtime.synced.delete_native_forks.assert_not_awaited()

    async def test_stop_before_extra_chat_post_and_request_ids_cannot_cross_chats(self):
        first, second = await self.get(), await self.create()
        stopped = await self.client.delete(self.base + "/requests/late", params={"side_chat_id": "second"})
        self.assertEqual(stopped.json()["side_chat_id"], "second")
        late = await self.client.post(self.base, json={"request_id": "late", "question": "late", "side_chat_id": "second"})
        self.assertEqual(late.status_code, 409)
        await self.send(first, "r1", "one")
        wrong = await self.client.delete(self.base + "/requests/r1", params={"side_chat_id": "second"})
        self.assertEqual(wrong.status_code, 409)
        retry = await self.client.post(self.base, json={"request_id": "r1", "question": "one", "side_chat_id": "second"})
        self.assertEqual(retry.status_code, 409)
        await self.finish("one")
        self.assertEqual((await self.get("second"))["exchanges"], [])

    async def test_restart_retains_each_native_reference_and_history(self):
        first, second = await self.get(), await self.create()
        await self.send(first, "r1", "one")
        await self.send(second, "r2", "two")
        await self.finish("one")
        await self.finish("two")
        markers = [call[0] for call in self.calls]
        await self.runtime.close()
        second = await self.get("second")
        await self.send(second, "r3", "resumed")
        self.assertEqual(self.calls[-1][0], markers[1])
        self.assertEqual(self.calls[-1][2], [{"question": "two", "response": "answer: two"}])
        self.assertEqual((await self.get())["exchanges"][0]["answer"], "answer: one")
        self.assertEqual(self.runtime.provider_thread_ids(), set(markers))
        await self.finish("resumed")

    async def test_extra_chat_clear_retires_only_its_provider_when_storage_fails(self):
        first, second = await self.get(), await self.create()
        await self.send(first, "r1", "one")
        await self.send(second, "r2", "two")
        with patch.object(self.runtime.synced.store, "save", side_effect=OSError("disk unavailable")):
            result = await self.client.delete(self.base + "/second")
        self.assertEqual(result.status_code, 503)
        self.assertFalse(self.handles[0].closed)
        self.assertTrue(self.handles[1].closed)
        listing = (await self.client.get(self.base + "s")).json()["side_chats"]
        self.assertEqual(listing[0]["exchanges"][0]["status"], "running")
        self.assertEqual(listing[1]["exchanges"], [])
        self.assertNotEqual(listing[1]["side_chat_id"], second["side_chat_id"])
        await self.finish("one")

    async def test_startup_recovers_unfinished_extra_chat_without_resending(self):
        owner = hashlib.sha256(b"owner").hexdigest()
        store = side.SideChatStore(self.path)
        default = store.load(owner, "main")
        document = store.create(owner, "main", "second")
        exchange = {"request_id": "unfinished", "question": "accepted", "status": "running"}
        document["exchanges"].append(exchange)
        store.save(owner, "main", document, chat_key="second", receipt=exchange)
        store.close()
        restored = await self.get("second")
        self.assertEqual(restored["exchanges"][0]["status"], "interrupted")
        self.assertEqual(restored["last_request_id"], "unfinished")
        self.assertEqual((await self.get())["side_chat_id"], default["side_chat_id"])
        self.assertEqual(self.calls, [])

    async def test_existing_singleton_database_migrates_without_replacing_context(self):
        owner = hashlib.sha256(b"owner").hexdigest()
        original = {"session_id": "main", "side_chat_id": "existing", "revision": 4,
                    "exchanges": [{"request_id": "old", "question": "old question", "answer": "old answer", "status": "completed"}],
                    "last_request_id": "old", "_provider_state": {"backend": "codex", "codex": {"thread_id": "existing-native"}}}
        with closing(sqlite3.connect(self.path)) as database:
            database.execute("CREATE TABLE chats (owner TEXT, session TEXT, document TEXT NOT NULL, PRIMARY KEY(owner, session))")
            database.execute("INSERT INTO chats VALUES(?,?,?)", (owner, "main", json.dumps(original)))
            database.commit()
        restored = await self.get()
        self.assertEqual(restored, {**{key: value for key, value in original.items() if not key.startswith("_")},
                                    "conversation_id": "default", "has_codex_forks": True})
        await self.create()
        await self.send(restored, "new", "after migration")
        self.assertEqual(self.calls[-1][0], "existing-native")
        self.assertEqual(self.calls[-1][2], [{"question": "old question", "response": "old answer"}])
        await self.finish("after migration")


if __name__ == "__main__":
    unittest.main()
