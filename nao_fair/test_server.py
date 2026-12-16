"""Test-only process for the operator console.

``python -m nao_fair`` / ``main()`` / ``create_app()`` do not import this
module and grow no route, flag, or environment variable for the driver.
"""

from __future__ import annotations

import asyncio
from typing import Any

import uvicorn
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from zuruf import Answer, Credentials, ProjectOverlay, ServiceError, ZurufDevice, ZurufProject, ZurufSession

from nao_fair.app import create_app
from nao_fair.runtime import ApiError, Runtime
from nao_fair.test_driver import TestDriver

_router = APIRouter()


def create_test_app() -> FastAPI:
    services = BrowserTestServices()
    app = create_app(
        driver=TestDriver(name="NAO-Messe"),
        serve_frontend=False,
        open_session=services.open,
        prepare_project=services.prepare,
    )
    app.state.browser_test_services = services
    app.include_router(_router)
    app.include_router(_browser_router)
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


async def _apply(runtime: Runtime, driver: TestDriver, events: list) -> None:
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "picture":
            await _apply_picture(runtime, driver, event)
        elif kind == "conversation.state_changed":
            driver.set_conversation_state(str(event.get("state") or ""))
        elif kind == "transcript.message":
            driver.append_transcript(str(event.get("speaker") or ""), str(event.get("text") or ""))
        elif kind == "sensor.pressed":
            driver.press(str(event.get("sensor_id") or ""))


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
        driver.set_conversation_state(str(event.get("conversation_state") or "idle"))
        transcript = event.get("transcript") or []
        if isinstance(transcript, list):
            for line in transcript:
                if not isinstance(line, dict):
                    continue
                speaker = line.get("speaker")
                text = line.get("text")
                if speaker in ("visitor", "nao") and isinstance(text, str):
                    driver.append_transcript(speaker, text)
    elif state == "disconnected":
        await asyncio.to_thread(driver.end_connection)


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


# ---------------------------------------------------------------- browser microphone test
# The page's browser test (vschroeter/Zuruf#497) runs its real Zuruf session, gateway and
# WebRTC call; only the cloud services are fakes: Zuruf's fake STT, which hears the same
# demo text in every turn, and scripted answers instead of the model. No keys are used.

_browser_router = APIRouter(prefix="/api/test/browser-test")


class BrowserTestServices:
    """Session hooks and answer backend for the browser test; each turn takes the next
    scripted answer: sentences streamed ``pause`` seconds apart, or a service failure."""

    def __init__(self) -> None:
        self.script: list[dict] = []
        self.questions: list[str] = []

    def prepare(self, project: ZurufProject) -> ZurufProject:
        overlay = ProjectOverlay(
            label="browser test services",
            services={
                "stt": {"provider": "fake", "vocabulary": [], "options": {}},
                "llm": {"provider": "fake"},
            },
            session={
                "turn_detection": "vad",
                "silence_seconds": 0.6,
                "delivery_timeout_seconds": 60.0,
                "feedback": {"cooldown_seconds": 0.0},
            },
        )
        return project.with_overlay(overlay)

    async def open(self, project: ZurufProject, credentials: Credentials, device: ZurufDevice) -> ZurufSession:
        return await ZurufSession.open(project, credentials=Credentials({}), device=device, backend=self)

    async def reply(self, question: str, *, on_text=None, **_: Any) -> Answer:
        self.questions.append(question)
        step = self.script.pop(0) if self.script else {"sentences": ["Ja."]}
        if step.get("fail"):
            raise ServiceError(step["fail"])
        sentences = step["sentences"]
        for index, sentence in enumerate(sentences):
            if index:
                await asyncio.sleep(step.get("pause", 0.0))
            if on_text is not None:
                # The space after a sentence tells Zuruf it is complete, as a model's stream does.
                await on_text(sentence if index == len(sentences) - 1 else sentence + " ")
        return Answer(text=" ".join(sentences), model="scripted", language="de")


@_browser_router.post("/script")
async def script_browser_answers(request: Request) -> dict:
    """Replaces the queued answers: ``[{"sentences": [...], "pause": s} | {"fail": code}]``."""
    services: BrowserTestServices = request.app.state.browser_test_services
    services.script[:] = await request.json()
    services.questions.clear()
    return {"queued": len(services.script)}


@_browser_router.get("/state")
def browser_test_state(request: Request) -> dict:
    services: BrowserTestServices = request.app.state.browser_test_services
    runtime: Runtime = request.app.state.runtime
    with runtime.lock:
        test = runtime.browser_test
    session = test.session if test is not None else None
    gateway = test.gateway if test is not None else None
    return {
        "running": test is not None,
        "state": str(session.state) if session is not None else None,
        "history": [dict(message) for message in session.history] if session is not None else [],
        "clients": [client.role for client in gateway.clients] if gateway is not None else [],
        "questions": services.questions,
    }


def main() -> None:
    uvicorn.run(create_test_app(), host="127.0.0.1", port=8000, log_level="info")


if __name__ == "__main__":
    main()
