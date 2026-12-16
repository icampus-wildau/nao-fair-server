"""The robot's embedded Zuruf session: who opens and closes it, and what its events do.

See vschroeter/Zuruf#486 and #500. Everything is simulated: fake NAOqi, fake bridge,
Zuruf's fake STT and echo answers.
"""

from __future__ import annotations

import asyncio
import logging
import re

import pytest
from zuruf import ContextError, SessionEvent, State, TurnSpan

from nao_fair.app import events
from nao_fair.conversation import turn_timings
from nao_fair.operator_state import system_report
from nao_fair.robot.device import Nao
from nao_fair.runtime import ApiError
from session_support import RELAY, FakeOpener, LiveRobot, conversation_tasks, lines, run, until


def test_connect_opens_one_session_with_the_nao_device_and_disconnect_closes_it(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            for _ in range(3):  # repeated open/close leaves no task or stale state
                await robot.connect()
                conversation = robot.runtime._conversation
                assert isinstance(conversation.session.device, Nao)
                assert robot.links[-1]._device is conversation.session.device
                # The session gets the composed project: the robot's name, Fair's settings.
                assert robot.opener.projects[-1].assistant.name == "Milo"
                await until(lambda: robot.runtime._bridge_ready is True)

                await robot.runtime.start_conversation()
                await until(lambda: robot.runtime.conversation_state == "listening")

                await robot.runtime.disconnect()  # teardown while listening
                assert conversation.closed and conversation.session.state == State.CLOSED
                assert robot.runtime._conversation is None
                assert robot.runtime.conversation_state == "idle" and lines(robot) == []
                assert robot.links[-1]._device is None and robot.nao.closed
                assert conversation_tasks() == []
                await asyncio.wait_for(robot.bridge.laptop_closed.wait(), 2)
                robot.bridge.laptop_closed.clear()
            await asyncio.sleep(0.5)
            assert robot.bridge.open == 0
            assert len(robot.opener.sessions) == 3

    run(scenario)


def test_a_typed_message_is_answered_aloud_and_shown_from_the_session_history(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            robot.drain()
            await robot.runtime.send_message("Wie spät ist es?")
            await until(lambda: len(lines(robot)) == 2)
            visitor, nao = lines(robot)
            assert (visitor["speaker"], visitor["text"]) == ("visitor", "Wie spät ist es?")
            assert nao["speaker"] == "nao" and nao["text"]
            assert robot.nao.said  # the echo was spoken through NAOqi
            # Fair relays neither the state nor the lines (vschroeter/Zuruf#494).
            assert not {item["type"] for item in robot.drain()} & set(RELAY)

    run(scenario)


def test_a_failed_session_leaves_the_robot_connected_for_local_actions(tmp_path, monkeypatch):
    async def scenario():
        opener = FakeOpener(fail=ContextError("OPENAI_API_KEY is missing or invalid."))
        async with LiveRobot(tmp_path, monkeypatch, opener) as robot:
            connected = await robot.runtime.connect("127.0.0.1")
            assert connected["state"] == "connected"
            await until(lambda: robot.runtime._conversation_task is not None and robot.runtime._conversation_task.done())
            failures = [item for item in robot.drain() if item["type"] == "action.failed"]
            assert failures and failures[0]["action"] == "conversation"
            assert "OPENAI_API_KEY" in failures[0]["error"]

            await robot.runtime.speak("Hallo, ich bin NAO.")
            assert robot.nao.said == ["Hallo, ich bin NAO."]
            await robot.runtime.stop_conversation()  # stop still works without a session
            with pytest.raises(ApiError) as refused:
                await robot.runtime.start_conversation()
            assert refused.value.status == 409
            assert robot.runtime.connection.state == "connected"

            # With the keys back, the next activation opens the session.
            opener.fail = None
            await robot.runtime.start_conversation()
            assert robot.runtime._conversation is not None
            await until(lambda: robot.runtime.conversation_state == "listening")

    run(scenario)


def test_a_closed_operator_window_leaves_the_robot_session_open(tmp_path, monkeypatch):
    class Socket:
        def __init__(self, app):
            self.app = app
            self.sent = []

        async def accept(self):
            pass

        async def send_json(self, payload):
            self.sent.append(payload)

        async def receive(self):
            return {"type": "websocket.disconnect", "code": 1000}

    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            conversation = robot.runtime._conversation
            await asyncio.wait_for(events(Socket(robot.app)), timeout=1)
            assert robot.runtime._conversation is conversation and not conversation.closed
            await robot.runtime.start_conversation()
            await until(lambda: robot.runtime.conversation_state == "listening")

    run(scenario)


def test_the_idle_reset_comes_from_zuruf_and_clears_the_lines_once(tmp_path, monkeypatch):
    async def scenario():
        opener = FakeOpener(session={"history_reset_seconds": 0.5})
        async with LiveRobot(tmp_path, monkeypatch, opener) as robot:
            await robot.connect()
            with robot.runtime._conversation.session.subscribe("history_cleared") as cleared:
                await robot.runtime.send_message("Hallo")
                await until(lambda: len(lines(robot)) == 2)
                await until(lambda: lines(robot) == [], timeout=5)
                await asyncio.sleep(1.0)
                reasons = [cleared.get_nowait().text for _ in range(cleared.qsize())]
            # The windows clear on Zuruf's one `history_cleared` (reason idle).
            assert reasons == ["idle"]

    run(scenario)


def test_stop_and_clear_forgets_and_stop_keeps_the_history(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(lines(robot)) == 2)
            await robot.runtime.stop_conversation()
            assert len(lines(robot)) == 2
            await robot.runtime.stop_and_clear()
            assert lines(robot) == []

    run(scenario)


def test_events_of_a_replaced_session_are_dropped(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            old = robot.runtime._conversation
            # Apply keeps the session since B3 (#487); a reconnect replaces it.
            await robot.runtime.disconnect()
            await robot.connect()
            assert robot.runtime._conversation not in (None, old)
            assert old.closed
            robot.drain()
            late = SessionEvent(kind="error", state=State.READY, turn_id=None, text="stt_connection")
            robot.runtime._on_session_event(old, late)
            assert robot.drain() == []  # no `action.failed` for the old session

    run(scenario)


def test_server_shutdown_while_the_robot_speaks_closes_session_then_link(tmp_path, monkeypatch):
    async def scenario():
        robot = LiveRobot(tmp_path, monkeypatch)
        async with robot:
            await robot.connect()
            conversation = robot.runtime._conversation
            link = robot.links[-1]
            speaking = asyncio.Event()

            async def endless(text):
                speaking.set()
                await asyncio.Event().wait()

            link.say_answer = endless
            await robot.runtime.send_message("Erzähl etwas.")
            await asyncio.wait_for(speaking.wait(), 5)
            assert robot.runtime.conversation_state == "speaking"
        assert conversation.closed and robot.nao.closed
        assert robot.nao.memory.leases == [] or robot.nao.memory.leases[-1] == "release"
        assert conversation_tasks() == []

    run(scenario)


def test_the_system_report_reads_the_bridge_the_session_reads(tmp_path, monkeypatch):
    """It looked for the booth's transport, which no longer exists, and so said "waiting"
    for a ready bridge (#500); it now asks the session's bridge source."""

    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await until(lambda: robot.runtime._bridge_ready is True)
            report = await system_report(robot.runtime)
            assert report["checks"]["bridge"]["state"] == "ready"
            assert "verbunden" not in report["checks"]["bridge"]["detail"]
            assert set(report) == {"api_version", "started_at", "checks", "conversation_ready"}

    run(scenario)


def test_turn_timings_sum_the_spans_per_component_and_skip_instants():
    spans = [
        TurnSpan("stt", "transcribe", 0.0, 120.0, attrs={"text": "Wie spät ist es?"}),
        TurnSpan("llm", "ttfb", 130.0, 400.0),
        TurnSpan("llm", "reply", 400.0, 450.5),
        TurnSpan("session", "committed", 125.0),
    ]
    assert turn_timings(spans) == {"stt": 120.0, "llm": 320.5}
    assert turn_timings(None) == {}


def test_every_turn_logs_its_timings_without_the_visitors_words(tmp_path, monkeypatch, caplog):
    """The booth's session log is replaced by Zuruf's ``turn_finished`` spans (#500)."""

    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            with caplog.at_level(logging.INFO, logger="nao_fair.conversation"):
                await robot.runtime.send_message("Geheime Frage zum Stand")
                await until(lambda: any("timings in ms" in record.getMessage() for record in caplog.records))
            timing = [record.getMessage() for record in caplog.records if "timings in ms" in record.getMessage()]
            assert len(timing) == 1 and re.search(r"\w+=\d+", timing[0])
            assert "Geheime" not in caplog.text and "Echo" not in caplog.text

    run(scenario)


def _robot_draft(runtime) -> dict:
    from nao_fair.models import RobotDraft

    return {key: getattr(runtime.applied, key) for key in RobotDraft.model_fields}
