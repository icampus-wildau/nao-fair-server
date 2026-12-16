"""A live robot for session lifecycle tests: fake NAOqi, fake bridge, Zuruf's fake services.

``LiveLink.open`` is replaced by a link to ``FakeNao`` whose microphone dials a
``FakeBridge`` on 127.0.0.1. The runtime opens its real ``ZurufSession`` through
``FakeOpener``, which keeps the composed project and only swaps Gladia and OpenAI for
Zuruf's ``fake`` STT and echo answers, so no key and no network is needed. The test
driver (``nao_fair.test_driver``) stays separate: it runs no session.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from zuruf import Answer, Credentials, ProjectOverlay, ZurufDevice, ZurufProject, ZurufSession

from nao_fair.app import create_app
from nao_fair.robot.live import LiveLink
from test_bridge_microphone import FORMAT, TOKEN, FakeBridge, FakeNao

ADDRESS = "127.0.0.1"


class FakeOpener:
    """Opens the session with fake services; records every session and can hold or fail."""

    def __init__(
        self,
        *,
        session: dict[str, Any] | None = None,
        fail: Exception | None = None,
        backend: Any = None,
    ) -> None:
        self.session_settings = session or {}
        self.fail = fail
        self.backend = backend
        self.break_services = False
        """Next projects keep Gladia without a key, so ``session.apply`` fails."""
        self.hold: asyncio.Event | None = None
        self.started = asyncio.Event()
        self.sessions: list[ZurufSession] = []
        self.projects: list[ZurufProject] = []

    def prepare(self, project: ZurufProject) -> ZurufProject:
        """The runtime's project hook: on open and on Apply, fake services, Fair's rest.

        ``provider = "none"`` for the model (LLM off) stays; otherwise echo answers.
        """
        llm = {"provider": "none"} if project.services.llm.provider == "none" else {"provider": "fake"}
        services: dict[str, Any] = {"llm": llm}
        if not self.break_services:
            services["stt"] = {"provider": "fake", "vocabulary": [], "options": {}}
        overlay = ProjectOverlay(
            label="test services",
            services=services,
            session={"turn_detection": "vad", **self.session_settings},
        )
        return project.with_overlay(overlay)

    async def __call__(self, project: ZurufProject, credentials: Credentials, device: ZurufDevice) -> ZurufSession:
        self.started.set()
        self.projects.append(project)
        if self.hold is not None:
            await self.hold.wait()
        if self.fail is not None:
            raise self.fail
        session = await ZurufSession.open(
            project, credentials=Credentials({}), device=device, backend=self.backend
        )
        self.sessions.append(session)
        return session


class HeldBackend:
    """An answer backend (Zuruf's ``AnswerBackend``) that can hold the robot in thinking."""

    def __init__(self) -> None:
        self.hold: asyncio.Event | None = None
        self.asked: list[str] = []

    async def reply(self, question: str, **kwargs: Any) -> Answer:
        self.asked.append(question)
        if self.hold is not None:
            await self.hold.wait()
        return Answer(text="Okay.", model="held", language="de")


class LiveRobot:
    """``async with LiveRobot(tmp_path, monkeypatch) as robot``: an app whose connect reaches FakeNao."""

    def __init__(self, tmp_path, monkeypatch, opener: FakeOpener | None = None, *, script=None) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.opener = opener or FakeOpener()
        self.script = script or [FORMAT, "STREAM"]
        self.naos: list[FakeNao] = []
        self.links: list[LiveLink] = []

    async def __aenter__(self) -> LiveRobot:
        self.bridge = await FakeBridge(self.script).__aenter__()
        from nao_fair.robot import probe

        async def reachable(host, port, timeout=0.5):
            return True

        async def open_link(*, runtime, address, ports, bridge_port, bridge_token, applied):
            nao = FakeNao()
            nao.audio = SimpleNamespace(service=SimpleNamespace(setOutputVolume=lambda volume: None))
            nao.tts.set_speed = lambda speed: None
            nao.tts.set_language = lambda language: None
            link = LiveLink(runtime, nao, "Milo")
            link._address, link._bridge_port, link._bridge_token = address, self.bridge.port, TOKEN
            link.autostart_synced = True
            link.open_microphone(applied)
            self.naos.append(nao)
            self.links.append(link)
            return link

        self.monkeypatch.setattr(probe, "tcp_accepts", reachable)
        self.monkeypatch.setattr(LiveLink, "open", open_link)
        app = create_app(
            db_path=self.tmp_path / "fair.sqlite",
            secrets_path=self.tmp_path / "secrets.json",
            open_session=self.opener,
            prepare_project=self.opener.prepare,
            serve_frontend=False,
        )
        self.app = app
        self.runtime = app.state.runtime
        self.runtime.attach_loop(asyncio.get_running_loop())
        self.events = self.runtime.hub.subscribe()
        return self

    async def __aexit__(self, *args) -> None:
        await self.runtime.shutdown()
        await self.bridge.__aexit__(*args)

    async def connect(self) -> None:
        connected = await self.runtime.connect(ADDRESS)
        assert connected["state"] == "connected"
        await until(lambda: self.runtime._conversation is not None)

    @property
    def nao(self) -> FakeNao:
        return self.naos[-1]

    def drain(self) -> list[dict]:
        seen = []
        while not self.events.empty():
            seen.append(self.events.get_nowait())
        return seen


def lines(robot: Any) -> list[dict[str, str]]:
    """The visible lines: the user and assistant messages of the open session's history.

    Windows read them over the operator channel (vschroeter/Zuruf#494); Fair keeps no copy.
    Without an open session there are none.
    """
    runtime = getattr(robot, "runtime", robot)
    conversation = runtime._conversation
    if conversation is None:
        return []
    return [
        {"speaker": "visitor" if message["role"] == "user" else "nao", "text": str(message.get("content") or "").strip()}
        for message in conversation.history()
        if message.get("role") in ("user", "assistant")
    ]


RELAY = ("conversation.state_changed", "transcript.message", "transcript.replaced")
"""Fair's former conversation relay; the hub must never emit these again."""


async def until(ready: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not ready():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


def conversation_tasks() -> list[asyncio.Task]:
    """Fair's own conversation tasks that are still running."""
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name() in ("conversation-open", "conversation-events") and not task.done()
    ]


def run(scenario) -> None:
    asyncio.run(asyncio.wait_for(scenario(), 60))
