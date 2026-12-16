"""Operator windows on the robot's Zuruf session over a real socket (vschroeter/Zuruf#493).

``serving(app)`` runs the app with uvicorn on 127.0.0.1 in the test's own loop (the
runtime and its session live there too); ``Window`` is an operator window speaking
Zuruf's control/watch protocol, as ``zuruf-client`` does.
"""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from nao_fair.operator_gateway import CONTROL_PATH
from session_support import until


@asynccontextmanager
async def serving(app):
    """The app on a free local port, without lifespan (``LiveRobot`` attaches the loop)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    await until(lambda: server.started)
    try:
        yield port
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


class Window:
    """One operator window: joined, its ``ready`` and the messages after it."""

    def __init__(self, ws: ClientConnection, ready: dict) -> None:
        self.ws = ws
        self.ready = ready
        self.messages: list[dict] = []

    @classmethod
    async def join(
        cls, port: int, role: str, path: str = CONTROL_PATH, *, name: str = "operator", **options: Any
    ) -> Window:
        ws = await connect(f"ws://127.0.0.1:{port}{path}", **options)
        await ws.send(json.dumps({"type": "hello", "protocol": 1, "role": role, "name": name}))
        first = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if first["type"] != "ready":
            await ws.close()
            raise Refused(first)
        return cls(ws, first)

    async def send(self, message: dict) -> None:
        await self.ws.send(json.dumps(message))

    async def read(self, timeout: float = 5.0) -> dict:
        message = json.loads(await asyncio.wait_for(self.ws.recv(), timeout))
        self.messages.append(message)
        return message

    async def read_until(self, matches, timeout: float = 5.0) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            message = await self.read(max(0.01, deadline - loop.time()))
            if matches(message):
                return message

    async def drain(self, quiet: float = 0.3) -> list[dict]:
        """Everything that arrives until nothing has come for ``quiet`` seconds."""
        seen = []
        while True:
            try:
                seen.append(await self.read(quiet))
            except TimeoutError:
                return seen

    async def closed_with(self, timeout: float = 5.0) -> int:
        """Wait for the server's close and return its code."""
        try:
            while True:
                self.messages.append(json.loads(await asyncio.wait_for(self.ws.recv(), timeout)))
        except ConnectionClosed as closed:
            return closed.rcvd.code if closed.rcvd is not None else 1006

    async def close(self) -> None:
        await self.ws.close()

    def events(self, kind: str | None = None) -> list[dict]:
        return [m for m in self.messages if m["type"] == "event" and (kind is None or m["kind"] == kind)]


class Refused(Exception):
    def __init__(self, message: dict) -> None:
        super().__init__(message.get("code"))
        self.message = message


async def refused_status(
    port: int, path: str = CONTROL_PATH, *, host_header: str = "127.0.0.1", **options: Any
) -> int:
    """The HTTP status of an upgrade the server refuses; ``host_header`` names the Host
    the request claims while the socket still goes to 127.0.0.1."""
    try:
        ws = await connect(
            f"ws://{host_header}:{port}{path}", host="127.0.0.1", port=port, **options
        )
    except InvalidStatus as refused:
        return refused.response.status_code
    await ws.close()
    raise AssertionError("the upgrade was accepted")
