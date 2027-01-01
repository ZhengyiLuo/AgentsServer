"""One native Codex realtime call. Audio travels directly over WebRTC."""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import suppress
from typing import Any, Callable, Coroutine

from fastapi import WebSocket, WebSocketDisconnect

from codex_app_server import CodexAppServerManager, CodexAppServerRequestError


PROTOCOL = "agentsdock.voice.v1"
MAX_OFFER_BYTES = 64 * 1024


class VoiceError(Exception):
    """Only fixed, public messages may be sent to the client."""


async def receive_control(ws: WebSocket) -> dict:
    raw = await ws.receive()
    if raw["type"] == "websocket.disconnect":
        raise WebSocketDisconnect()
    text = raw.get("text")
    if isinstance(text, str) and len(text) <= MAX_OFFER_BYTES:
        with suppress(ValueError, RecursionError):
            value = json.loads(text)
            if isinstance(value, dict):
                return value
    raise VoiceError("Invalid voice control message.")


async def receive_offer(ws: WebSocket) -> str:
    return parse_offer(await asyncio.wait_for(receive_control(ws), timeout=20))


def parse_offer(message: dict) -> str:
    if message == {"type": "stop"}:
        return ""
    sdp = message.get("sdp")
    lines = sdp.splitlines() if isinstance(sdp, str) else []
    if (message.get("type") != "start" or set(message) != {"type", "sdp"}
            or not lines or lines[0] != "v=0" or not sdp.isascii() or "\x00" in sdp):
        raise VoiceError("Voice requires a WebRTC audio offer.")
    media = [line.split(" ", 1)[0] for line in lines if line.startswith("m=")]
    if media.count("m=audio") != 1 or set(media) - {"m=audio", "m=application"}:
        raise VoiceError("Voice requires a WebRTC audio offer.")
    return sdp


async def until_stopped(ws: WebSocket, call: Coroutine) -> None:
    """Observe cancellation even during cold thread admission and SDP exchange."""
    stop = asyncio.create_task(receive_control(ws))
    stream = asyncio.create_task(call)
    try:
        done, _ = await asyncio.wait({stream, stop}, return_when=asyncio.FIRST_COMPLETED)
        if stop in done:
            if stop.result() != {"type": "stop"}:
                raise VoiceError("End this voice call before starting another.")
        else:
            stream.result()
    finally:
        stream.cancel()
        stop.cancel()
        await asyncio.gather(stream, stop, return_exceptions=True)


class VoiceCall:
    """Keep signaling, delegation and cleanup bound to the original native process."""

    def __init__(
        self, manager: CodexAppServerManager, thread_id: str, session_id: str,
        is_current: Callable[[], bool],
    ) -> None:
        self.manager = manager
        self.thread_id = thread_id
        self.session_id = session_id
        self.generation = manager.generation
        self.is_current = is_current
        self.sent = False
        self.closed = asyncio.Event()
        self.handoff: str | None = None
        self.pending_turns: dict[str, tuple[Any, str]] = {}
        self.items: dict[str, str] = {}

    def connected(self) -> bool:
        return (self.manager.ready and self.manager.generation == self.generation
                and self.manager.is_thread_loaded(self.thread_id))

    def before_start(self) -> bool:
        self.sent = self.connected() and self.is_current()
        return self.sent

    def observe(self, notification: dict) -> None:
        # A complete native turn can arrive before async projection even runs.
        # Subscribe synchronously for this turn only, after an explicit voice
        # handoff. Steering a running turn keeps that turn's existing consumer.
        params = notification.get("params") or {}
        if (params.get("threadId") != self.thread_id or not self.sent
                or self.closed.is_set() or self.manager.generation != self.generation):
            return
        method = notification.get("method")
        item = params.get("item")
        kind = item.get("type") if isinstance(item, dict) else None
        if method == "thread/realtime/closed":
            self.closed.set()
        elif method == "thread/realtime/itemAdded" and kind == "handoff_request":
            # The final transcript can arrive after turn/started. Use the
            # spoken words only when the handoff matches a typed user segment,
            # never its private instructions or the assistant's speech.
            self.handoff = ""
            requested = item.get("input_transcript")
            segments = item.get("active_transcript")
            if isinstance(requested, str) and isinstance(segments, list):
                for segment in reversed(segments):
                    if isinstance(segment, dict) and segment.get("role") == "user":
                        text = segment.get("text")
                        if isinstance(text, str) and text.strip() == requested.strip():
                            self.handoff = text.strip()
                        break
        elif method == "turn/started" and self.handoff is not None:
            prompt, self.handoff = self.handoff, None
            turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
            if turn_id and turn_id not in self.pending_turns:
                self.pending_turns[turn_id] = self.manager.subscribe_turn(self.thread_id, turn_id), prompt
        elif method == "item/started" and kind == "userMessage":
            self.handoff = None

    def transcript(self, method: str, params: dict) -> dict | None:
        # Saved Codex threads publish item/* AND flat transcript notifications.
        # The flat stream also works before a new chat's rollout is committed.
        final = method == "thread/realtime/transcript/done"
        role = params.get("role")
        text = params.get("text" if final else "delta")
        if role not in ("user", "assistant") or not isinstance(text, str):
            return None
        if role not in self.items:
            self.items[role] = uuid.uuid4().hex
        item_id = self.items.pop(role) if final else self.items[role]
        return {"type": "transcript", "role": role, "text": text, "final": final, "item_id": item_id}

    async def stream(self, ws: WebSocket, sdp: str, settings: dict, subscription: Any) -> None:
        try:
            await self.manager.client._request_connected(
                "thread/settings/update", {"threadId": self.thread_id, **settings},
                before_send=lambda: self.connected() and self.is_current(),
                discard_on_send_timeout=False, timeout=10,
            )
            await self.manager.client._request_connected(
                "thread/realtime/start",
                {"threadId": self.thread_id, "version": "v3", "outputModality": "audio",
                 "transport": {"type": "webrtc", "sdp": sdp}},
                before_send=self.before_start, discard_on_send_timeout=False, timeout=20,
            )
        except CodexAppServerRequestError:
            # A rejected start never authorizes stopping someone else's call.
            self.sent = False
            raise VoiceError("Codex could not start voice. Check the selected account and Codex version.") from None
        deadline = asyncio.get_running_loop().time() + 20
        answered = False
        while True:
            timeout = None if answered else max(0, deadline - asyncio.get_running_loop().time())
            event = await subscription.next_notification(timeout=timeout)
            method = event.get("method")
            params = event.get("params") or {}
            if params.get("threadId") != self.thread_id:
                continue
            if method == "thread/realtime/closed":
                self.closed.set()
                if not answered:
                    raise VoiceError("Codex closed voice before connecting.")
                return
            if not self.connected() or not self.is_current():
                raise VoiceError("This chat's Codex connection changed. Start voice again.")
            if method == "thread/realtime/error":
                raise VoiceError("Codex voice failed. Check the selected account and try again.")
            frame = None
            if method == "thread/realtime/sdp" and not answered:
                answer = params.get("sdp")
                if not isinstance(answer, str) or not answer.strip():
                    raise VoiceError("Codex returned an invalid voice connection.")
                answered = True
                frame = {"type": "answer", "sdp": answer}
            elif method in ("thread/realtime/transcript/delta", "thread/realtime/transcript/done"):
                frame = self.transcript(method, params)
            if frame:
                await asyncio.wait_for(ws.send_json(frame), timeout=5)

    async def run(self, ws: WebSocket, sdp: str, settings: dict) -> None:
        subscription = self.manager.subscribe_thread(self.thread_id)
        self.manager.add_notification_handler(self.observe)
        try:
            await self.stream(ws, sdp, settings, subscription)
        finally:
            try:
                if self.sent and not self.closed.is_set() and self.connected():
                    await self.manager.client._request_connected(
                        "thread/realtime/stop", {"threadId": self.thread_id},
                        before_send=lambda: self.connected() and not self.closed.is_set(),
                        discard_on_send_timeout=False, timeout=5,
                    )
                    # Consume the terminal notification before permitting a new
                    # call on this thread. It carries no native call identifier.
                    await asyncio.wait_for(self.closed.wait(), timeout=2)
            finally:
                self.manager.remove_notification_handler(self.observe)
                subscription.close()


async def account_settings(
    manager: CodexAppServerManager, current: Callable[[], bool], voice: str | None,
) -> dict:
    """Only an explicit selection from this same native account's list may be written."""
    generation = manager.generation
    epoch = manager.client.account_epoch

    def bound() -> bool:
        return (manager.ready and manager.generation == generation
                and manager.client.account_epoch == epoch and current())

    async with manager._agentsdock_voice_settings_lock:
        value = await manager.client._request_connected(
            "account/voiceSettings/read", {}, timeout=15, before_send=bound,
            discard_on_send_timeout=False,
        )
        options = value.get("voices") if isinstance(value, dict) else None
        if not isinstance(options, list) or not bound():
            raise VoiceError("Codex voice settings are unavailable for this account.")
        voices = [
            {"id": item["voice"], "name": item["name"]}
            for item in options if isinstance(item, dict) and all(
                isinstance(item.get(key), str) and 0 < len(item[key]) <= 128 for key in ("voice", "name")
            )
        ]
        selected = value.get("selected")
        if not voices or not isinstance(selected, str):
            raise VoiceError("Codex returned no available voices.")
        if voice is not None and voice != selected:
            if not any(item["id"] == voice for item in voices):
                raise VoiceError("Choose an available voice for this Codex account.")
            await manager.client._request_connected(
                "account/voiceSettings/write", {"voice": voice}, timeout=15, before_send=bound,
                discard_on_send_timeout=False,
            )
            selected = voice
        return {"selected": selected, "voices": voices}
