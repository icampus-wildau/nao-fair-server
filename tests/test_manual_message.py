"""Typed operator messages on the robot's Zuruf session (vschroeter/Zuruf#487).

A typed message is ``session.submit_text`` (source ``operator``): a text turn the robot
answers aloud, shown from the session's history. It replaces the booth's
``PipecatSession.send_message`` tests. Simulated: fake NAOqi, fake bridge, a held answer
backend.
"""

from __future__ import annotations

import asyncio

import pytest

from nao_fair.runtime import ApiError
from session_support import FakeOpener, HeldBackend, LiveRobot, run, until


def test_manual_message_starts_a_text_turn_and_runs_the_model(tmp_path, monkeypatch):
    async def scenario():
        backend = HeldBackend()
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            await robot.connect()
            robot.drain()
            await robot.runtime.send_message("Hallo NAO")
            await until(lambda: len(robot.runtime.transcript) == 2)
            assert backend.asked and "Hallo NAO" in backend.asked[-1]
            assert [(line["speaker"], line["text"]) for line in robot.runtime.transcript] == [
                ("visitor", "Hallo NAO"),
                ("nao", "Okay."),
            ]
            assert robot.nao.said == ["Okay."]
            states = [item["state"] for item in robot.drain() if item["type"] == "conversation.state_changed"]
            assert states[:2] == ["thinking", "speaking"]

    run(scenario)


def test_a_second_message_while_the_robot_answers_is_refused(tmp_path, monkeypatch):
    async def scenario():
        backend = HeldBackend()
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            await robot.connect()
            backend.hold = asyncio.Event()
            await robot.runtime.send_message("Erste Frage")
            await until(lambda: robot.runtime.conversation_state == "thinking")
            with pytest.raises(ApiError) as refused:
                await robot.runtime.send_message("Noch eine Nachricht")
            assert refused.value.status == 409
            backend.hold.set()
            await until(lambda: len(robot.runtime.transcript) == 2)
            assert len(backend.asked) == 1

    run(scenario)


def test_manual_stop_phrase_does_not_run_the_model_and_clears(tmp_path, monkeypatch):
    async def scenario():
        backend = HeldBackend()
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            await robot.connect()
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(robot.runtime.transcript) == 2)
            asked = len(backend.asked)
            await robot.runtime.send_message("NAO stopp")
            await until(lambda: robot.runtime.transcript == [])
            await asyncio.sleep(0.3)
            assert len(backend.asked) == asked  # a command, not a question
            assert robot.runtime._conversation.history() == []

    run(scenario)
