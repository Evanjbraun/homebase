"""WebSocket hub: sequenced events plus snapshot recovery.

Every broadcast gets the next sequence number. A snapshot carries the sequence
number it reflects, so a client that detects a gap can request a snapshot and
resume from exactly that point.

Per-connection messages (terminal output) are sent unsequenced to one client only;
the client applies messages without a `seq` directly. Each client has its own send
lock so broadcast and terminal streams never interleave mid-frame.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import WebSocket

InboundHandler = Callable[[WebSocket, dict[str, Any]], Awaitable[None]]
DisconnectHandler = Callable[[WebSocket], Awaitable[None]]


class Hub:
    def __init__(
        self,
        snapshot: Callable[[], dict[str, Any]],
        on_message: InboundHandler | None = None,
        on_disconnect: DisconnectHandler | None = None,
    ) -> None:
        self._snapshot = snapshot
        self.on_message = on_message
        self.on_disconnect = on_disconnect
        self._clients: dict[WebSocket, asyncio.Lock] = {}
        self._seq = 0
        # Held while assigning seq + sending, so every client sees events in seq order
        # and a snapshot can't interleave with an in-flight broadcast.
        self._lock = asyncio.Lock()

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def send_to(self, ws: WebSocket, msg: dict[str, Any]) -> bool:
        lock = self._clients.get(ws)
        if lock is None:
            return False
        try:
            async with lock:
                await ws.send_json(msg)
            return True
        except Exception:
            self._clients.pop(ws, None)
            return False

    async def broadcast(self, type_: str, payload: Any) -> int:
        async with self._lock:
            self._seq += 1
            msg = {
                "type": type_,
                "seq": self._seq,
                "ts": int(time.time() * 1000),
                "payload": payload,
            }
            for ws in list(self._clients):
                await self.send_to(ws, msg)
            return self._seq

    async def send_snapshot(self, ws: WebSocket) -> None:
        async with self._lock:
            msg = {
                "type": "snapshot",
                "seq": self._seq,
                "ts": int(time.time() * 1000),
                "payload": self._snapshot(),
            }
            await self.send_to(ws, msg)

    async def serve(self, ws: WebSocket) -> None:
        """Run one accepted client until it disconnects."""
        async with self._lock:
            self._clients[ws] = asyncio.Lock()
        try:
            await self.send_snapshot(ws)
            while True:
                msg = await ws.receive_json()
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "snapshot.request":
                    await self.send_snapshot(ws)
                elif self.on_message is not None:
                    await self.on_message(ws, msg)
        except Exception:
            pass
        finally:
            self._clients.pop(ws, None)
            if self.on_disconnect is not None:
                with contextlib.suppress(Exception):
                    await self.on_disconnect(ws)
            with contextlib.suppress(Exception):
                await ws.close()
