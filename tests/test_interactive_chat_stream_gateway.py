"""Authenticated guest SSEs over loopback TCP and the split execution transport."""
import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path
import socket
import tempfile
import unittest

from fastapi import FastAPI
import httpx
import uvicorn

from execution_transport import ExecutionGateway, ExecutionTransportServer, ensure_execution_secret
from interactive_chat_runtime import InteractiveChatLiveState
from interactive_chat_share_routes import create_interactive_chat_share_router
from interactive_chat_shares import InteractiveChatShareStore


class SharedChatGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_viewers_receive_updates_and_release_disconnected_subscriptions(self):
        temporary = tempfile.TemporaryDirectory(prefix="ipc-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        store = InteractiveChatShareStore(root / "shares")
        sessions = ["shared"] * 34 + [f"chat-{index}" for index in range(17)]

        async def snapshot(session_id):
            return {"session": {"id": session_id}, "events": []}

        live = InteractiveChatLiveState(None, sessions.__contains__, native_snapshot=snapshot)
        app = FastAPI()
        # Production wraps the guest route in two Starlette HTTP middlewares.
        for _ in range(2):
            @app.middleware("http")
            async def middleware(request, call_next):
                return await call_next(request)
        app.include_router(create_interactive_chat_share_router(storage_root=root / "shares",
            authorize=None, session_exists=sessions.__contains__, public_base_url=lambda: origin,
            load_transcript=live.load, wait_for_change=live.wait, watch_session=live.watch,
            submit_prompt=None, save_upload=None))

        paths = dict(socket_path=root / "s", secret_path=root / "t")
        ensure_execution_secret(paths["secret_path"])
        worker = ExecutionTransportServer(app, **paths)
        await worker.start()
        self.addAsyncCleanup(worker.close, timeout=0.1)
        gateway = uvicorn.Server(uvicorn.Config(ExecutionGateway(**paths), lifespan="off",
            log_config=None, access_log=False))
        serving = asyncio.create_task(gateway.serve(sockets=[listener]))

        async def stop_gateway():
            gateway.should_exit = True
            await asyncio.wait_for(serving, 5)
        self.addAsyncCleanup(stop_gateway)

        async def wait_until(condition):
            async with asyncio.timeout(5):
                while not condition():
                    await asyncio.sleep(0.01)
        await wait_until(lambda: gateway.started)

        async def read_state(lines):
            self.assertEqual(await anext(lines), "event: state")
            data = await anext(lines)
            self.assertTrue(data.startswith("data: "))
            self.assertEqual(await anext(lines), "")
            return json.loads(data[6:])

        async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=10) as client, AsyncExitStack() as views:
            viewers = []
            for session_id in sessions:
                share = store.create_share(session_id, public_origin=origin)
                path = f"/interactive-chat/{share['id']}"
                redeemed = await client.post(path + "/redeem", json={"invitation_token": share["invitation_token"]},
                    headers={"origin": origin})
                self.assertEqual(redeemed.status_code, 200)
                response = await views.enter_async_context(client.stream("GET", path + "/events"))
                self.assertEqual(response.status_code, 200)
                lines = response.aiter_lines()
                state = await read_state(lines)
                self.assertEqual(state["session"]["id"], session_id)
                viewers.append((response, lines, state["revision"]))

            await wait_until(lambda: sum(len(entry.waiters) for entry in live.entries.values()) == len(viewers))
            live.notify("shared", {"type": "turn_started"})
            updates = await asyncio.gather(*(read_state(lines) for _, lines, _ in viewers[:34]))
            for update, (_, _, previous) in zip(updates, viewers):
                self.assertEqual(update["session"]["id"], "shared")
                self.assertNotEqual(update["revision"], previous)

            # Dropping one connection retires exactly its waiter and worker
            # task, even with no chat activity or keepalive to wake it.
            await viewers[0][0].aclose()
            await wait_until(lambda: worker.active_connections == len(viewers) - 1 and
                len(live.entries["shared"].waiters) == 33)
            live.notify(sessions[-1], {"type": "turn_started"})
            latest = (await read_state(viewers[-1][1]))["revision"]
            self.assertNotEqual(latest, viewers[-1][2])

            await views.aclose()
            await wait_until(lambda: worker.active_connections == 0)
            self.assertFalse(any(entry.waiters for entry in live.entries.values()))
            self.assertLessEqual(len(live.entries), live.max_cached)
            async with client.stream("GET", path + "/events") as reopened:
                self.assertEqual(reopened.status_code, 200)
                self.assertEqual((await read_state(reopened.aiter_lines()))["revision"], latest)

        await wait_until(lambda: worker.active_connections == 0 and not any(
            entry.waiters for entry in live.entries.values()))
        self.assertLessEqual(len(live.entries), live.max_cached)
