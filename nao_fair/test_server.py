"""Test-only process for the operator console.

``python -m nao_fair`` / ``main()`` / ``create_app()`` do not import this
module and grow no route, flag, or environment variable for the driver.

The connected test robot runs a real Zuruf session (fake STT, scripted answers, a
text-only device), so the console's operator channel ``/api/zuruf`` is the real one
(vschroeter/Zuruf#494). ``POST /api/test/driver`` takes ``{"events": [...]}``:

- ``{"type": "picture", "connection": {"state": "connected", "address": ...}}`` connects
  and returns once the session is open; ``"disconnected"`` ends the connection.
- ``{"type": "turn", "visitor": "Frage", "nao": "Antwort"}`` is a typed visitor turn that
  the robot answers with exactly ``nao``; it returns once the turn is in the session's
  history. ``"hold": "speaking"`` returns once the robot speaks and keeps it speaking,
  ``"hold": "thinking"`` keeps it thinking, both until ``{"type": "release"}``.
- ``{"type": "sensor.pressed", "sensor_id": ...}`` reports a press.
"""

from __future__ import annotations

import asyncio

import uvicorn
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse

from nao_fair.app import create_app
from nao_fair.runtime import ApiError, Runtime
from nao_fair.test_driver import TestDriver

_router = APIRouter()

_WAIT_SECS = 10.0


def create_test_app(**kwargs) -> FastAPI:
    driver = TestDriver(name="NAO-Messe", session=True)
    services = driver.services
    assert services is not None
    app = create_app(
        driver=driver,
        serve_frontend=False,
        open_session=services.open,
        prepare_project=services.prepare,
        **kwargs,
    )
    app.include_router(_router)
    return app


def _listener_count(runtime: Runtime) -> int:
    with runtime.hub._lock:
        return len(runtime.hub._subscribers)


async def _wait_for_listener(runtime: Runtime, timeout: float = 10.0) -> None:
    """Let an open console subscribe before events are published.

    A press is not part of the picture, so it is lost if nobody is listening
    yet. ``open_stream`` snapshots that picture under the runtime lock; taking
    the same lock afterwards keeps the snapshot ahead of these events.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _listener_count(runtime) == 0 and loop.time() < deadline:
        await asyncio.sleep(0.02)

    def barrier() -> None:
        with runtime.lock:
            return None

    await asyncio.to_thread(barrier)


async def wait_until(ready, what: str) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECS
    while not ready():
        if loop.time() > deadline:
            raise RuntimeError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


async def _apply(runtime: Runtime, driver: TestDriver, events: list) -> None:
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("an event must be an object")
        kind = event.get("type")
        if kind == "picture":
            await _apply_picture(runtime, driver, event)
        elif kind == "turn":
            await play_turn(runtime, driver, event)
        elif kind == "release":
            _release(driver)
        elif kind == "sensor.pressed":
            driver.press(str(event.get("sensor_id") or ""))
        else:
            raise ValueError(f"unknown event type: {kind}")


async def _apply_picture(runtime: Runtime, driver: TestDriver, event: dict) -> None:
    connection = event.get("connection")
    if not isinstance(connection, dict):
        return
    state = connection.get("state")
    if state == "connected":
        address = connection.get("address")
        result = await runtime.connect("" if address is None else str(address))
        if result.get("state") != "connected":
            failure = result.get("failure") or "not connected"
            raise ApiError(409, str(failure))
        if driver.services is not None:
            await wait_until(lambda: runtime._conversation is not None, "the session")
    elif state == "disconnected":
        await asyncio.to_thread(driver.end_connection)
        await wait_until(lambda: runtime.zuruf_session is None, "the session to close")


async def play_turn(runtime: Runtime, driver: TestDriver, event: dict) -> None:
    """A driver ``turn`` event (see the module docstring); also used by the server tests."""
    visitor = str(event.get("visitor") or "").strip()
    nao = str(event.get("nao") or "").strip()
    hold = event.get("hold")
    if not visitor or not nao:
        raise ValueError("a turn needs visitor and nao")
    if hold not in (None, "speaking", "thinking"):
        raise ValueError("hold is speaking or thinking")
    conversation = runtime._conversation
    services = driver.services
    link = driver.link
    if conversation is None or services is None or link is None or link.device is None:
        raise RuntimeError("no session")
    device = link.device
    services.backend.answers.append(nao)
    device.speaking.clear()
    if hold == "thinking":
        services.backend.hold = asyncio.Event()
    elif hold == "speaking":
        device.hold = asyncio.Event()
    before = len(conversation.history())
    if not await conversation.submit_text(visitor):
        raise RuntimeError("the turn was not accepted")
    if hold == "thinking":
        await wait_until(lambda: runtime.conversation_state == "thinking", "thinking")
    elif hold == "speaking":
        await wait_until(device.speaking.is_set, "speaking")
    else:
        await wait_until(lambda: len(conversation.history()) >= before + 2, "the delivered turn")


def _release(driver: TestDriver) -> None:
    services = driver.services
    link = driver.link
    if services is not None and services.backend.hold is not None:
        services.backend.hold.set()
        services.backend.hold = None
    if link is not None and link.device is not None and link.device.hold is not None:
        link.device.hold.set()
        link.device.hold = None


@_router.get("/api/test/driver")
def get_test_driver() -> dict:
    return {"ok": True}


@_router.post("/api/test/driver")
async def post_test_driver(request: Request) -> Response:
    try:
        payload = await request.json()
    except Exception as exc:
        raise ApiError(400, "invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise ApiError(400, "events must be a list")
    runtime: Runtime = request.app.state.runtime
    driver = runtime.driver
    if not isinstance(driver, TestDriver):
        raise ApiError(500, "test driver is not attached")
    await _wait_for_listener(runtime)
    try:
        await _apply(runtime, driver, payload["events"])
    except ApiError:
        raise
    except (ValueError, RuntimeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return Response(status_code=204)


def main() -> None:
    uvicorn.run(create_test_app(), host="127.0.0.1", port=8000, log_level="info")


if __name__ == "__main__":
    main()
