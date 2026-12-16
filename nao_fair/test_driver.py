"""Test-only stand-in for a connected robot.

Production ``main()`` never constructs this. A press reports the sensor and
does not run the bound action.

A plain ``TestDriver`` connects without a link, so no conversation session opens.
``TestDriver(session=True)`` (the Playwright backend, ``nao_fair.test_server``) hands the
runtime a ``FakeLink`` whose ``zuruf_device()`` is a ``TextDevice``: the runtime then opens
a real ``ZurufSession`` with Zuruf's fake STT and a ``ScriptedBackend`` (no key, no
network), and the operator channel ``/api/zuruf`` serves it (vschroeter/Zuruf#494).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from zuruf import (
    Answer,
    AnswerStream,
    Credentials,
    ProjectOverlay,
    ZurufDevice,
    ZurufProject,
    ZurufSession,
)

if TYPE_CHECKING:
    from nao_fair.runtime import Runtime


class ScriptedBackend:
    """An answer backend (Zuruf's ``AnswerBackend``) that answers with queued texts.

    ``hold`` keeps the robot thinking until it is released.
    """

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.hold: asyncio.Event | None = None

    async def reply(self, question: str, **kwargs: Any) -> Answer:
        del kwargs
        if self.hold is not None:
            await self.hold.wait()
        text = self.answers.pop(0) if self.answers else f"Echo: {question}"
        return Answer(text=text, model="scripted", language="de")


class TextDevice(ZurufDevice):
    """A robot without a microphone that speaks each sentence at once, or holds speaking."""

    def __init__(self) -> None:
        self.hold: asyncio.Event | None = None
        self.speaking = asyncio.Event()
        self.spoken: list[str] = []

    async def speak(self, answer: AnswerStream) -> None:
        async for sentence in answer.sentences():
            self.spoken.append(sentence.text)
            self.speaking.set()
            if self.hold is not None:
                await self.hold.wait()


class FakeLink:
    """What the runtime calls on a robot link, without NAOqi: every robot action succeeds."""

    autostart_synced = True
    _closing = False

    def __init__(self, robot_name: str) -> None:
        self.robot_name = robot_name
        self.device: TextDevice | None = None

    def zuruf_device(self) -> TextDevice:
        self.device = TextDevice()
        return self.device

    def bridge_readiness(self) -> bool:
        return True

    def bridge_socket_open(self) -> bool:
        return True

    def autostart_answering(self) -> bool:
        return False

    async def close(self) -> None:
        self._closing = True

    async def on_applied(self, applied: Any, screen: str) -> None:
        return None

    async def on_audio_changed(self, applied: Any) -> None:
        return None

    async def sync_autostart(self, applied: Any) -> bool:
        return True

    async def speak(self, text: str, action_key: str | None = None, **kwargs: Any) -> None:
        return None

    async def speak_announcement(self, text: str) -> None:
        return None

    async def speak_dialog_line(
        self, text: str, delivery: str, motion: str | None, started: Any, current: Any = None
    ) -> bool:
        if current is not None and not current():
            return False
        await started()
        return True

    async def stop_speech(self) -> None:
        return None

    async def execute_motion(self, motion: str) -> None:
        return None

    async def stop_motion(self) -> None:
        return None

    async def hush_for_reset(self) -> None:
        return None

    async def read_dialog_position(self) -> dict | None:
        return None

    async def write_dialog_position(self, position: dict | None) -> None:
        return None


class FakeServices:
    """The runtime's session opener and project hook for a ``TestDriver(session=True)``."""

    def __init__(self) -> None:
        self.backend = ScriptedBackend()

    def prepare(self, project: ZurufProject) -> ZurufProject:
        llm = {"provider": "none"} if project.services.llm.provider == "none" else {"provider": "fake"}
        overlay = ProjectOverlay(
            label="test services",
            services={"llm": llm, "stt": {"provider": "fake", "vocabulary": [], "options": {}}},
        )
        return project.with_overlay(overlay)

    async def open(self, project: ZurufProject, credentials: Credentials, device: ZurufDevice) -> ZurufSession:
        del credentials
        return await ZurufSession.open(project, credentials=Credentials({}), device=device, backend=self.backend)


class TestDriver:
    __test__ = False

    def __init__(self, name: str = "NAO", refuse: str | None = None, *, session: bool = False) -> None:
        self.name = name
        self.refuse = refuse
        self.services = FakeServices() if session else None
        self.link: FakeLink | None = None
        self._runtime: Runtime | None = None

    def attach(self, runtime: Runtime) -> None:
        self._runtime = runtime

    async def open(self, address: str) -> str:
        del address
        if self.refuse:
            raise ConnectionError(self.refuse)
        return self.name

    def open_link(self) -> FakeLink | None:
        """The link of a new connection: ``None`` (no session) unless ``session=True``."""
        if self.services is None:
            return None
        self.link = FakeLink(self.name)
        return self.link

    def _runtime_or_raise(self) -> Runtime:
        if self._runtime is None:
            raise RuntimeError("driver is not attached")
        return self._runtime

    def press(self, sensor_id: str) -> None:
        self._runtime_or_raise().driver_press(sensor_id)

    def end_connection(self) -> None:
        self._runtime_or_raise().driver_end_connection()
