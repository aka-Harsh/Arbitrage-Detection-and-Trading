"""The ``/ws`` WebSocket endpoint."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from arbiter.api.routes.state import ApiState
from arbiter.api.serialize import serialize


def make_ws_router(state: ApiState) -> APIRouter:
    """Build the router holding ``/ws``, bound to ``state``."""
    r = APIRouter()

    @r.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        client = state.hub.add()

        async def watch_disconnect() -> None:
            try:
                while True:
                    await ws.receive_text()  # clients send nothing; this detects close
            except WebSocketDisconnect:
                return

        watcher = asyncio.ensure_future(watch_disconnect())
        try:
            await ws.send_json({"type": "overview", "data": serialize(state.overview())})
            while True:
                getter = asyncio.ensure_future(client.queue.get())
                done, _ = await asyncio.wait({getter, watcher}, return_when=asyncio.FIRST_COMPLETED)
                if getter not in done:
                    getter.cancel()
                    return
                message = getter.result()
                if message is None:
                    await ws.close(code=1013, reason="client too slow")
                    return
                await ws.send_json(message)
        except (WebSocketDisconnect, RuntimeError):
            return
        finally:
            watcher.cancel()
            state.hub.remove(client)

    return r
