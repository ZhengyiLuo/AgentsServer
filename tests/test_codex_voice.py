"""Voice WS boundary with synthetic chats and a local, in-memory Codex transport."""
import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.testclient import TestClient

import agent_server as server
import codex_voice
from codex_app_server import CodexAppServerManager, CodexAppServerRequestError


TOKEN = "test-token"
PROTOCOLS = [codex_voice.PROTOCOL, "agentsdock-token." + base64.urlsafe_b64encode(TOKEN.encode()).decode().rstrip("=")]
URL = "/api/sessions/chat/voice/ws"
SDP = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"


class VoiceAuthorizationTests(unittest.TestCase):
    def test_only_native_token_protocol_can_negotiate_voice(self):
        client = TestClient(server.app)
        with patch.object(server, "AGENT_TOKEN", TOKEN):
            for protocols, headers, suffix in (
                (PROTOCOLS[:1], {}, ""), (PROTOCOLS[1:], {}, ""),
                (PROTOCOLS + PROTOCOLS[1:], {}, ""), (PROTOCOLS, {"Origin": "https://example.org"}, ""),
                (PROTOCOLS, {"Sec-Fetch-Mode": "websocket"}, ""),
                (PROTOCOLS, {"Authorization": "Bearer " + TOKEN}, ""), (PROTOCOLS, {}, "?token=" + TOKEN),
            ):
                with self.subTest(headers=headers, protocols=protocols, suffix=suffix), self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(URL + suffix, subprotocols=protocols, headers=headers):
                        self.fail("Invalid voice connection accepted")
            with patch.object(server.STORE, "sessions", {"chat": {"id": "chat", "backend": "codex"}}):
                with client.websocket_connect(URL, subprotocols=PROTOCOLS) as ws:
                    self.assertEqual(ws.accepted_subprotocol, codex_voice.PROTOCOL)
                    ws.send_json({"type": "start", "sdp": SDP + "m=video 9 UDP/TLS/RTP/SAVPF 122\r\n"})
                    self.assertEqual(ws.receive_json()["type"], "error")
        self.assertFalse(server.VOICE_SESSIONS)


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session = {
            "backend": "codex", "id": "chat", "cwd": str(self.root), "codex_thread_id": "thread",
            "codex_sandbox_mode": "read-only", "codex_approval_policy": "on-request",
            "provider_account_id": "personal",
        }
        self.manager = CodexAppServerManager("unused", cwd=str(self.root), env_factory=dict)
        self.manager._agentsdock_account_id = "personal"
        self.manager._agentsdock_route_key = "account:personal"
        self.manager._agentsdock_provider_revision = None
        self.manager.client._generation = 3
        self.manager.client._loaded_threads.add("thread")
        self.manager.client._initialized = True
        self.manager.client._proc = Mock(returncode=None)
        self.manager.client._reader_task = Mock()
        self.manager.client._reader_task.done.return_value = False
        self.manager.add_notification_handler(server.project_codex_notification)
        self.manager.start = AsyncMock()
        self.manager.client._request_connected = AsyncMock(side_effect=self.request)
        self.requested = []
        self.queued = asyncio.Queue()
        self.sent = asyncio.Queue()
        self.queued.put_nowait({"type": "websocket.connect"})
        self.send({"type": "start", "sdp": SDP})
        self.events = []
        self.enterContext(patch.object(server.STORE, "sessions", {"chat": self.session}))
        for key, value in {
            "AGENT_TOKEN": TOKEN, "CODEX_TRANSPORT": server.CODEX_TRANSPORT_APP_SERVER,
            "CODEX_APP_SERVER_MANAGER": None, "CODEX_CUSTOM_APP_SERVER_MANAGERS": {"account:personal": self.manager},
            "CODEX_RETIRED_APP_SERVER_MANAGERS": [], "CODEX_SESSION_APP_SERVER_MANAGERS": {"chat": self.manager},
            "CODEX_INTERACTIVE_CONTROL_THREAD_COUNTS": {}, "CODEX_INTERACTIVE_CONTROL_THREADS": set(),
            "VOICE_SESSIONS": {}, "CODEX_THREAD_SESSION_INDEX": {"thread": "chat"},
            "CODEX_APP_SERVER_THREAD_PIN_COUNTS": {}, "CODEX_APP_SERVER_PINNED_THREADS": set(),
            "CODEX_NATIVE_ACTION_TASKS": {}, "CODEX_CONTROL_TERMINAL_FENCES": {},
            "SERVER_MAINTENANCE_SESSIONS": set(), "ACTIVE": {}, "BUSY_SESSIONS": set(), "CURRENT_TURNS": {},
            "prepare_codex_login_turn": AsyncMock(), "codex_runtime_settings": Mock(return_value=("chosen", "low", None)),
            "codex_app_server_manager": AsyncMock(return_value=self.manager),
            "ensure_codex_app_server_thread": AsyncMock(side_effect=self.ensure_thread),
            "managed_server_update_admission_blocker": Mock(return_value=None),
            "managed_server_update_blocker": Mock(return_value=None),
            "touch_codex_app_server_thread": AsyncMock(), "schedule_codex_subagent_limit_application": Mock(),
            "append_event": AsyncMock(side_effect=lambda sid, kind, body: self.events.append((sid, kind, body))),
            "schedule_next_queued_turn": Mock(), "schedule_codex_manager_drain": Mock(),
        }.items():
            self.enterContext(patch.object(server, key, value))

    async def ensure_thread(self, manager, sid, session, cwd):
        self.assertIs(manager, self.manager)
        self.assertEqual(session["provider_account_id"], "personal")
        session["codex_thread_id"] = "thread"
        await server.pin_codex_app_server_thread("thread", manager)
        return "thread", "instructions"

    def emit(self, method, thread="thread", **params):
        self.manager.client._route_notification({"method": method, "params": {"threadId": thread, **params}})

    async def request(self, method, params, **options):
        self.assertTrue(options["before_send"]())
        self.assertEqual(params["threadId"], "thread")
        self.requested.append(method)
        if method == "thread/settings/update":
            self.assertEqual(params["sandboxPolicy"], {"type": "readOnly"})
            self.assertEqual(params["approvalPolicy"], "on-request")
            self.assertEqual(params["model"], "chosen")
        if method == "thread/realtime/start":
            self.assertEqual(params["version"], "v3")
            self.assertEqual(params["transport"], {"type": "webrtc", "sdp": SDP})
            self.emit("thread/realtime/sdp", "unrelated", sdp="not ours")
            self.emit("thread/realtime/sdp", sdp="answer")
        if method == "thread/realtime/stop":
            self.emit("thread/realtime/closed")
        return {}

    def send(self, frame):
        self.queued.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})

    async def frame(self):
        result = await asyncio.wait_for(self.sent.get(), 2)
        return json.loads(result["text"])

    async def start(self):
        ws = WebSocket({"type": "websocket", "headers": [(b"sec-websocket-protocol", ", ".join(PROTOCOLS).encode())],
                        "query_string": b""}, self.queued.get, self.sent.put)
        self.task = asyncio.create_task(server.session_voice(ws, "chat"))
        self.assertEqual((await asyncio.wait_for(self.sent.get(), 2))["subprotocol"], codex_voice.PROTOCOL)
        return await self.frame()

    async def finish(self):
        await asyncio.wait_for(self.task, 2)
        self.assertFalse(server.VOICE_SESSIONS)
        self.assertFalse(server.SERVER_MAINTENANCE_SESSIONS)
        self.assertFalse(server.CODEX_APP_SERVER_THREAD_PIN_COUNTS)
        self.assertFalse(server.CODEX_INTERACTIVE_CONTROL_THREADS)
        self.assertFalse(self.manager.client._subscriptions)

    async def test_new_chat_selected_account_captions_and_stop(self):
        self.session.pop("codex_thread_id")
        self.assertEqual(await self.start(), {"type": "answer", "sdp": "answer"})
        self.assertFalse(server.BUSY_SESSIONS)
        self.assertTrue(server.codex_request_is_interactive("chat", "thread"))
        self.emit("thread/realtime/item/transcript/delta", itemId="double", delta="skip")
        self.emit("thread/realtime/transcript/delta", role="user", delta="Hi")
        self.emit("thread/realtime/transcript/delta", role="assistant", delta="Hello")
        self.emit("thread/realtime/transcript/done", role="user", text="Hi there")
        self.emit("thread/realtime/transcript/done", role="assistant", text="Hello there")
        first, other, final, reply = [await self.frame() for _ in range(4)]
        self.assertEqual([first["text"], final["text"], reply["text"]], ["Hi", "Hi there", "Hello there"])
        self.assertFalse(first["final"])
        self.assertTrue(final["final"])
        self.assertNotEqual(first["item_id"], other["item_id"])
        self.assertEqual(first["item_id"], final["item_id"])
        self.assertEqual(other["item_id"], reply["item_id"])
        self.send({"type": "stop"})
        self.assertEqual(await self.frame(), {"type": "closed"})
        await self.finish()
        self.assertEqual(self.requested, ["thread/settings/update", "thread/realtime/start", "thread/realtime/stop"])
        self.assertEqual(self.events, [])

    async def test_running_chat_disconnect_does_not_interrupt_or_rebind(self):
        owner = {"backend": "codex", "transport": server.CODEX_TRANSPORT_APP_SERVER, "provider_thread_id": "thread",
                 "provider_turn_id": "work", "run_id": "run"}
        server.BUSY_SESSIONS.add("chat")
        server.ACTIVE["chat"] = owner
        self.assertEqual((await self.start())["type"], "answer")
        self.emit("thread/realtime/itemAdded", item={"type": "handoff_request"})
        self.emit("item/started", item={"type": "userMessage"}, turnId="work")
        self.queued.put_nowait({"type": "websocket.disconnect"})
        await self.finish()
        server.ensure_codex_app_server_thread.assert_not_called()
        self.assertIs(server.ACTIVE["chat"], owner)
        self.assertEqual(owner["provider_turn_id"], "work")
        self.assertEqual(self.requested[-1], "thread/realtime/stop")
        self.assertNotIn("turn/interrupt", self.requested)

    async def test_delegation_owns_approval_and_remains_stoppable_after_call(self):
        self.assertEqual((await self.start())["type"], "answer")
        self.emit("thread/realtime/itemAdded", item={
            "type": "handoff_request", "input_transcript": "Read the fixture",
            "active_transcript": [{"role": "assistant", "text": "internal"},
                                  {"role": "user", "text": " Read the fixture "}],
        })
        self.emit("turn/started", turn={"id": "voice-turn"})
        self.emit("item/completed", item={"id": "a", "type": "agentMessage", "text": "Result"}, turnId="voice-turn")
        await self.manager.wait_for_notification_handler(server.project_codex_notification, "thread")
        self.send({"type": "stop"})
        await self.task
        active = server.ACTIVE["chat"]
        self.assertEqual(active["provider_turn_id"], "voice-turn")
        self.assertTrue(active["provider_turn_ready"])
        self.assertTrue(server.codex_request_is_interactive("chat", "thread"))
        self.assertEqual(server.CODEX_APP_SERVER_THREAD_PIN_COUNTS, {"thread": 1})
        self.emit("turn/completed", turn={"id": "voice-turn", "status": "completed"})
        await asyncio.wait_for(active["owner_task"], 2)
        await self.finish()
        self.assertFalse(server.ACTIVE)
        self.assertFalse(server.BUSY_SESSIONS)
        self.assertEqual([kind for _, kind, _ in self.events], ["turn_started", "assistant_text", "turn_finished"])
        self.assertNotIn("internal", repr(self.events))
        self.assertEqual(self.events[0][2]["prompt"], "Read the fixture")
        self.assertTrue(self.events[0][2]["provider_user_authored"])

    async def test_chat_stop_interrupts_only_the_delegated_turn(self):
        self.assertEqual((await self.start())["type"], "answer")
        self.emit("thread/realtime/itemAdded", item={
            "type": "handoff_request", "input_transcript": "internal",
            "active_transcript": [{"role": "assistant", "text": "internal"}],
        })
        self.emit("turn/started", turn={"id": "delegated"})
        await self.manager.wait_for_notification_handler(server.project_codex_notification, "thread")

        async def interrupt(method, params):
            self.assertEqual((method, params), ("turn/interrupt", {"threadId": "thread", "turnId": "delegated"}))
            self.emit("turn/completed", turn={"id": "delegated", "status": "interrupted"})

        self.assertNotIn("prompt", self.events[0][2])
        self.manager.request = AsyncMock(side_effect=interrupt)
        self.manager.get_thread_goal = AsyncMock(return_value=None)
        with patch.object(server, "revoke_cross_chat_capability", AsyncMock()):
            result = await asyncio.wait_for(server.stop_turn(
                "chat", cascade_codex_subagents=False, pause_queued_turns_on_stop=False,
                preserve_active_goal=True, require_provider_turn_ready=True,
            ), 2)
        self.assertTrue(result["ok"])
        self.assertTrue(result["native_interrupt"])
        self.assertTrue(result["stopped"])
        self.assertFalse(result.get("goal_fenced"))
        self.assertFalse(server.ACTIVE)
        self.assertFalse(self.task.done())
        self.assertEqual(server.CODEX_APP_SERVER_THREAD_PIN_COUNTS, {"thread": 1})
        self.send({"type": "stop"})
        await self.finish()

    async def test_custom_account_is_never_routed_to_default(self):
        self.session["codex_provider"] = "custom"
        self.assertEqual((await self.start())["type"], "error")
        await self.finish()
        server.codex_app_server_manager.assert_not_called()
        self.assertFalse(self.requested)

    async def test_wrong_manager_cannot_negotiate(self):
        self.manager._agentsdock_account_id = None
        self.assertEqual((await self.start())["type"], "error")
        await self.finish()
        self.assertFalse(self.requested)

    async def test_native_error_is_sanitized_and_releases_call(self):
        self.assertEqual((await self.start())["type"], "answer")
        self.emit("thread/realtime/error", message="private transcript or credential")
        error = await self.frame()
        self.assertEqual(error["type"], "error")
        self.assertNotIn("private", repr(error))
        await self.finish()
        self.assertEqual(self.requested[-1], "thread/realtime/stop")

    async def test_explicitly_rejected_start_never_stops_existing_native_call(self):
        self.manager.client._request_connected.side_effect = [{}, CodexAppServerRequestError("thread/realtime/start", "secret")]
        result = await self.start()
        self.assertEqual(result["type"], "error")
        self.assertNotIn("secret", str(result))
        await self.finish()
        self.assertEqual(self.manager.client._request_connected.await_count, 2)

    async def test_stop_does_not_cross_a_provider_restart(self):
        self.assertEqual((await self.start())["type"], "answer")
        self.manager.client._generation += 1
        self.send({"type": "stop"})
        await self.finish()
        self.assertNotIn("thread/realtime/stop", self.requested)

    async def test_account_voice_settings_are_explicit_bound_and_minimal(self):
        writes = []
        selected = "alpha"

        async def rpc(method, params, **kwargs):
            nonlocal selected
            self.assertTrue(kwargs["before_send"]())
            if method == "account/voiceSettings/read":
                return {"selected": selected, "voices": [
                    {"voice": key, "name": key.title(), "previewUrl": "private"} for key in ("alpha", "beta")
                ]}
            self.assertEqual(method, "account/voiceSettings/write")
            writes.append(params)
            selected = params["voice"]
            return {}

        self.manager.client._request_connected.side_effect = rpc
        url = "/api/sessions/chat/voice/settings"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost",
                                     headers={"X-AgentsDock-Token": TOKEN}) as client:
            self.assertEqual((await client.get(url, headers={"Origin": "https://invalid"})).status_code, 403)
            self.assertEqual((await client.post(url, json={"voice": "beta", "account": "default"})).status_code, 400)
            result = await client.get(url)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertEqual(result.json(), {"selected": "alpha", "voices": [
                {"id": "alpha", "name": "Alpha"}, {"id": "beta", "name": "Beta"},
            ]})
            self.assertEqual((await client.post(url, json={"voice": "unknown"})).status_code, 409)
            self.assertFalse(writes)
            updated = await asyncio.gather(*(client.post(url, json={"voice": "beta"}) for _ in range(2)))
            self.assertEqual([r.json()["selected"] for r in updated], ["beta", "beta"])
            self.assertEqual(writes, [{"voice": "beta"}])
            self.session["codex_provider"] = "custom"
            self.assertEqual((await client.post(url, json={"voice": "alpha"})).status_code, 409)
            self.assertEqual(len(writes), 1)
        self.assertTrue(all(c.args[0] is self.session for c in server.codex_app_server_manager.await_args_list))
        server.ensure_codex_app_server_thread.assert_not_called()

    async def test_settings_reject_account_change_after_read(self):
        async def changed(method, params, **options):
            self.assertTrue(options["before_send"]())
            self.manager.client._account_epoch += 1
            return {"selected": "alpha", "voices": [{"voice": "beta", "name": "Beta"}]}
        self.manager.client._request_connected.side_effect = changed
        with self.assertRaises(codex_voice.VoiceError):
            await codex_voice.account_settings(self.manager, lambda: True, "beta")
        self.assertEqual(self.manager.client._request_connected.await_count, 1)

    async def test_simultaneous_call_rejected_without_stopping_first(self):
        self.assertEqual((await self.start())["type"], "answer")
        first = self.task
        ws = WebSocket({"type": "websocket", "headers": [(b"sec-websocket-protocol", ", ".join(PROTOCOLS).encode())],
                        "query_string": b""}, AsyncMock(return_value={"type": "websocket.connect"}), self.sent.put)
        await server.session_voice(ws, "chat")
        self.assertIs(server.VOICE_SESSIONS["chat"], first)
        self.assertEqual((await self.sent.get())["type"], "websocket.accept")
        self.assertEqual((await self.frame())["type"], "error")
        await server.close_voice_session("chat")
        self.assertEqual(self.requested.count("thread/realtime/stop"), 1)
        self.assertFalse(server.VOICE_SESSIONS)

    async def test_disconnect_during_start_stops_only_original_connection(self):
        sent = asyncio.Event()

        async def pending(method, params, **options):
            if method == "thread/realtime/start":
                self.assertTrue(options["before_send"]())
                sent.set()
                await asyncio.Event().wait()
            return await self.request(method, params, **options)

        self.manager.client._request_connected.side_effect = pending
        starter = asyncio.create_task(self.start())
        await asyncio.wait_for(sent.wait(), 2)
        self.queued.put_nowait({"type": "websocket.disconnect"})
        await self.finish()
        await asyncio.gather(starter, return_exceptions=True)
        self.assertEqual(self.requested, ["thread/settings/update", "thread/realtime/stop"])


class VoiceHistoryTests(unittest.TestCase):
    def test_history_drops_only_the_native_voice_envelope_inside_a_call(self):
        text = ("<realtime_delegation>\n  <input>Read the fixture</input>\n"
                "  <transcript_delta>user: test</transcript_delta>\n</realtime_delegation>")

        def user(value, **extra):
            return {"type": "response_item", "payload": {
                "type": "message", "role": "user", "id": "fixture",
                "content": [{"type": "input_text", "text": value}],
                "internal_chat_message_metadata_passthrough": {"turn_id": "turn", "content_item_kinds": ["user.text"]},
                **extra,
            }}

        def marker(kind):
            return {"type": "realtime_item", "payload": {"type": kind, "realtime_session_id": "call"}}

        start = marker("realtime_session_started")
        closed = marker("realtime_session_closed")
        internal = user(text)
        tail = user(text.replace("<input>", "<source>transcript_tail_flush</source>\n  <input>"))
        self.assertEqual(server.parse_codex_history_events([start, internal, tail, closed], 20), [])
        self.assertEqual([row["text"] for row in server.parse_codex_history_events(
            [start, internal, user("genuine"), user(text, clientId="typed"), closed, user("next"), internal], 20,
        )], ["genuine", text, "next", text])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.jsonl"
            path.write_text(json.dumps(start) + "\n")
            cursor = path.stat().st_size
            with path.open("a") as file:
                for event in (internal, tail, closed, user("after")):
                    file.write(json.dumps(event) + "\n")
            stat = path.stat()
            items, consumed, _, _ = server.parse_provider_history_delta(
                path, "codex", cursor, stat.st_size, limit=20,
                expected_stat={k: getattr(stat, k) for k in ("st_dev", "st_ino", "st_size", "st_mtime_ns")},
                previous_last_item_digest="",
            )
            self.assertEqual(consumed, stat.st_size)
            self.assertEqual([row["text"] for row in items], ["after"])
            self.assertEqual(server.codex_transcript_preview(path), "after")
