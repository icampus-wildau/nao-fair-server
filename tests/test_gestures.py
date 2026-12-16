"""The four robot gestures as device actions (vschroeter/Zuruf#491, C4).

Simulated only: a fake motion controller records what the device plays. Zuruf runs an
action only after the turn's commit (its own tests cover a draft that the join window
replaces); here the handler of each action stands for such a committed call, so "zero
motions" means a call that Zuruf never makes, or that the device refuses.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from nao_fair.robot.device import Nao
from session_support import FakeOpener, LiveRobot, run, until
from zuruf import ToolError

NAMES = ("wave", "farewell", "nod", "shake")


class FakeMotion:
    """Records every gesture the device asks the controller for."""

    def __init__(self) -> None:
        self.played: list[tuple] = []
        self.release: asyncio.Event | None = None

    async def _play(self, *item) -> None:
        self.played.append(item)
        if self.release is not None:
            await self.release.wait()

    async def wave_and_wait(self, sides):
        await self._play("wave", tuple(sides))

    async def farewell_and_wait(self, sides):
        await self._play("farewell", tuple(sides))

    async def nod_and_wait(self):
        await self._play("nod")

    async def shake_and_wait(self):
        await self._play("shake")


def robot_device() -> tuple[Nao, FakeMotion, SimpleNamespace]:
    motion = FakeMotion()
    link = SimpleNamespace(
        nao=SimpleNamespace(motion=motion), _closing=False, detach_device=lambda device: None
    )
    return Nao(link), motion, link  # type: ignore[arg-type]


async def call(nao: Nao, name: str, arguments: dict | None = None):
    return await getattr(nao, name).handler(arguments or {})


def test_the_device_offers_four_actions_with_their_schemas():
    nao, _, _ = robot_device()
    for name in NAMES:
        tool = getattr(nao, name)
        assert tool.name == name and tool.kind == "action"
        assert tool.description.strip()
    for name in ("wave", "farewell"):
        side = getattr(nao, name).input_schema["properties"]["side"]
        assert side["enum"] == ["left", "right", "both"]
        assert "required" not in getattr(nao, name).input_schema  # no side means left
    assert getattr(nao, "nod").input_schema["properties"] == {}
    assert getattr(nao, "shake").input_schema["properties"] == {}
    assert "farewell" in nao.wave.description and "wave" in nao.farewell.description
    assert "nod" in nao.shake.description and "shake" in nao.nod.description


def test_each_committed_call_plays_exactly_one_motion():
    async def scenario():
        nao, motion, _ = robot_device()
        await call(nao, "wave", {"side": "right"})
        await call(nao, "farewell", {"side": "left"})
        await call(nao, "nod")
        await call(nao, "shake")
        assert motion.played == [
            ("wave", ("right",)),
            ("farewell", ("left",)),
            ("nod",),
            ("shake",),
        ]

    run(scenario)


def test_left_right_and_both_and_the_left_default():
    async def scenario():
        nao, motion, _ = robot_device()
        await call(nao, "wave", {"side": "left"})
        await call(nao, "wave", {"side": "right"})
        await call(nao, "wave", {"side": "both"})
        await call(nao, "wave", {})
        await call(nao, "farewell", {"side": "both"})
        await call(nao, "farewell")
        await call(nao, "wave", {"side": " Both "})  # the booth tool took case and blanks
        assert motion.played == [
            ("wave", ("left",)),
            ("wave", ("right",)),
            ("wave", ("left", "right")),
            ("wave", ("left",)),
            ("farewell", ("left", "right")),
            ("farewell", ("left",)),
            ("wave", ("left", "right")),
        ]

    run(scenario)


def test_an_invalid_argument_plays_nothing():
    async def scenario():
        nao, motion, _ = robot_device()
        for name in ("wave", "farewell"):
            for bad in ("up", "", 3, None, ["left"]):
                with pytest.raises(ToolError):
                    await call(nao, name, {"side": bad})
        assert motion.played == []

    run(scenario)


def test_repeated_events_are_one_call_each_and_the_controller_drops_a_moving_chain():
    async def scenario():
        nao, motion, _ = robot_device()
        await asyncio.gather(*(call(nao, "nod") for _ in range(3)))
        # Fair asks for one motion per committed call; ``Motion.play_and_wait`` ignores a
        # play on a chain that is still moving, which is naoqi_control's rule.
        assert motion.played == [("nod",)] * 3

    run(scenario)


def test_an_unavailable_or_stopped_robot_plays_nothing():
    async def scenario():
        nao, motion, link = robot_device()
        await nao.set_available(False, "asleep")
        with pytest.raises(ToolError):
            await call(nao, "wave")
        await nao.set_available(True)
        link._closing = True
        with pytest.raises(ToolError):
            await call(nao, "nod")
        link._closing = False
        link.nao = None
        with pytest.raises(ToolError):
            await call(nao, "shake")
        assert motion.played == []

    run(scenario)


def test_cancelling_a_running_gesture_ends_it_without_a_retry():
    async def scenario():
        nao, motion, _ = robot_device()
        motion.release = asyncio.Event()
        task = asyncio.create_task(call(nao, "wave", {"side": "both"}))
        await until(lambda: motion.played)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        motion.release.set()
        await asyncio.sleep(0.05)
        assert motion.played == [("wave", ("left", "right"))]

    run(scenario)


def test_a_replaced_robot_moves_only_through_its_own_link():
    async def scenario():
        old, old_motion, _ = robot_device()
        new, new_motion, _ = robot_device()
        await old.stop()
        with pytest.raises(ToolError):
            await call(old, "nod")  # a call that still reaches the old device plays nothing
        await call(new, "nod")
        assert old_motion.played == []
        assert new_motion.played == [("nod",)]

    run(scenario)


def test_the_session_offers_the_actions_as_the_devices_tools(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener()) as robot:
            await robot.connect()
            session = robot.runtime._conversation.session
            offered = {tool.name: tool for tool in session.live_state.tools}
            for name in NAMES:
                assert offered[name].owner == "device" or offered[name].provider == "device"

    run(scenario)
