"""The browser microphone test: one isolated Realtime session per operator request.

The operator's window opens the WebSocket ``/api/browser-test``; that socket owns the test
(vschroeter/Zuruf#496, decision #480). The server claims the test only while no robot is
connected (a robot cannot connect while it runs), composes the applied project for the
name NAO without robot imports, and opens a separate ``ZurufSession`` with
``RemoteDevice(delivery="text")``: its history is its own, the operator's transcript stays
untouched. A ``ZurufGateway`` of that session admits one Realtime device over WebRTC at
``POST /api/browser-test/calls`` (the Agents SDK's ``baseUrl``).

Credentials: the gateway's own token is random per test and never leaves the server, so
the only way in is a short-lived ``ek_`` client secret bound to the test's device name.
The owner socket receives one in ``ready`` and asks for a fresh one with
``{"type": "secret"}`` before every reconnect. Each test has its own gateway and so its
own secrets: a secret of an earlier test gets 401. Provider keys stay in the session.

Socket messages, server to page: ``starting``, ``ready`` (``test_id``, ``calls_url``,
``client_secret``), ``secret``, ``closed`` and ``error`` (German ``message``). Page to
server: ``secret`` and ``stop``. Closing the socket (stop, navigation, a lost window)
ends the test; so do a setup failure or timeout, no device for ``JOIN_TIMEOUT_SECS``,
a robot or language Apply and the server's shutdown. Ending closes the session, which
ends its WebRTC calls, and then releases the ownership.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import secrets
from contextlib import suppress
from urllib.parse import urlsplit

from anyio import CancelScope
from fastapi import Request, WebSocket
from fastapi.responses import PlainTextResponse, Response
from starlette.websockets import WebSocketDisconnect
from zuruf import RemoteDevice, ZurufGateway, ZurufSession

from nao_fair.runtime import ApiError, Runtime

logger = logging.getLogger(__name__)

CALLS_PATH = "/api/browser-test/calls"
SECRET_SECONDS = 60
"""Lifetime of a client secret: enough to send the SDP offer; a reconnect asks again."""
SETUP_TIMEOUT_SECS = 60.0
JOIN_TIMEOUT_SECS = 60.0
"""How long the test waits without a browser call (first join or after a drop)."""
LEAVE_GRACE_SECS = 30.0
"""A call that drops may come back this long and keep the test's conversation."""
CLOSE_TIMEOUT_SECS = 10.0
WATCH_INTERVAL_SECS = 1.0
MAX_MESSAGE_CHARS = 2048

STOPPED = "Test beendet."
WINDOW_CLOSED = "Das Testfenster wurde geschlossen."
SETUP_FAILED = "Der Mikrofontest konnte nicht starten. Schlüssel und Serverprotokoll prüfen."
SETUP_TIMEOUT = "Der Mikrofontest konnte nicht rechtzeitig starten."
NO_CALL = "Keine Audioverbindung vom Browser. Den Mikrofontest erneut starten."
NOT_ALLOWED = "Diese Seite darf den Mikrofontest nicht steuern. Die Oberfläche über localhost oder 127.0.0.1 öffnen."


class BrowserTest:
    """One test: its session, its gateway and the secrets that admit the owner's browser."""

    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.test_id = secrets.token_hex(8)
        self.device_id = f"browser-{self.test_id}"
        self._token = secrets.token_urlsafe(32)  # the gateway's; never sent anywhere
        self.session: ZurufSession | None = None
        self.gateway: ZurufGateway | None = None
        self.closing = False
        self.reason: str | None = None
        self.ended = asyncio.Event()
        self._setup: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self._closer: asyncio.Task | None = None

    @property
    def ready(self) -> bool:
        return self.gateway is not None and not self.closing

    async def start(self) -> None:
        """Open the session and the gateway; raises ``ApiError``. A ``close`` meanwhile wins."""
        self._setup = asyncio.current_task()
        try:
            await asyncio.wait_for(self._open(), SETUP_TIMEOUT_SECS)
        except TimeoutError:
            raise ApiError(504, SETUP_TIMEOUT) from None
        except ApiError:
            raise
        except Exception as exc:
            # The type only: a provider's message may quote a request or a key.
            logger.warning("The browser test could not start: %s", type(exc).__name__)
            raise ApiError(502, SETUP_FAILED) from None
        finally:
            self._setup = None

    async def _open(self) -> None:
        runtime = self.runtime
        project = runtime._prepare_project(runtime.project(None))
        session = await runtime._open_session(
            project, runtime.credentials(), RemoteDevice(delivery="text")
        )
        if self.closing:
            await _close_session(session)
            raise ApiError(409, self.reason or STOPPED)
        self.session = session
        try:
            self.gateway = ZurufGateway(
                session,
                roles=["device"],
                authorize=self._authorize,
                token=self._token,
                allowed_origins=[],  # the app's own pages and pages from this machine
                leave_grace_seconds=LEAVE_GRACE_SECS,
                max_clients=2,
            )
        except BaseException:
            self.session = None
            await _close_session(session)
            raise
        self._watchdog = asyncio.create_task(self._watch(), name="browser-test-watch")

    def _authorize(self, _request, hello: dict) -> bool:
        # Only this test's bound secret names this device; no takeover, nothing after the end.
        return not self.closing and hello.get("name") == self.device_id and not hello.get("takeover")

    async def mint(self) -> dict:
        """A new client secret for the owner: ``{"value": "ek_…", "expires_at": …}``."""
        gateway = self.gateway
        if gateway is None or self.closing:
            raise ApiError(409, self.reason or STOPPED)
        body = json.dumps({
            "expires_after": {"anchor": "created_at", "seconds": SECRET_SECONDS},
            "zuruf": {"device_id": self.device_id},
        }).encode()
        # Zuruf mints only over its endpoint; call it in-process with the gateway's token.
        response = await gateway.client_secrets_fastapi(_internal_request(self._token, body))
        if response.status_code != 200:
            logger.warning("The browser test got no client secret: HTTP %d", response.status_code)
            raise ApiError(502, "Der Mikrofontest bekam keinen Zugangsschlüssel.")
        answer = json.loads(response.body)
        return {"value": answer["value"], "expires_at": answer["expires_at"]}

    async def _watch(self) -> None:
        """End the test when no browser call has been there for ``JOIN_TIMEOUT_SECS``."""
        loop = asyncio.get_running_loop()
        seen = loop.time()
        while not self.closing:
            await asyncio.sleep(WATCH_INTERVAL_SECS)
            gateway = self.gateway
            if gateway is not None and any(client.role == "device" for client in gateway.clients):
                seen = loop.time()
            elif loop.time() - seen > JOIN_TIMEOUT_SECS:
                await self.close(NO_CALL)
                return

    async def close(self, reason: str = STOPPED) -> None:
        """End the test once: the session (and with it its calls), then the ownership.

        Every call waits for the same end; a cancelled caller does not cut it short.
        """
        if self._closer is None:
            self.closing = True
            self.reason = reason
            self._closer = asyncio.create_task(self._close(), name="browser-test-close")
        await asyncio.shield(self._closer)

    async def _close(self) -> None:
        try:
            watchdog, self._watchdog = self._watchdog, None
            if watchdog is not None:
                watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)
            setup = self._setup
            if setup is not None and not setup.done():
                # A session that is still opening closes itself once it sees ``closing``.
                done, _ = await asyncio.wait((setup,), timeout=SETUP_TIMEOUT_SECS)
                if not done:
                    setup.cancel()
            session, self.session = self.session, None
            self.gateway = None
            if session is not None:
                await _close_session(session)
        finally:
            self.runtime.release_browser_test(self)
            self.ended.set()


async def _close_session(session: ZurufSession) -> None:
    try:
        await asyncio.wait_for(session.close(), CLOSE_TIMEOUT_SECS)
    except Exception as exc:
        logger.warning("The browser test's session did not close cleanly: %s", type(exc).__name__)


def _internal_request(token: str, body: bytes) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("127.0.0.1", 0),
        "path": "/v1/realtime/client_secrets",
        "raw_path": b"/v1/realtime/client_secrets",
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"authorization", f"Bearer {token}".encode()),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
    }
    sent = False

    async def receive() -> dict:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


# ---------------------------------------------------------------- host and origin


def _local_name(hostname: str) -> bool:
    """A Host that DNS rebinding cannot fake: an IP address or ``localhost``."""
    name = hostname.strip("[]").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _loopback(hostname: str) -> bool:
    name = hostname.strip("[]").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def page_allowed(headers, hostname: str | None) -> bool:
    """Whether a request may control the test: sent to an IP or localhost (no DNS
    rebinding), from no browser page, the app's own page or a page on this machine."""
    if not _local_name(hostname or ""):
        return False
    origin = headers.get("origin")
    if origin is None:
        return True
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    return parts.netloc == headers.get("host", "") or _loopback(parts.hostname)


# ---------------------------------------------------------------- routes


async def browser_test_socket(websocket: WebSocket) -> None:
    """``/api/browser-test``: the owner's socket; the test lives as long as it does."""
    runtime: Runtime = websocket.app.state.runtime
    if not page_allowed(websocket.headers, websocket.url.hostname):
        await websocket.close(code=1008)  # before accept: the server answers 403
        return
    await websocket.accept()
    test: BrowserTest | None = None
    receiving: asyncio.Task | None = None
    try:
        test = runtime.claim_browser_test(BrowserTest(runtime))
        await websocket.send_json({"type": "starting", "test_id": test.test_id})
        receiving = asyncio.create_task(websocket.receive())
        setup = asyncio.create_task(test.start())
        await asyncio.wait((setup, receiving), return_when=asyncio.FIRST_COMPLETED)
        if not setup.done():
            # The window went away or spoke during setup: either way the test ends.
            await test.close(WINDOW_CLOSED)
            await asyncio.gather(setup, return_exceptions=True)
            return
        await setup  # raises ApiError
        await websocket.send_json({
            "type": "ready",
            "test_id": test.test_id,
            "calls_url": CALLS_PATH,
            "client_secret": await test.mint(),
        })
        while True:
            ended = asyncio.create_task(test.ended.wait())
            try:
                await asyncio.wait((receiving, ended), return_when=asyncio.FIRST_COMPLETED)
            finally:
                ended.cancel()
            if test.ended.is_set():
                await websocket.send_json({"type": "closed", "message": test.reason or STOPPED})
                return
            message = receiving.result()
            if message["type"] == "websocket.disconnect":
                return
            receiving = asyncio.create_task(websocket.receive())
            kind = _control(message)
            if kind == "stop":
                await test.close(STOPPED)
                await websocket.send_json({"type": "closed", "message": STOPPED})
                return
            await websocket.send_json({"type": "secret", "client_secret": await test.mint()})
    except (WebSocketDisconnect, OSError):
        pass
    except Exception as exc:
        message = exc.message if isinstance(exc, ApiError) else SETUP_FAILED
        if not isinstance(exc, ApiError):
            logger.warning("The browser test failed: %s", type(exc).__name__)
        with suppress(WebSocketDisconnect, RuntimeError, OSError):
            await websocket.send_json({"type": "error", "message": message})
    finally:
        # ASGI may cancel the handler as soon as the tab closes: finish the cleanup anyway.
        with CancelScope(shield=True):
            if receiving is not None:
                receiving.cancel()
                await asyncio.gather(receiving, return_exceptions=True)
            if test is not None:
                await test.close(WINDOW_CLOSED)
            with suppress(WebSocketDisconnect, RuntimeError, OSError):
                await websocket.close()


def _control(message: dict) -> str:
    text = message.get("text")
    if text is None or len(text) > MAX_MESSAGE_CHARS:
        raise ApiError(422, "Ungültige Nachricht an den Mikrofontest.")
    try:
        control = json.loads(text)
    except ValueError:
        control = None
    kind = control.get("type") if isinstance(control, dict) else None
    if kind not in ("secret", "stop"):
        raise ApiError(422, "Unbekannte Nachricht an den Mikrofontest.")
    return kind


async def browser_test_call(request: Request) -> Response:
    """``POST /api/browser-test/calls``: the SDP offer of the running test's browser."""
    if not page_allowed(request.headers, request.url.hostname):
        return PlainTextResponse(NOT_ALLOWED, 403)
    runtime: Runtime = request.app.state.runtime
    with runtime.lock:
        test = runtime.browser_test
    gateway = test.gateway if test is not None and test.ready else None
    if gateway is None:
        return PlainTextResponse("Kein Mikrofontest aktiv.", 409)
    return await gateway.webrtc_fastapi(request)


async def retired_browser_audio(websocket: WebSocket) -> None:
    """The old PCM socket: tells the current UI that the test moved (until E2 switches it)."""
    await websocket.accept()
    with suppress(WebSocketDisconnect, RuntimeError, OSError):
        await websocket.send_json({
            "type": "error",
            "message": "Der Mikrofontest wird auf eine neue Audioverbindung umgestellt "
            "und ist in dieser Version noch nicht verfügbar.",
        })
        await websocket.close()
