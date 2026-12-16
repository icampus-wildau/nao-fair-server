"""Apply, stop, clear, typed turns and service modes on the public session API.

vschroeter/Zuruf#487 (B3). Table-driven over the robot's four conversation states and
the operations that keep or forget the conversation; docs/behavior.md has the same
table for frontend implementers. Everything is simulated: fake NAOqi, fake bridge,
Zuruf's fake STT and echo answers (or a held answer backend for "thinking").
"""

from __future__ import annotations

import asyncio

import pytest
from zuruf import SessionEvent, State

from nao_fair.models import InteractionsDraft, RobotDraft
from nao_fair.runtime import ApiError
from session_support import RELAY, FakeOpener, HeldBackend, LiveRobot, lines, run, until


def robot_draft(runtime, **changes) -> dict:
    draft = {key: getattr(runtime.applied, key) for key in RobotDraft.model_fields}
    draft.update(changes)
    return draft


def llm_draft(runtime, **changes) -> dict:
    from nao_fair.models import LlmDraft

    draft = runtime.applied.model_dump(mode="json")
    draft = {key: draft[key] for key in LlmDraft.model_fields}
    draft.update(changes)
    return draft


def interactions_draft(runtime) -> dict:
    applied = runtime.applied.model_dump(mode="json")
    return {key: applied[key] for key in InteractionsDraft.model_fields}


def types(events: list[dict]) -> list[str]:
    return [event["type"] for event in events]


async def converse(robot: LiveRobot, text: str = "Hallo") -> None:
    """One finished typed exchange: two lines, two history messages."""
    before = len(lines(robot))
    await robot.runtime.send_message(text)
    await until(lambda: len(lines(robot)) == before + 2)
    await until(lambda: robot.runtime.conversation_state in ("idle", "listening"))


async def enter(robot: LiveRobot, state: str, backend: HeldBackend, link_speech: dict) -> None:
    """Bring the robot from a finished exchange into ``state``."""
    if state == "idle":
        if robot.runtime.conversation_state != "idle":
            await robot.runtime.stop_conversation()
        await until(lambda: robot.runtime.conversation_state == "idle")
    elif state == "listening":
        await robot.runtime.stop_conversation()
        await robot.runtime.start_conversation()
        await until(lambda: robot.runtime.conversation_state == "listening")
    elif state == "thinking":
        backend.hold = asyncio.Event()
        await robot.runtime.stop_conversation()
        await robot.runtime.send_message("Bist du da?")
        await until(lambda: robot.runtime.conversation_state == "thinking")
    elif state == "speaking":
        await robot.runtime.stop_conversation()
        link_speech["hold"] = asyncio.Event()
        await robot.runtime.send_message("Erzähl etwas.")
        await until(lambda: robot.runtime.conversation_state == "speaking")
    assert robot.runtime.conversation_state == state


def held_speech(robot: LiveRobot) -> dict:
    """``say_answer`` that blocks while ``hold`` is set; records cancellations."""
    link = robot.links[-1]
    original = link.say_answer
    control: dict = {"hold": None, "cancelled": 0}

    async def say(text: str) -> None:
        hold = control["hold"]
        if hold is None:
            await original(text)
            return
        try:
            await hold.wait()
        except asyncio.CancelledError:
            control["cancelled"] += 1
            raise

    link.say_answer = say
    return control


# --- Apply over the four conversation states ---------------------------------


@pytest.mark.parametrize("screen", ["robot", "llm"])
@pytest.mark.parametrize("state", ["idle", "listening", "thinking", "speaking"])
def test_robot_or_language_apply_switches_the_open_session_and_forgets(tmp_path, monkeypatch, state, screen):
    async def scenario():
        backend = HeldBackend()
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            await robot.connect()
            speech = held_speech(robot)
            await converse(robot)
            conversation = robot.runtime._conversation
            await enter(robot, state, backend, speech)
            revision = robot.runtime.applied.revision
            robot.drain()

            if screen == "robot":
                draft = robot_draft(robot.runtime, listen_seconds=robot.runtime.applied.listen_seconds)
            else:
                draft = llm_draft(robot.runtime)  # equal settings still forget
            await robot.runtime.apply(screen, draft, revision)

            # The same session runs on; nothing is reopened.
            assert robot.runtime._conversation is conversation and not conversation.closed
            assert len(robot.opener.sessions) == 1
            assert conversation.history() == []
            assert lines(robot) == []
            assert robot.runtime.applied.revision == revision + 1
            await until(lambda: robot.runtime.conversation_state == "idle")
            events = robot.drain()
            assert "config.applied" in types(events)
            # Windows learn of the forgotten lines from Zuruf (`history_cleared`), not Fair.
            assert not set(types(events)) & set(RELAY)
            if state == "speaking":
                assert speech["cancelled"] == 1  # the robot stopped talking
            if backend.hold is not None:
                backend.hold.set()
            speech["hold"] = None
            # No follow-up window and no late line revives the old conversation.
            await asyncio.sleep(0.5)
            assert conversation.history() == []
            assert robot.runtime.conversation_state == "idle"
            # The next turn runs with the new configuration.
            await converse(robot, "Neu")
            assert [line["text"] for line in lines(robot)][0] == "Neu"

    run(scenario)


def test_a_failed_apply_changes_nothing_and_says_so(tmp_path, monkeypatch):
    async def scenario():
        opener = FakeOpener()
        async with LiveRobot(tmp_path, monkeypatch, opener) as robot:
            await robot.connect()
            await converse(robot)
            before = robot.runtime.applied
            stored = robot.runtime.store.load_runtime()[0]
            robot.drain()
            opener.break_services = True  # the new project needs a Gladia key
            with pytest.raises(ApiError) as failed:
                await robot.runtime.apply("llm", llm_draft(robot.runtime, language="en"), before.revision)
            assert failed.value.status == 502
            assert "nicht übernommen" in failed.value.message
            assert robot.runtime.applied == before
            assert robot.runtime.store.load_runtime()[0] == stored
            assert len(lines(robot)) == 2
            events = robot.drain()
            assert "config.applied" not in types(events)
            assert [(item["action"]) for item in events if item["type"] == "action.failed"] == ["apply"]
            # The old configuration keeps answering.
            opener.break_services = False
            await converse(robot, "Noch da?")
            assert len(lines(robot)) == 4

    run(scenario)


def test_a_stale_revision_is_refused_before_any_side_effect(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await converse(robot)
            await robot.runtime.start_conversation()
            await until(lambda: robot.runtime.conversation_state == "listening")
            before = robot.runtime.applied
            session_revision = robot.runtime._conversation.session.revision
            robot.drain()
            for screen, draft in (
                ("robot", robot_draft(robot.runtime, volume=10)),
                ("llm", llm_draft(robot.runtime)),
                ("interactions", interactions_draft(robot.runtime)),
            ):
                with pytest.raises(ApiError) as stale:
                    await robot.runtime.apply(screen, draft, before.revision - 1)
                assert stale.value.status == 409
            assert robot.runtime.applied == before
            assert robot.runtime._conversation.session.revision == session_revision
            assert robot.runtime.conversation_state == "listening"
            assert len(lines(robot)) == 2
            assert robot.drain() == []

    run(scenario)


# --- What keeps the conversation and what forgets it -------------------------


async def _interactions(robot):
    await robot.runtime.apply("interactions", interactions_draft(robot.runtime), robot.runtime.applied.revision)


async def _slider(robot):
    await robot.runtime.update_audio({"volume": 33, "speech_speed": 120})


async def _stop(robot):
    await robot.runtime.stop_conversation()


async def _dialog_reset(robot):
    await robot.runtime.test_dialog("dialog_reset")


async def _stop_and_clear(robot):
    await robot.runtime.stop_and_clear()


async def _robot_apply(robot):
    await robot.runtime.apply("robot", robot_draft(robot.runtime), robot.runtime.applied.revision)


async def _language_apply(robot):
    await robot.runtime.apply("llm", llm_draft(robot.runtime, language="en"), robot.runtime.applied.revision)


async def _idle_reset(robot):
    # Zuruf's own timer (`[session] history_reset_seconds`), here as its event.
    robot.runtime._conversation.session.clear_history()


@pytest.mark.parametrize(
    ("operation", "forgets"),
    [
        (_interactions, False),
        (_slider, False),
        (_stop, False),
        (_dialog_reset, False),
        (_stop_and_clear, True),
        (_robot_apply, True),
        (_language_apply, True),
        (_idle_reset, True),
    ],
    ids=["interactions", "slider", "stop", "dialog-reset", "stop-and-clear", "robot-apply", "language-apply", "idle-reset"],
)
def test_history_is_kept_or_forgotten_together_with_the_lines(tmp_path, monkeypatch, operation, forgets):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            conversation = robot.runtime._conversation
            await converse(robot)
            await operation(robot)
            await asyncio.sleep(0.2)
            assert robot.runtime._conversation is conversation
            if forgets:
                assert lines(robot) == []
            else:
                assert len(lines(robot)) == 2

    run(scenario)


def test_the_audio_slider_retunes_hardware_and_persists_without_a_reset(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            volumes, speeds = [], []
            robot.nao.audio.service.setOutputVolume = volumes.append
            robot.nao.tts.set_speed = speeds.append
            await converse(robot)
            session_revision = robot.runtime._conversation.session.revision
            await robot.runtime.update_audio({"volume": 33, "speech_speed": 120})
            assert (volumes, speeds) == ([33], [120])
            assert robot.runtime.store.load_runtime()[0].volume == 33
            assert robot.runtime._conversation.session.revision == session_revision

    run(scenario)


def test_library_edits_and_scenarios_leave_the_running_conversation_alone(tmp_path, monkeypatch):
    """D3 (vschroeter/Zuruf#495, decision #477): saving content or a scenario changes the library,
    not the running conversation, the applied snapshot or the project the session runs."""

    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await converse(robot)
            runtime = robot.runtime
            session = runtime._conversation.session
            before = (runtime.applied, dict(runtime.applied_content), runtime.prompt_snapshot, session.revision, lines(robot))
            robot.drain()
            prompt = runtime.store.get_content(runtime.applied.system_prompt_id)
            runtime.store.update_content(prompt["id"], prompt["name"], "# Ganz anders")
            created = runtime.store.create_content("local_context", "Neu", "Text")
            runtime.store.delete_content(created["id"])
            assert runtime.store.get_content(prompt["id"])["markdown"] == "# Ganz anders"
            after = (runtime.applied, dict(runtime.applied_content), runtime.prompt_snapshot, session.revision, lines(robot))
            assert after == before
            assert runtime._conversation.session is session
            assert robot.drain() == []

    run(scenario)


def test_an_invalid_apply_with_a_running_conversation_changes_nothing(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await converse(robot)
            runtime = robot.runtime
            session = runtime._conversation.session
            before = (runtime.applied, session.revision, lines(robot), runtime.store.load_runtime()[0])
            robot.drain()
            for screen, draft in (
                ("robot", robot_draft(runtime, listen_seconds=0)),
                ("llm", llm_draft(runtime, region="eu")),
                ("llm", llm_draft(runtime, max_utterance_seconds=12.5)),
            ):
                with pytest.raises(ApiError) as invalid:
                    await runtime.apply(screen, draft, runtime.applied.revision)
                assert invalid.value.status == 422
            assert (runtime.applied, session.revision, lines(robot), runtime.store.load_runtime()[0]) == before
            assert robot.drain() == []

    run(scenario)


# --- Stop and the follow-up window -------------------------------------------


@pytest.mark.parametrize("clear", [False, True], ids=["stop", "stop-and-clear"])
def test_stop_during_the_answer_interrupts_and_no_follow_up_opens(tmp_path, monkeypatch, clear):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            speech = held_speech(robot)
            await converse(robot)
            await robot.runtime.stop_conversation()
            session = robot.runtime._conversation.session
            with session.subscribe("follow_up_opened", "interrupted") as events:
                speech["hold"] = asyncio.Event()
                await robot.runtime.send_message("Erzähl etwas.")
                await until(lambda: robot.runtime.conversation_state == "speaking")
                if clear:
                    await robot.runtime.stop_and_clear()
                else:
                    await robot.runtime.stop_conversation()
                await asyncio.sleep(0.8)
                seen = _drain(events)
            assert ("interrupted", "manual") in seen
            assert not [kind for kind, _ in seen if kind == "follow_up_opened"]
            assert speech["cancelled"] == 1
            assert robot.runtime.conversation_state == "idle"
            assert (lines(robot) == []) is clear

    run(scenario)


def test_stop_closes_an_open_follow_up_window(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            session = robot.runtime._conversation.session
            with session.subscribe("follow_up_opened", "follow_up_closed") as events:
                await converse(robot)
                assert session.open_follow_up(5.0)
                await until(lambda: robot.runtime.conversation_state == "listening")
                await robot.runtime.stop_conversation()
                await until(lambda: robot.runtime.conversation_state == "idle")
                seen = _drain(events)
            assert ("follow_up_closed", "cancelled") in seen
            assert len(lines(robot)) == 2  # a normal stop keeps the lines

    run(scenario)


def _drain(queue: asyncio.Queue) -> list[tuple[str, str]]:
    seen = []
    while not queue.empty():
        event = queue.get_nowait()
        seen.append((event.kind, event.text))
    return seen


def test_start_while_listening_is_refused(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await robot.runtime.start_conversation()
            await until(lambda: robot.runtime.conversation_state == "listening")
            # A turn may listen before the first bridge dial is up; this case is about a running turn.
            await until(lambda: robot.links[-1].bridge_socket_open())
            with pytest.raises(ApiError) as refused:
                await robot.runtime.start_conversation()
            assert (refused.value.status, refused.value.message) == (409, "Das Gespräch läuft bereits.")

    run(scenario)


# --- Typed turns --------------------------------------------------------------


def test_a_typed_message_is_a_text_turn_the_robot_answers_aloud(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await robot.runtime.send_message("  Wo ist die Mensa?  ")
            await until(lambda: len(lines(robot)) == 2)
            assert lines(robot)[0]["text"] == "Wo ist die Mensa?"
            assert robot.nao.said
            with pytest.raises(ApiError) as empty:
                await robot.runtime.send_message("   ")
            assert empty.value.status == 400

    run(scenario)


# --- Disabled services --------------------------------------------------------


@pytest.mark.parametrize(
    ("switch", "message"),
    [("microphone_enabled", "Das Mikrofon ist ausgeschaltet."), ("stt_enabled", "Die Spracherkennung ist ausgeschaltet.")],
)
def test_microphone_or_speech_recognition_off_pauses_the_input_only(tmp_path, monkeypatch, switch, message):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await until(lambda: robot.runtime._bridge_ready is True)
            await robot.runtime.apply("robot", robot_draft(robot.runtime, **{switch: False}), robot.runtime.applied.revision)
            conversation = robot.runtime._conversation
            assert conversation.device.input_state == "paused"
            await asyncio.wait_for(robot.bridge.laptop_closed.wait(), 2)
            await until(lambda: robot.runtime._bridge_ready is None)
            robot.drain()
            with pytest.raises(ApiError) as refused:
                await robot.runtime.start_conversation()
            assert (refused.value.status, refused.value.message) == (409, message)
            # Typed turns and the robot's own speech keep working.
            await converse(robot)
            await robot.runtime.speak("Hallo!")
            assert "Hallo!" in robot.nao.said
            accepted = robot.bridge.accepted
            await robot.runtime.apply("robot", robot_draft(robot.runtime, **{switch: True}), robot.runtime.applied.revision)
            await until(lambda: robot.runtime._bridge_ready is True)
            assert robot.bridge.accepted == accepted + 1
            await robot.runtime.start_conversation()
            await until(lambda: robot.runtime.conversation_state == "listening")

    run(scenario)


def test_a_session_opened_with_the_microphone_off_never_dials_the_bridge(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            robot.runtime.applied = robot.runtime.applied.model_copy(update={"microphone_enabled": False})
            await robot.connect()
            await asyncio.sleep(0.5)
            assert robot.bridge.accepted == 0
            assert robot.runtime._conversation.device.input_state == "paused"
            assert robot.runtime._bridge_ready is None

    run(scenario)


def test_model_off_is_transcription_only_and_keeps_the_microphone(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await robot.runtime.apply("robot", robot_draft(robot.runtime, llm_enabled=False), robot.runtime.applied.revision)
            conversation = robot.runtime._conversation
            assert conversation.device.input_state == "available"
            said = list(robot.nao.said)
            with conversation.session.subscribe("transcribed") as transcribed:
                await robot.runtime.send_message("Nur aufschreiben")
                event = await asyncio.wait_for(transcribed.get(), 5)
            await asyncio.sleep(0.3)
            # Windows show it from the `transcribed` event; it never enters the history.
            assert event.text.strip() == "Nur aufschreiben"
            assert lines(robot) == []
            assert robot.nao.said == said  # no answer spoken
            await robot.runtime.start_conversation()  # voice turns still listen
            await until(lambda: robot.runtime.conversation_state == "listening")

    run(scenario)


def test_a_failed_turn_speaks_the_default_failure_phrase_once(tmp_path, monkeypatch):
    async def scenario():
        opener = FakeOpener(session={"listen_seconds": 0.3})
        async with LiveRobot(tmp_path, monkeypatch, opener) as robot:
            await robot.connect()
            await until(lambda: robot.runtime._bridge_ready is True)
            for _ in range(2):  # the bridge sends silence: no speech within listen_seconds
                await robot.runtime.start_conversation()
                await until(lambda: robot.runtime.conversation_state == "listening")
                await until(lambda: robot.runtime.conversation_state == "idle", timeout=5)
            await asyncio.sleep(0.3)
            assert robot.nao.said == ["Das hat leider zu lange gedauert."]  # cooldown: once

    run(scenario)


def test_a_lost_stt_connection_never_becomes_a_line_or_a_turn(tmp_path, monkeypatch):
    """Zuruf ends the turn as ``stt_connection`` and never asks the model (its own tests
    cover that, tests/engine/test_pipecat_stt.py); Fair never turns the heard fragment
    into a line, a typed turn or a second failure phrase."""

    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            conversation = robot.runtime._conversation
            submitted = []
            original = conversation.submit_text

            async def record(text):
                submitted.append(text)
                return await original(text)

            conversation.submit_text = record
            robot.drain()
            for kind, text, details in (
                ("transcript", "Wie komme ich zur", {"revision": 0, "final": False}),
                ("error", "stt_connection", {}),
            ):
                event = SessionEvent(kind=kind, state=State.READY, turn_id="t1", text=text, details=details)
                robot.runtime._on_session_event(conversation, event)
            await asyncio.sleep(0.2)
            assert lines(robot) == [] and submitted == []
            failures = [item for item in robot.drain() if item["type"] == "action.failed"]
            assert len(failures) == 1 and failures[0]["action"] == "conversation"
            assert robot.nao.said == []

    run(scenario)
