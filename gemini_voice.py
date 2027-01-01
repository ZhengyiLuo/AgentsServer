"""Negotiate an audio-only Gemini Live call with the chat's saved Google API binding."""
from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from urllib.parse import quote

import httpx
from fastapi import HTTPException, WebSocket, WebSocketDisconnect

from codex_voice import VoiceError, receive_control, parse_offer
from gemini_api import supports_auto
from provider_connections import ConnectionStore


INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"


async def negotiate(client: httpx.AsyncClient, connection: dict, offer: str, voice: str | None = None) -> str:
    # A gateway token must never be presented to Google, even if the gateway
    # implements the Gemini text API.
    if not connection.get("api_key") or not supports_auto(connection):
        raise VoiceError("Gemini Live needs a Google Gemini API connection for this chat.")
    headers = {"x-goog-api-key": connection["api_key"]}
    payload = {"model": "gemini-live-1", "store": False}
    if voice is not None:
        if not isinstance(voice, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", voice):
            raise VoiceError("Select a Gemini Live voice.")
        payload["generation_config"] = {"speech_config": [{"voice": voice}]}
    created = await client.post(INTERACTIONS_URL, headers=headers, json=payload)
    interaction_id = created.raise_for_status().json()["id"]
    if not isinstance(interaction_id, str) or interaction_id in {"", ".", ".."}:
        raise VoiceError("Google did not return a Gemini Live session.")
    url = f"{INTERACTIONS_URL}/{quote(interaction_id, safe='')}"
    response = await client.post(f"{url}/auth_tokens", headers=headers, json={})
    token = response.raise_for_status().json()["auth_token"]
    if not isinstance(token, str) or not token.startswith("auth_tokens/"):
        raise VoiceError("Google did not authorize the Gemini Live session.")
    # Match Google's WebRTC SDK. Keep even the ephemeral token off the URL.
    answer = await client.post(
        f"{url}:webrtc", headers={"x-goog-api-key": token}, json={"offer_sdp": offer},
    )
    sdp = answer.raise_for_status().json()["answer_sdp"]
    if not isinstance(sdp, str) or not sdp.startswith("v=0") or "\nm=audio " not in sdp:
        raise VoiceError("Gemini Live did not return a valid audio response.")
    return sdp


async def _start(session: dict, store: ConnectionStore, offer: str, voice: str | None) -> str:
    try:
        connection = await asyncio.to_thread(store.for_session, session)
    except HTTPException as exc:
        raise VoiceError(str(exc.detail)) from None
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=30) as client:
            return await negotiate(client, connection, offer, voice)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403):
            raise VoiceError("Google denied Gemini Live access for this chat’s API account.") from None
        if status == 429:
            raise VoiceError("Google reported a Gemini Live quota or rate limit for this account.") from None
        raise VoiceError(f"Google could not start Gemini Live (HTTP {status}).") from None
    except (ValueError, KeyError, TypeError, httpx.HTTPError):
        raise VoiceError("Could not establish an audio connection to Gemini Live.") from None


async def serve_gemini_voice(
    ws: WebSocket, session_id: str, session: dict, store: ConnectionStore,
) -> None:
    """The peer connection owns audio and captions. Ending a call never stops a CLI turn."""
    tasks = []
    try:
        if session.get("backend") != "gemini" or session.get("id") != session_id:
            raise VoiceError("The selected Gemini chat changed. Start the call again.")
        message = await asyncio.wait_for(receive_control(ws), timeout=20)
        voice = message.pop("voice", None)
        offer = parse_offer(message)
        if not offer:
            return
        stop = asyncio.create_task(receive_control(ws))
        start = asyncio.create_task(_start(dict(session), store, offer, voice))
        tasks.extend([start, stop])
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if not stop.done():
            await ws.send_json({"type": "answer", "sdp": start.result()})
        if await stop != {"type": "stop"}:
            raise VoiceError("Unexpected Gemini Live control.")
        await ws.send_json({"type": "closed"})
    except (VoiceError, asyncio.TimeoutError) as exc:
        with suppress(WebSocketDisconnect, RuntimeError):
            await ws.send_json({"type": "error", "message": str(exc) or "No audio offer received."})
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(WebSocketDisconnect, RuntimeError):
            await ws.close()
