"""One speaker for answers, fixed phrases, dialog lines and resets (vschroeter/Zuruf#492).

Simulated like ``test_native_speech.py``: a real ``ZurufSession`` with fake STT and a
scripted or held answer backend, a fake bridge, and ``DelayedTts`` for ALTextToSpeech,
which counts a post while another one still sounds as an overlap. Nothing here measures
the real robot.
"""

from __future__ import annotations

import asyncio

import pytest

from nao_fair.models import Dialog, DialogLine
from session_support import FakeOpener, HeldBackend, LiveRobot, run, until
from test_native_speech import SCRIPTED, THREE, DelayedTts, ScriptedBackend, answers, settle, speaking_robot

SENTENCES = ["Erster Satz über NAO.", 'Zweiter Satz - mit "Zitat".', "Dritter Satz."]


def use_dialog(robot: LiveRobot) -> None:
    dialog = Dialog(
        id="tour",
        name="Tour",
        idle_reset_secs=None,
        lines=[
            DialogLine(id="a", text="Erste Zeile."),
            DialogLine(id="h", text="Was meinst du?", speaker="human"),
            DialogLine(id="b", text="Zweite Zeile."),
        ],
    )
    runtime = robot.runtime
    runtime.applied = runtime.applied.model_copy(update={"dialogs": [dialog], "active_dialog_id": "tour"})


def history_text(robot: LiveRobot) -> str:
    return " ".join(str(m.get("content") or "") for m in robot.runtime._conversation.history())


def scripted(robot: LiveRobot) -> list[tuple[str, str]]:
    """The robot's scripted lines in the session history, as ``(source, text)``."""
    return [
        (m["source"], m["content"])
        for m in robot.runtime._conversation.history()
        if m["role"] == "assistant" and m.get("source") in SCRIPTED
    ]


def test_a_fixed_phrase_waits_for_the_answer_and_enters_the_history_once(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=ScriptedBackend(THREE))) as robot:
            tts = DelayedTts(0.3)
            await speaking_robot(robot, tts)
            session = robot.runtime._conversation.session
            with session.subscribe("external_speech_started", "external_speech_ended") as lines:
                await robot.runtime.send_message("Erzähl etwas.")
                await until(lambda: len(tts.posted) == 1)
                await robot.runtime.speak("Hallo!", action_key="trigger:left_hand:tap")
                started = await asyncio.wait_for(lines.get(), 1)
                ended = await asyncio.wait_for(lines.get(), 1)
            assert tts.said == [*SENTENCES, "Hallo!"]
            assert tts.overlaps == 0
            assert started.source == "phrase" and ended.source == "phrase"
            assert ended.text == "Hallo!"
            await until(lambda: robot.runtime.conversation_state == "idle")
            assert [m["content"] for m in answers(robot)] == [THREE]
            assert scripted(robot) == [("phrase", "Hallo!")]  # once, after the answer
            assert history_text(robot).endswith("Hallo!")

    run(scenario)


def test_a_scripted_line_enters_the_history_as_written_not_as_pronounced(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            tts = DelayedTts(0.1)
            await speaking_robot(robot, tts)
            await robot.runtime.speak('Hallo – das ist „NAO“…')
            assert tts.said == ['Hallo - das ist "NAO"...']  # the robot's plain copy
            assert scripted(robot) == [("phrase", "Hallo – das ist „NAO“…")]

    run(scenario)


def test_while_a_phrase_sounds_no_turn_listens_and_an_answer_waits_for_its_end(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=ScriptedBackend("Okay."))) as robot:
            tts = DelayedTts(0.1)
            tts.durations = [1.0]
            await speaking_robot(robot, tts)
            conversation = robot.runtime._conversation
            session = conversation.session
            phrase = asyncio.create_task(robot.runtime.speak("Willkommen am Stand!"))
            await until(lambda: len(tts.posted) == 1)
            assert session.external_speech_active
            assert not await session.activate()  # the robot's own voice opens no turn
            await until(lambda: robot.runtime.conversation_state == "speaking")
            assert await conversation.submit_text("Wer bist du?")
            for _ in range(5):  # no session event overwrites the phrase's "speaking"
                await asyncio.sleep(0.1)
                assert robot.runtime.conversation_state == "speaking"
                assert len(tts.posted) == 1
            await phrase
            await until(lambda: len(tts.posted) == 2)
            assert tts.said == ["Willkommen am Stand!", "Okay."]
            assert tts.overlaps == 0 and tts.posted[1].started >= tts.posted[0].ends
            await until(lambda: robot.runtime.conversation_state == "idle")
            assert scripted(robot) == [("phrase", "Willkommen am Stand!")]
            assert [m["content"] for m in answers(robot)] == ["Okay."]

    run(scenario)


def test_without_a_session_a_phrase_shows_speaking_and_returns_to_idle(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(fail=RuntimeError("no keys"))) as robot:
            await robot.runtime.connect("127.0.0.1")
            tts = DelayedTts(0.4)
            robot.nao.tts = tts
            states = []
            phrase = asyncio.create_task(robot.runtime.speak("Hallo!"))
            await until(lambda: len(tts.posted) == 1)
            states.append(robot.runtime.conversation_state)
            await phrase
            states.append(robot.runtime.conversation_state)
            assert states == ["speaking", "idle"]

    run(scenario)


def test_a_dialog_line_ends_the_answer_through_the_session_and_takes_the_speaker(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=ScriptedBackend(THREE))) as robot:
            tts = DelayedTts(0.2)
            tts.durations = [3.0]
            await speaking_robot(robot, tts)
            use_dialog(robot)
            session = robot.runtime._conversation.session
            with session.subscribe("error", "interrupted") as events:
                await robot.runtime.send_message("Erzähl etwas.")
                await until(lambda: len(tts.posted) == 1)
                await robot.runtime.test_dialog("dialog_next")
                event = await asyncio.wait_for(events.get(), 1)
            assert event.kind == "interrupted"  # not device_error
            assert tts.posted[0].cut and tts.said[1] == "Erste Zeile."
            assert robot.runtime._dialog_position["line_id"] == "a"
            await settle(0.8)
            assert len(tts.posted) == 2 and tts.overlaps == 0  # the answer never goes on
            assert scripted(robot) == [("dialog", "Erste Zeile.")]
            assert "Erster Satz" in answers(robot)[0]["content"]  # its spoken part stays

    run(scenario)


def test_reset_while_thinking_drops_the_answer_announces_then_listens(tmp_path, monkeypatch):
    async def scenario():
        backend = HeldBackend()
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(0.3)
            await speaking_robot(robot, tts)
            use_dialog(robot)
            await robot.runtime.send_message("Erste Frage")
            await until(lambda: tts.said == ["Okay."] and robot.runtime.conversation_state == "idle")
            backend.hold = asyncio.Event()
            await robot.runtime.send_message("Zweite Frage")
            await until(lambda: backend.asked == ["Erste Frage", "Zweite Frage"])
            assert robot.runtime.conversation_state == "thinking"
            session = robot.runtime._conversation.session
            await robot.runtime.test_dialog("dialog_reset", phrase="Wir fangen von vorn an.")
            assert tts.said == ["Okay.", "Wir fangen von vorn an."]  # nothing of the answer
            backend.hold.set()
            await until(lambda: robot.runtime.conversation_state == "listening")
            assert not session.external_speech_active
            assert robot.runtime._dialog_position is None
            assert "Erste Frage" in history_text(robot)  # the conversation stays
            await settle(0.5)
            assert tts.said == ["Okay.", "Wir fangen von vorn an."] and tts.overlaps == 0
            assert scripted(robot) == [("announcement", "Wir fangen von vorn an.")]

    run(scenario)


def test_reset_while_speaking_cuts_the_answer_and_listens_after_the_announcement(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=ScriptedBackend(THREE))) as robot:
            tts = DelayedTts(0.3)
            tts.durations = [0.2, 3.0, 0.6]  # the line, the answer's first sentence, the announcement
            await speaking_robot(robot, tts)
            use_dialog(robot)
            await robot.runtime.test_dialog("dialog_next")
            await until(lambda: robot.runtime.conversation_state == "idle")
            await robot.runtime.send_message("Erzähl etwas.")
            await until(lambda: len(tts.posted) == 2)
            session = robot.runtime._conversation.session
            listened_during = []
            reset = asyncio.create_task(robot.runtime.test_dialog("dialog_reset", phrase="Von vorn."))
            await until(lambda: len(tts.posted) == 3)
            listened_during.append(robot.runtime.conversation_state)
            await reset
            assert tts.posted[1].cut and tts.said[2] == "Von vorn."
            assert listened_during == ["speaking"]  # the announcement, not a listening turn
            await until(lambda: robot.runtime.conversation_state == "listening")
            assert robot.runtime._dialog_position is None
            await settle(0.5)
            assert len(tts.posted) == 3 and tts.overlaps == 0
            assert "Erzähl etwas." in history_text(robot)
            assert not session.external_speech_active
            assert scripted(robot) == [("dialog", "Erste Zeile."), ("announcement", "Von vorn.")]

    run(scenario)


def test_reset_during_its_announcement_stops_and_repeats_it(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            tts = DelayedTts(0.3)
            tts.durations = [2.0]
            await speaking_robot(robot, tts)
            use_dialog(robot)
            first = asyncio.create_task(robot.runtime.test_dialog("dialog_reset", phrase="Achtung."))
            await until(lambda: len(tts.posted) == 1)
            queued = asyncio.create_task(robot.runtime.speak("Hallo!"))
            await asyncio.sleep(0.05)
            await robot.runtime.test_dialog("dialog_reset", phrase="Achtung.")
            await first
            await queued
            assert tts.posted[0].cut
            assert tts.said == ["Achtung.", "Achtung."]  # the queued phrase was dropped
            assert tts.overlaps == 0
            assert robot.runtime._dialog_position is None
            assert robot.runtime.conversation_state == "idle"  # no reply was running
            # The cut announcement had started (counts whole); the dropped phrase never did.
            assert scripted(robot) == [("announcement", "Achtung."), ("announcement", "Achtung.")]

    run(scenario)


def test_a_line_replaced_before_it_starts_never_speaks_or_moves_the_cursor(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=ScriptedBackend(THREE))) as robot:
            tts = DelayedTts(0.3)
            tts.durations = [3.0]
            await speaking_robot(robot, tts)
            use_dialog(robot)
            await robot.runtime.send_message("Erzähl etwas.")
            await until(lambda: len(tts.posted) == 1)
            line = asyncio.create_task(robot.runtime.test_dialog("dialog_next"))
            for _ in range(5):
                await asyncio.sleep(0)  # the line now waits for the answer to end
            await robot.runtime.test_dialog("dialog_reset", phrase="")
            await line
            await settle(0.5)
            assert "Erste Zeile." not in tts.said
            assert robot.runtime._dialog_position is None
            assert tts.overlaps == 0
            assert scripted(robot) == []  # nothing sounded, nothing in the history

    run(scenario)


def test_a_cut_line_finishing_late_keeps_the_newer_position_and_yield_ends_with_the_words(
    tmp_path, monkeypatch
):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            tts = DelayedTts(0.3)
            tts.durations = [2.0, 0.3]
            await speaking_robot(robot, tts)
            use_dialog(robot)
            first = asyncio.create_task(robot.runtime.test_dialog("dialog_next"))
            await until(lambda: robot.runtime._dialog_line_speaking)
            await robot.runtime.test_dialog("dialog_next", yield_next=True)  # dropped
            assert len(tts.posted) == 1
            await robot.runtime.test_dialog("dialog_next", yield_next=False)  # cuts it
            await first
            assert tts.said == ["Erste Zeile.", "Zweite Zeile."]  # the human line skipped
            assert tts.posted[0].cut and tts.overlaps == 0
            assert robot.runtime._dialog_position["line_id"] == "b"
            assert not robot.runtime._dialog_line_speaking
            # The cut line had started: NAOqi reports no word progress, so it counts whole.
            # The dropped yield press never sounded and left nothing.
            assert scripted(robot) == [("dialog", "Erste Zeile."), ("dialog", "Zweite Zeile.")]
            await robot.runtime.test_dialog("dialog_previous")
            assert robot.runtime._dialog_position["line_id"] == "a"

    run(scenario)


def test_a_line_that_cannot_start_leaves_nothing_in_the_history(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            tts = DelayedTts(0.1)
            link = await speaking_robot(robot, tts)

            async def no_post(normalized, delivery):
                return None

            link._post_say_locked = no_post
            await robot.runtime.speak("Hallo!")
            await settle(0.2)
            assert scripted(robot) == []
            assert not robot.runtime._conversation.session.external_speech_active

    run(scenario)


async def _stop_and_clear(robot: LiveRobot) -> None:
    await robot.runtime.stop_and_clear()


async def _robot_apply(robot: LiveRobot) -> None:
    from test_apply_stop_modes import robot_draft

    await robot.runtime.apply("robot", robot_draft(robot.runtime), robot.runtime.applied.revision)


async def _stop(robot: LiveRobot) -> None:
    await robot.runtime.stop_conversation()


@pytest.mark.parametrize(
    ("operation", "forgets"),
    [(_stop_and_clear, True), (_robot_apply, True), (_stop, False)],
    ids=["stop-and-clear", "robot-apply", "stop"],
)
def test_scripted_lines_are_kept_or_forgotten_like_the_other_lines(tmp_path, monkeypatch, operation, forgets):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            tts = DelayedTts(0.1)
            await speaking_robot(robot, tts)
            use_dialog(robot)
            await robot.runtime.speak("Hallo!")
            await robot.runtime.test_dialog("dialog_next")
            await until(lambda: len(scripted(robot)) == 2)
            assert scripted(robot) == [("phrase", "Hallo!"), ("dialog", "Erste Zeile.")]
            await operation(robot)
            await settle(0.2)
            assert scripted(robot) == ([] if forgets else [("phrase", "Hallo!"), ("dialog", "Erste Zeile.")])

    run(scenario)
