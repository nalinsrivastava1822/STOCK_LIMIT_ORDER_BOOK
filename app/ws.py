from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from fastapi import WebSocket


class ConnectionManager:
    """Manages active WebSocket subscriptions grouped by stock symbol."""

    def __init__(self) -> None:
        self._channels: dict[str, set[WebSocket]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def connect(self, symbol: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._channels[symbol].add(websocket)

    async def disconnect(self, symbol: str, websocket: WebSocket) -> None:
        async with self._lock:
            self._channels[symbol].discard(websocket)

    async def broadcast(self, symbol: str, payload: dict[str, Any]) -> None:
        async with self._lock:
            sockets = list(self._channels.get(symbol, ()))

        stale: list[WebSocket] = []
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)

        if stale:
            async with self._lock:
                for ws in stale:
                    self._channels[symbol].discard(ws)
