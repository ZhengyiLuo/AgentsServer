"""Shared workspace definitions; pane proportions and current focus stay on each client."""
import asyncio
import json
import os
from pathlib import Path
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from typing import Literal

PROTOCOL = 'agentsdock.workspace-layout.v1'
HUB_KEY = '__workspace_layout__'

class Workspace(BaseModel):
    id: str
    title: str | None = None
    paneCount: Literal[1, 2, 3, 4]
    panes: dict[str, str | None]
    threePaneLayout: Literal['split', 'columns'] = 'split'

class Document(BaseModel):
    workspaces: list[Workspace] = Field(default_factory=list)

class Update(BaseModel):
    expected_revision: int = Field(ge=0)
    document: Document


def register_workspace_layout_routes(app, *, path: Path, authorize, websocket_authorized,
                                     requested_protocols, hub, now):
    router = APIRouter()
    lock = asyncio.Lock()

    def read():
        if not path.exists():
            return {'revision': 0, 'document': {'workspaces': []}, 'updated_at': None}
        value = json.loads(path.read_text())
        Document.model_validate(value['document'])
        return value

    @router.get('/api/workspace-layout')
    async def get_layout(request: Request):
        authorize(request)
        async with lock:
            return read()

    @router.put('/api/workspace-layout')
    async def put_layout(body: Update, request: Request):
        authorize(request)
        document = body.document.model_dump()
        ids = [w['id'] for w in document['workspaces']]
        if len(set(ids)) != len(ids) or any(not value for value in ids):
            raise HTTPException(422, 'Workspace identifiers must be unique and nonempty')
        for workspace in document['workspaces']:
            if any(key not in ('primary', 'secondary', 'tertiary', 'quaternary') for key in workspace['panes']):
                raise HTTPException(422, 'Unknown workspace pane')
        async with lock:
            previous = read()
            if body.expected_revision != previous['revision']:
                raise HTTPException(409, detail=previous)
            if previous['document'] == document:
                return previous
            state = {'revision': previous['revision'] + 1, 'document': document, 'updated_at': now()}
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix('.tmp')
            with temporary.open('w') as stream:
                json.dump(state, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            await hub.broadcast(HUB_KEY, {'type': 'workspace_layout_changed', **state})
            return state

    @router.websocket('/api/workspace-layout/events')
    async def events(ws: WebSocket):
        if not websocket_authorized(ws) or PROTOCOL not in requested_protocols(ws):
            await ws.close(code=4401)
            return
        await ws.accept(subprotocol=PROTOCOL)
        try:
            async with lock:
                await ws.send_json({'type': 'workspace_layout_changed', **read()})
                if not await hub.register_accepted(HUB_KEY, ws):
                    await ws.close(code=1013)
                    return
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            await hub.unsubscribe(HUB_KEY, ws)
    app.include_router(router)
