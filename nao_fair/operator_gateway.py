"""The operator channel: Zuruf's control/watch protocol on the robot's session (vschroeter/Zuruf#493).

Operator windows join the robot's open ``ZurufSession`` directly through ``ZurufGateway``'s
FastAPI adapter, next to Fair's own event channel (``/api/events``). Two routes:

- ``/api/zuruf`` admits ``control`` and ``watch`` (the operator app);
- ``/api/zuruf/watch`` admits ``watch`` only (an observer such as a captions screen).

Neither admits a ``device``: the robot's ``Nao`` device brings its microphone, so the
session has no device slot, and the Realtime endpoints are not mounted here (the browser
test has its own isolated session, E1). Leaving clients never clear the history
(``on_leave="keep"``); the robot's conversation ends only through Fair.

The session comes and goes with the robot connection (``Runtime.session_listeners``). A
join without an open session is refused before the upgrade (HTTP 503), so ``zuruf-client``
retries with backoff; when the session closes or is replaced, its clients are closed with
1012 (``restart``) and rejoin the next one at once; at server shutdown with 1001. Windows
see which session runs, without any key, from Fair's ``zuruf.session`` event and the
picture's ``zuruf_session``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from starlette.responses import PlainTextResponse
from starlette.websockets import WebSocket, WebSocketState
from zuruf import ZurufGateway, ZurufSession

logger = logging.getLogger(__name__)

CONTROL_PATH = "/api/zuruf"
WATCH_PATH = "/api/zuruf/watch"
CLOSE_SESSION_ENDED = 1012
"""The session closed or was replaced: ``zuruf-client`` rejoins at once."""
CLOSE_SHUTDOWN = 1001
NO_SESSION = "Kein Robotergespräch offen."


def is_loopback(host: str) -> bool:
    if host.lower() in ("localhost", "localhost."):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


@dataclass
class _Served:
    """The gateways of one open session and the sockets that joined through them."""

    control: ZurufGateway
    watch: ZurufGateway
    sockets: set[WebSocket] = field(default_factory=set)


class OperatorGateway:
    """Mounts ``ZurufGateway`` for whichever robot session is open.

    ``local_only`` refuses a Host header that names another machine (DNS rebinding), as
    Zuruf's standalone server does on loopback; set it when Fair listens on loopback.
    The Origin check is the gateway's: the app's own origin, pages from this machine and
    ``allowed_origins``.
    """

    def __init__(self, *, local_only: bool, allowed_origins: Sequence[str] = ()) -> None:
        self.local_only = local_only
        self.allowed_origins = tuple(allowed_origins)
        self._current: _Served | None = None
        self._closing = False
        self._closers: set[asyncio.Task] = set()

    # -- the session's life cycle (called by the runtime on its loop)

    def session_changed(self, session: ZurufSession | None) -> None:
        """A session opened (``session``) or the open one ended (``None``)."""
        previous, self._current = self._current, None
        if session is not None and not self._closing:
            options = {"on_leave": "keep", "allowed_origins": self.allowed_origins}
            self._current = _Served(
                control=ZurufGateway(session, roles=["control", "watch"], **options),
                watch=ZurufGateway(session, roles=["watch"], **options),
            )
        if previous is not None:
            self._close(previous, CLOSE_SESSION_ENDED, "session ended")

    async def shutdown(self) -> None:
        """Refuse new joins and close every operator socket with 1001."""
        self._closing = True
        current, self._current = self._current, None
        if current is not None:
            self._close(current, CLOSE_SHUTDOWN, "server shutdown")
        if self._closers:
            await asyncio.gather(*self._closers, return_exceptions=True)

    def _close(self, served: _Served, code: int, reason: str) -> None:
        for websocket in list(served.sockets):
            task = asyncio.get_running_loop().create_task(_close_socket(websocket, code, reason))
            self._closers.add(task)
            task.add_done_callback(self._closers.discard)

    # -- the routes

    async def control(self, websocket: WebSocket) -> None:
        await self._join(websocket, watch_only=False)

    async def watch(self, websocket: WebSocket) -> None:
        await self._join(websocket, watch_only=True)

    async def _join(self, websocket: WebSocket, *, watch_only: bool) -> None:
        if self.local_only and not is_loopback(websocket.url.hostname or ""):
            await _deny(websocket, 403, "Only local access is allowed.")
            return
        served = self._current
        if served is None or self._closing:
            await _deny(websocket, 503, NO_SESSION)
            return
        gateway = served.watch if watch_only else served.control
        served.sockets.add(websocket)
        try:
            await gateway.fastapi(websocket)
        finally:
            served.sockets.discard(websocket)


async def _deny(websocket: WebSocket, status: int, text: str) -> None:
    """Refuse the upgrade with ``status``, or with 403 where the server cannot."""
    if "websocket.http.response" in websocket.scope.get("extensions", {}):
        await websocket.send_denial_response(PlainTextResponse(text, status))
    else:
        await websocket.close(code=1008)


async def _close_socket(websocket: WebSocket, code: int, reason: str) -> None:
    connected = WebSocketState.CONNECTED
    if websocket.application_state != connected or websocket.client_state != connected:
        return
    try:
        await websocket.close(code, reason)
    except Exception:
        logger.debug("An operator socket was already gone.", exc_info=True)
