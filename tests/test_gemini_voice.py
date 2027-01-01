"""Gemini Live signaling through the authenticated WS with an offline Google transport."""
import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import agent_server as server
from gemini_voice import INTERACTIONS_URL
from provider_connections import ConnectionStore
from tests.test_codex_voice import PROTOCOLS, SDP, TOKEN, URL


def endpoint(key, base="https://generativelanguage.googleapis.com", revision=0):
    return {"api_key": key, "base_url": base, "protocol": "gemini", "auth_header": "x-goog-api-key",
            "model": None, "expected_revision": revision}


class GeminiVoiceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "research").mkdir(mode=0o700)
        self.store = ConnectionStore(root / "default", account_home=lambda backend, account_id: root / account_id)
        self.store.write("gemini", 0, endpoint("test-default"), "verified")
        self.session = {"id": "chat", "backend": "gemini", "provider_connection": "custom",
                        "provider_account_id": "research"}
        self.profile = self.store.scoped(self.session)
        self.requests = []
        self.client = TestClient(server.app)
        self.enterContext(patch.object(server, "AGENT_TOKEN", TOKEN))
        self.enterContext(patch.object(server, "PROVIDER_CONNECTION_STORE", self.store))
        self.enterContext(patch.object(server.STORE, "sessions", {"chat": self.session}))

    def bind(self, base="https://generativelanguage.googleapis.com"):
        self.profile.write("gemini", 0, endpoint("test-pinned", base), "verified")
        self.session["provider_connection_revision"] = self.store.bind(self.session)["credential_id"]
        self.profile.write("gemini", 1, endpoint("test-replacement", revision=1), "verified")

    def connect(self, handler):
        async def handle(request):
            self.requests.append(request)
            return await handler(request)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.enterContext(patch("gemini_voice.httpx.AsyncClient", return_value=client))
        return self.client.websocket_connect(URL, subprotocols=PROTOCOLS)

    def test_selected_voice_and_pinned_account_with_ephemeral_exchange(self):
        self.bind()
        async def google(request):
            return httpx.Response(200, json=[{"id": "call"}, {"auth_token": "auth_tokens/test"},
                                             {"answer_sdp": SDP}][len(self.requests) - 1])
        with self.connect(google) as ws:
            ws.send_json({"type": "start", "sdp": SDP, "voice": "Kore"})
            self.assertEqual(ws.receive_json(), {"type": "answer", "sdp": SDP})
            ws.send_json({"type": "stop"})
            self.assertEqual(ws.receive_json(), {"type": "closed"})
        self.assertEqual([(str(r.url), r.headers["x-goog-api-key"], json.loads(r.content)) for r in self.requests], [
            (INTERACTIONS_URL, "test-pinned", {"model": "gemini-live-1", "store": False,
                                              "generation_config": {"speech_config": [{"voice": "Kore"}]}}),
            (INTERACTIONS_URL + "/call/auth_tokens", "test-pinned", {}),
            (INTERACTIONS_URL + "/call:webrtc", "auth_tokens/test", {"offer_sdp": SDP}),
        ])
        self.assertNotIn("chat", server.VOICE_SESSIONS)

    async def unexpected(self, request):
        self.fail("unexpected credential exchange")

    def assert_refused(self, **params):
        with self.connect(self.unexpected) as ws:
            ws.send_json({"type": "start", "sdp": SDP, **params})
            self.assertEqual(ws.receive_json()["type"], "error")
        self.assertEqual(self.requests, [])
        self.assertNotIn("chat", server.VOICE_SESSIONS)

    def test_gateway_key_never_forwarded(self):
        self.bind("https://proxy.example.org/v1")
        self.assert_refused()

    def test_explicit_disconnect_does_not_fall_back_to_another_key(self):
        self.bind()
        self.profile.write("gemini", 2, None)
        self.assert_refused()

    def test_invalid_override_and_video_rejected_before_exchange(self):
        self.bind()
        self.assert_refused(voice={"key": "bad"})
        self.assert_refused(sdp=SDP + "m=video 9 UDP/TLS/RTP/SAVPF 122\r\n")

    def test_provider_error_is_sanitized(self):
        self.bind()
        async def google(request):
            return httpx.Response(429, json={"message": "private-test-pinned"})
        with self.connect(google) as ws:
            ws.send_json({"type": "start", "sdp": SDP})
            message = ws.receive_json()
            self.assertEqual(message["type"], "error")
            self.assertIn("quota", message["message"])
            self.assertNotIn("private", str(message))

    def test_cancel_during_negotiation_releases_chat(self):
        self.bind()
        started, cancelled = threading.Event(), threading.Event()
        async def google(request):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        with self.connect(google) as ws:
            ws.send_json({"type": "start", "sdp": SDP})
            self.assertTrue(started.wait(3))
            ws.send_json({"type": "stop"})
            self.assertEqual(ws.receive_json(), {"type": "closed"})
            self.assertTrue(cancelled.wait(3))
        self.assertNotIn("chat", server.VOICE_SESSIONS)
