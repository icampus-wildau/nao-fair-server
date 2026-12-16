"""Answers through the NAO's own TTS: sentence delivery, cuts, failures (vschroeter/Zuruf#490).

Simulated: a real ``ZurufSession`` with fake STT and a scripted answer backend, a fake
bridge, and ``DelayedTts`` in place of ALTextToSpeech. A posted sentence "sounds" for a
fixed time; ``stopAll`` ends every sentence that still sounds, as NAOqi does. Nothing
here measures the real robot (docs/behavior.md, "Answer speech").
"""

from __future__ import annotations

import asyncio
import time

import pytest
from zuruf import Answer

from nao_fair.models import Replacement
from nao_fair.robot.live import LiveLink, SpeechFailed
from nao_fair.speech_text import NaoSpeechText
from session_support import FakeOpener, LiveRobot, conversation_tasks, lines, run, until

FEEDBACK = ("Das habe ich nicht verstanden.", "Verbindung verloren. Versuch es gleich noch einmal.")


class Playback:
    """One posted ``say``: a qi future that finishes after ``seconds`` or at ``stopAll``."""

    def __init__(self, text: str, seconds: float | None, error: bool = False) -> None:
        self.text = text
        self.started = time.monotonic()
        self.ends = None if seconds is None else self.started + seconds
        self.stopped_at: float | None = None
        self.error = error

    def isFinished(self) -> bool:
        if self.stopped_at is not None:
            return True
        return self.ends is not None and time.monotonic() >= self.ends

    def hasError(self) -> bool:
        return self.error

    @property
    def cut(self) -> bool:
        return self.stopped_at is not None and (self.ends is None or self.stopped_at < self.ends)


class DelayedTts:
    """ALTextToSpeech with a speaking time per sentence; records overlap and stops."""

    def __init__(self, seconds: float = 0.15) -> None:
        self.seconds = seconds
        self.durations: list[float | None] = []
        """Per post, in order; ``None`` never ends. Falls back to ``seconds``."""
        self.posted: list[Playback] = []
        self.stops = 0
        self.overlaps = 0
        self.fail_posts = 0
        self.error_posts = 0

    def sounding(self) -> list[Playback]:
        return [item for item in self.posted if not item.isFinished()]

    def _post_say(self, text: str):
        if self.fail_posts:
            self.fail_posts -= 1
            return None
        if self.sounding():
            self.overlaps += 1
        seconds = self.durations.pop(0) if self.durations else self.seconds
        error = self.error_posts > 0
        self.error_posts -= int(error)
        playback = Playback(text, seconds, error)
        self.posted.append(playback)
        return playback

    async def stop_async(self) -> None:
        self.stops += 1
        now = time.monotonic()
        for item in self.sounding():
            item.stopped_at = now

    def set_speed(self, speed) -> None:
        pass

    def set_language(self, language) -> None:
        pass

    @property
    def said(self) -> list[str]:
        return [item.text for item in self.posted]


class ScriptedBackend:
    """Zuruf's ``AnswerBackend``: answers ``text``, or raises ``fail``."""

    def __init__(self, text: str = "Okay.") -> None:
        self.text = text
        self.fail: Exception | None = None

    async def reply(self, question: str, **kwargs) -> Answer:
        if self.fail is not None:
            raise self.fail
        return Answer(text=self.text, model="scripted", language="de")


async def speaking_robot(robot: LiveRobot, tts: DelayedTts) -> LiveLink:
    await robot.connect()
    robot.nao.tts = tts
    return robot.links[-1]


def speak_tasks() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if t.get_name() == "zuruf-device-speak" and not t.done()]


SCRIPTED = ("phrase", "dialog", "announcement")
"""Sources of the robot's scripted lines, which enter the history too (#492)."""


def answers(robot: LiveRobot) -> list[dict]:
    """The session's answers: assistant messages that are no scripted line."""
    return [
        m
        for m in robot.runtime._conversation.history()
        if m["role"] == "assistant" and m.get("source") not in SCRIPTED
    ]


async def settle(seconds: float = 0.6) -> None:
    await asyncio.sleep(seconds)


THREE = "Erster Satz über NAO. Zweiter Satz – mit „Zitat“. Dritter Satz."


# --- the spoken text ------------------------------------------------------------


def test_pronunciation_applies_each_rule_once_to_whole_words_and_never_changes_the_input():
    rules = NaoSpeechText({"NAO": "Nau", "Nau": "Nauu", "TH Wildau": "Te Ha Wildau", "C++": "C plus plus"})
    text = "NAO, NAOs Nau – „TH Wildau“ und C++…"
    original = str(text)
    assert rules.apply(text) == 'Nau, NAOs Nauu - "Te Ha Wildau" und C plus plus...'
    assert text == original
    assert NaoSpeechText().apply("a—b") == "a-b"
    assert NaoSpeechText({"x": r"\1"}).apply("x") == r"\1"  # literal, no regex escapes


def test_the_link_takes_the_rules_from_the_applied_snapshot(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            link = robot.links[-1]
            applied = robot.runtime.applied.model_copy(update={"tts_replacements": [
                Replacement(source="NAO", replacement="Nau", enabled=True),
                Replacement(source="Milo", replacement="Mieloh", enabled=False),
            ]})
            await link.on_applied(applied, "llm")
            assert link.speech_text.rules == {"NAO": "Nau"}
            assert await link._normalized("NAO und Milo") == "Nau und Milo"

    run(scenario)


# --- delivery ---------------------------------------------------------------------


def test_normal_end_speaks_each_sentence_once_in_order_then_delivers(
    tmp_path, monkeypatch
):
    async def scenario():
        backend = ScriptedBackend(THREE)
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(0.2)
            link = await speaking_robot(robot, tts)
            link.use_pronunciation(robot.runtime.applied.model_copy(update={"tts_replacements": [
                Replacement(source="NAO", replacement="Nau", enabled=True)]}))
            session = robot.runtime._conversation.session
            # The applied tail delay keeps the robot's voice from opening a voice
            # turn's follow-up window (a typed turn opens none).
            assert session.project.session.follow_up_delay_seconds == 0.3
            with session.subscribe("delivery_completed") as queue:
                await robot.runtime.send_message("Hallo NAO – wer bist du?")
                await asyncio.wait_for(queue.get(), 5)
                delivered_at = time.monotonic()
            assert tts.said == ["Erster Satz über Nau.", 'Zweiter Satz - mit "Zitat".', "Dritter Satz."]
            assert tts.overlaps == 0 and tts.stops == 0
            # Delivery came only after the last sentence had finished sounding.
            assert tts.posted[-1].ends <= delivered_at
            # Normalization only changed the spoken copy.
            # The visible lines are the session history (D2, vschroeter/Zuruf#494).
            assert lines(robot) == [
                {"speaker": "visitor", "text": "Hallo NAO – wer bist du?"},
                {"speaker": "nao", "text": THREE},
            ]
            history = robot.runtime._conversation.history()
            assert history[0]["content"] == "Hallo NAO – wer bist du?"
            assert history[-1]["content"] == THREE
            assert speak_tasks() == []

    run(scenario)


def test_an_interrupt_mid_sentence_stops_the_robot_and_keeps_the_cut_sentence(tmp_path, monkeypatch):
    async def scenario():
        backend = ScriptedBackend(THREE)
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(0.2)
            tts.durations = [0.2, 3.0, 0.2]
            link = await speaking_robot(robot, tts)
            await robot.runtime.send_message("Erzähl etwas.")
            await until(lambda: len(tts.posted) == 2)
            await asyncio.sleep(0.2)  # the second sentence sounds
            robot.drain()
            await robot.runtime.stop_speech()  # the operator's (or a bound button's) stop
            assert tts.posted[1].cut and tts.stops >= 1
            await settle(3.2)  # past the cut sentence's own end: its late finish changes nothing
            assert len(tts.posted) == 2 and tts.overlaps == 0
            assert speak_tasks() == [] and link._answer_cuts == set()
            assert robot.runtime.conversation_state == "idle"
            assert not robot.runtime._conversation.session.follow_up_open
            [answer] = answers(robot)
            assert "Erster Satz" in answer["content"] and "Zweiter Satz" in answer["content"]
            assert "Dritter Satz" not in answer["content"]
            assert not any(text in FEEDBACK for text in tts.said)  # no feedback after a stop

    run(scenario)


def test_a_bound_stop_speech_button_interrupts_the_answer_through_the_session(tmp_path, monkeypatch):
    async def scenario():
        backend = ScriptedBackend(THREE)
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(2.0)
            await speaking_robot(robot, tts)
            await robot.runtime.send_message("Erzähl etwas.")
            await until(lambda: len(tts.posted) == 1)
            binding = robot.runtime.applied.triggers["middle_head"].tap.model_copy(
                update={"enabled": True, "action": "stop_speech"}
            )
            await robot.runtime._run_binding(binding)
            await settle(2.5)
            assert len(tts.posted) == 1 and tts.posted[0].cut  # the next sentence never starts
            assert robot.runtime.conversation_state == "idle"

    run(scenario)


def test_stop_speech_while_listening_keeps_the_turn(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await speaking_robot(robot, DelayedTts())
            await robot.runtime.start_conversation()
            await until(lambda: robot.runtime.conversation_state == "listening")
            await robot.runtime.stop_speech()
            await settle(0.2)
            assert robot.runtime.conversation_state == "listening"

    run(scenario)


def test_a_slow_robot_runs_into_the_delivery_timeout_silently(tmp_path, monkeypatch):
    async def scenario():
        backend = ScriptedBackend("Ein Satz, der nie endet.")
        opener = FakeOpener(backend=backend, session={"delivery_timeout_seconds": 0.5})
        async with LiveRobot(tmp_path, monkeypatch, opener) as robot:
            tts = DelayedTts()
            tts.durations = [None]  # NAOqi never reports the end
            await speaking_robot(robot, tts)
            session = robot.runtime._conversation.session
            with session.subscribe("error") as errors:
                await robot.runtime.send_message("Hallo?")
                error = await asyncio.wait_for(errors.get(), 5)
            assert error.text == "delivery_timeout"
            await settle()
            assert tts.posted[0].cut and tts.stops >= 1
            assert tts.said == ["Ein Satz, der nie endet."]  # no feedback: nobody would hear it
            assert speak_tasks() == []
            # The cut answer stays in the history with its spoken part.
            [answer] = answers(robot)
            assert "nie endet" in answer["content"]

    run(scenario)


def test_the_slow_delivery_budget_grows_with_the_answer_and_the_speech_speed(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            normal = robot.runtime.project("Milo").session
            assert normal.delivery_timeout_seconds == 30.0
            speed = robot.runtime.applied.speech_speed
            assert normal.delivery_seconds_per_character == pytest.approx(0.1 * 100 / speed)
            robot.runtime.applied = robot.runtime.applied.model_copy(update={"speech_speed": 50})
            assert robot.runtime.project("Milo").session.delivery_seconds_per_character == pytest.approx(0.2)
            await robot.connect()
            link = robot.links[-1]
            link._speech_speed = 50
            text = "x" * 120
            from naoqi_control import say_timeout_secs

            assert link.sentence_seconds(text) == pytest.approx(2 * say_timeout_secs(text))

    run(scenario)


def test_a_sentence_past_its_own_limit_fails_the_turn_without_feedback(tmp_path, monkeypatch):
    async def scenario():
        backend = ScriptedBackend(THREE)
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts()
            tts.durations = [None]
            link = await speaking_robot(robot, tts)
            link.sentence_seconds = lambda text: 0.3
            session = robot.runtime._conversation.session
            with session.subscribe("error") as errors:
                await robot.runtime.send_message("Hallo?")
                error = await asyncio.wait_for(errors.get(), 5)
            assert error.text == "device_error"
            await settle()
            assert len(tts.posted) == 1 and tts.posted[0].cut and tts.stops >= 1
            assert speak_tasks() == []

    run(scenario)


@pytest.mark.parametrize("failure", ["no_post", "error_future"])
def test_a_failed_sentence_ends_the_turn_and_speaks_no_feedback(tmp_path, monkeypatch, failure):
    async def scenario():
        backend = ScriptedBackend(THREE)
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(0.1)
            if failure == "no_post":
                tts.fail_posts = 1
            else:
                tts.error_posts = 1
            await speaking_robot(robot, tts)
            session = robot.runtime._conversation.session
            with session.subscribe("error") as errors:
                await robot.runtime.send_message("Hallo?")
                error = await asyncio.wait_for(errors.get(), 5)
            assert error.text == "device_error"
            await settle()
            assert len(tts.posted) == (0 if failure == "no_post" else 1)  # no next sentence, no feedback
            assert speak_tasks() == []

    run(scenario)


def test_a_failed_turn_speaks_the_default_feedback_once_through_native_speech(tmp_path, monkeypatch):
    async def scenario():
        backend = ScriptedBackend()
        backend.fail = RuntimeError("model broke")
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(0.2)
            await speaking_robot(robot, tts)
            await robot.runtime.send_message("Hallo?")
            await until(lambda: len(tts.posted) == 1)
            await settle(1.0)
            assert len(tts.said) == 1 and tts.said[0] in FEEDBACK
            assert not tts.posted[0].cut and tts.overlaps == 0
            assert speak_tasks() == []
            # Feedback never enters the history.
            assert all(m["content"] not in FEEDBACK for m in robot.runtime._conversation.history())

    run(scenario)


def test_a_disconnect_mid_sentence_stops_the_robot_and_leaves_no_task(tmp_path, monkeypatch):
    async def scenario():
        backend = ScriptedBackend(THREE)
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(3.0)
            link = await speaking_robot(robot, tts)
            await robot.runtime.send_message("Erzähl etwas.")
            await until(lambda: len(tts.posted) == 1)
            await robot.runtime.disconnect()
            assert tts.posted[0].cut and tts.stops >= 1
            await settle()
            assert len(tts.posted) == 1
            assert speak_tasks() == [] and conversation_tasks() == [] and link._answer_cuts == set()
            assert robot.runtime._conversation is None

    run(scenario)


def test_an_immediate_restart_never_overlaps_the_cut_answer(tmp_path, monkeypatch):
    async def scenario():
        backend = ScriptedBackend(THREE)
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(0.15)
            tts.durations = [2.0]
            await speaking_robot(robot, tts)
            await robot.runtime.send_message("Erste Frage.")
            await until(lambda: len(tts.posted) == 1)
            await robot.runtime.stop_speech()
            backend.text = "Neue Antwort."
            await robot.runtime.send_message("Zweite Frage.")
            await until(lambda: "Neue Antwort." in tts.said)
            await settle()
            assert tts.said == ["Erster Satz über NAO.", "Neue Antwort."]
            assert tts.overlaps == 0 and tts.posted[0].cut
            assert speak_tasks() == []
            assert answers(robot)[-1]["content"] == "Neue Antwort."

    run(scenario)


# --- the link alone ---------------------------------------------------------------


class SlowPostNao:
    """A NAOqi whose ``say`` post takes ``post_seconds`` on the qi worker."""

    def __init__(self, post_seconds: float) -> None:
        self.tts = DelayedTts(5.0)
        self.post_seconds = post_seconds

    async def call_qi(self, fn, *args, timeout=None, allow_when_closing=False):
        if fn == self.tts._post_say:
            await asyncio.sleep(self.post_seconds)  # the worker cannot be cancelled
        return fn(*args)


@pytest.mark.parametrize("post_seconds", [0.3, 1.4])
def test_a_cut_during_the_post_stops_the_sentence_once_it_started(post_seconds):
    async def scenario():
        nao = SlowPostNao(post_seconds)
        link = LiveLink(None, nao, "NAO")
        speaking = asyncio.create_task(link.say_answer("Hallo."))
        await asyncio.sleep(0.1)
        speaking.cancel()
        started = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await speaking
        assert time.monotonic() - started < 3.0  # inside Zuruf's bound for speak()
        await asyncio.sleep(post_seconds + 0.1)
        assert nao.tts.said == ["Hallo."] and nao.tts.posted[0].cut
        assert nao.tts.stops == 1  # stopped once, by whoever saw it start
        assert link._answer_owner is None

    run(scenario)


def test_a_late_stop_speech_fails_the_sentence_instead_of_going_on():
    async def scenario():
        nao = SlowPostNao(0.0)
        link = LiveLink(None, nao, "NAO")
        speaking = asyncio.create_task(link.say_answer("Hallo."))
        await until(lambda: nao.tts.posted)
        await link.stop_speech()
        with pytest.raises(SpeechFailed):
            await speaking

    run(scenario)
