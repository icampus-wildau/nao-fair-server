"""The Nao device bound to the session: eyes, buttons and stop (vschroeter/Zuruf#489, C2).

Simulated only: fake NAOqi (eyes, buttons), fake bridge, Zuruf's fake STT and echo
answers. Hardware timing belongs to final acceptance.
"""

from __future__ import annotations

import asyncio

import pytest

from nao_fair.catalog import SENSOR_IDS
from nao_fair.models import TriggerBinding, empty_gesture
from nao_fair.robot.device import LOST_COLOR, PAUSED_COLOR, Nao
from session_support import FakeOpener, HeldBackend, LiveRobot, run, until

BUTTON_ATTR = {
    "front_head": "front_head",
    "middle_head": "middle_head",
    "rear_head": "back_head",
    "left_hand": "left_hand",
    "right_hand": "right_hand",
    "left_bumper": "left_bumper",
    "right_bumper": "right_bumper",
}


def bind(robot: LiveRobot, sensor: str, gesture: str, action: str, *, enabled: bool = True) -> None:
    """Map ``action`` to one gesture of one sensor; the others stay as they are."""
    with robot.runtime.lock:
        triggers = dict(robot.runtime.applied.triggers)
        data = triggers[sensor].model_dump(mode="json")
        data[gesture] = {**empty_gesture(enabled), "action": action}
        triggers[sensor] = TriggerBinding.model_validate(data)
        robot.runtime.applied = robot.runtime.applied.model_copy(update={"triggers": triggers})


def button(robot: LiveRobot, sensor: str):
    return getattr(robot.nao.buttons, BUTTON_ATTR[sensor])


def eyes(robot: LiveRobot) -> list[str]:
    """The eye effects painted so far, with a fade named by its color."""
    return [name if color is None else f"{name}:{color:#x}" for name, color in robot.nao.eyes.painted]


def device(robot: LiveRobot) -> Nao:
    return robot.runtime._conversation.device


async def tap(robot: LiveRobot, sensor: str) -> None:
    await button(robot, sensor).tap()
    await asyncio.sleep(0.55)  # the double-tap window, then the tap runs


def subsequence(wanted: list[str], seen: list[str]) -> bool:
    remaining = iter(seen)
    return all(item in remaining for item in wanted)


# --- eyes ----------------------------------------------------------------------


def test_eyes_follow_idle_listening_thinking_speaking_and_the_follow_up(tmp_path, monkeypatch):
    async def scenario():
        backend = HeldBackend()
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            await robot.connect()
            await until(lambda: "idle" in eyes(robot))
            backend.hold = asyncio.Event()
            await robot.runtime.send_message("Hallo")
            await until(lambda: "thinking" in eyes(robot))
            backend.hold.set()
            await until(lambda: subsequence(["thinking", "speaking", "idle"], eyes(robot)))
            # A typed turn opens no window; an open follow-up window counts as listening.
            assert robot.runtime._conversation.session.open_follow_up(5.0)
            await until(lambda: eyes(robot)[-1] == "listening")
            await robot.runtime.stop_conversation()  # closes the window
            await until(lambda: eyes(robot)[-1] == "idle")

    run(scenario)


def test_a_started_turn_is_listening_and_a_finished_one_leaves_it(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await robot.runtime.start_conversation()
            await until(lambda: eyes(robot)[-1] == "listening")
            await robot.runtime.stop_conversation()
            await until(lambda: eyes(robot)[-1] == "idle")

    run(scenario)


def test_user_speaking_shows_cyan_only_while_listening(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            nao = device(robot)
            await robot.runtime.start_conversation()
            await until(lambda: eyes(robot)[-1] == "listening")
            from zuruf import ConversationPhase

            await nao.show(ConversationPhase.CAPTURING)
            assert eyes(robot)[-1] == "listening_to_user_speaking"
            await nao.show(ConversationPhase.LISTENING)  # no speech after all
            assert eyes(robot)[-1] == "listening"

    run(scenario)


def test_a_paused_input_is_grey_a_lost_one_red_and_unavailable_is_off(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            nao = device(robot)
            await until(lambda: eyes(robot)[-1:] == ["idle"])
            await nao.pause_input("Mikrofon aus")
            assert eyes(robot)[-1] == f"fade:{PAUSED_COLOR:#x}"
            await nao.resume_input()
            assert eyes(robot)[-1] == "idle"
            with monkeypatch.context() as patch:
                patch.setattr(Nao, "input_state", property(lambda self: "lost"))
                await nao.paint_eyes()
                assert eyes(robot)[-1] == f"fade:{LOST_COLOR:#x}"
            await nao.paint_eyes()
            assert eyes(robot)[-1] == "idle"
            await nao.set_available(False, "Der Roboter wurde getrennt.")
            assert eyes(robot)[-1] == "off"
            await nao.set_available(True)
            assert eyes(robot)[-1] == "idle"

    run(scenario)


# --- subscriptions ---------------------------------------------------------------


def subscriptions(robot: LiveRobot) -> dict[str, int]:
    return {sensor: button(robot, sensor).subscriptions for sensor in SENSOR_IDS}


def test_buttons_have_one_subscription_each_through_reattach_and_a_reopened_session(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            link = robot.links[-1]
            assert subscriptions(robot) == {sensor: 2 for sensor in SENSOR_IDS}  # one down, one up
            nao = device(robot)
            link.detach_device(nao)
            await link.attach_device(nao)
            assert subscriptions(robot) == {sensor: 2 for sensor in SENSOR_IDS}
            # The session closes and opens again (apply without a session): no second callback.
            await robot.runtime._restart_conversation()
            await until(lambda: robot.runtime._conversation is not None)
            assert subscriptions(robot) == {sensor: 2 for sensor in SENSOR_IDS}
            bind(robot, "front_head", "tap", "toggle_conversation")
            await tap(robot, "front_head")
            assert robot.runtime.conversation_state == "listening"
            await robot.runtime.shutdown()
            assert subscriptions(robot) == {sensor: 0 for sensor in SENSOR_IDS}

    run(scenario)


def test_a_press_scheduled_before_the_attachment_changed_is_dropped(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            link = robot.links[-1]
            bind(robot, "front_head", "tap", "start_conversation")
            stale = list(button(robot, "front_head")._on_pressed_callbacks)
            link.detach_device(device(robot))  # rebinds
            for callback in stale:
                await callback()
            await asyncio.sleep(0.2)
            assert robot.runtime.conversation_state == "idle"

    run(scenario)


# --- actions after classification ----------------------------------------------------


def test_each_binding_maps_its_own_action_and_start_opens_one_turn(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            bind(robot, "front_head", "tap", "start_conversation")
            bind(robot, "middle_head", "tap", "stop_conversation")
            bind(robot, "rear_head", "tap", "stop_and_clear")
            bind(robot, "left_hand", "tap", "toggle_conversation")
            await tap(robot, "front_head")
            assert robot.runtime.conversation_state == "listening"
            await tap(robot, "front_head")  # a second start never opens a second turn
            assert robot.runtime.conversation_state == "listening"
            assert eyes(robot).count("listening") == 1
            await tap(robot, "middle_head")
            assert robot.runtime.conversation_state == "idle"
            await tap(robot, "left_hand")  # toggle: idle -> listening
            assert robot.runtime.conversation_state == "listening"
            await tap(robot, "left_hand")  # toggle: listening -> idle
            assert robot.runtime.conversation_state == "idle"

    run(scenario)


def test_no_head_button_has_a_fixed_meaning(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            for sensor in ("front_head", "middle_head", "rear_head"):  # unbound: nothing happens
                await tap(robot, sensor)
            assert robot.runtime.conversation_state == "idle"
            bind(robot, "rear_head", "tap", "start_conversation")  # any head button can start
            await tap(robot, "front_head")
            assert robot.runtime.conversation_state == "idle"
            await tap(robot, "rear_head")
            assert robot.runtime.conversation_state == "listening"

    run(scenario)


def test_a_disabled_binding_does_nothing_and_an_enabled_one_beside_it_does(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            bind(robot, "right_hand", "tap", "start_conversation", enabled=False)
            bind(robot, "right_hand", "long_press", "start_conversation", enabled=True)
            await tap(robot, "right_hand")
            assert robot.runtime.conversation_state == "idle"
            await button(robot, "right_hand").press()
            await asyncio.sleep(0.8)  # held past the long press
            await button(robot, "right_hand").release()
            await until(lambda: robot.runtime.conversation_state == "listening")

    run(scenario)


def test_a_double_tap_runs_its_own_action_not_the_tap(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            bind(robot, "left_hand", "tap", "start_conversation")
            bind(robot, "left_hand", "double_tap", "stop_and_clear")
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(robot.runtime.transcript) == 2)
            await button(robot, "left_hand").tap()
            await asyncio.sleep(0.1)
            await button(robot, "left_hand").tap()
            await until(lambda: robot.runtime.transcript == [])
            await asyncio.sleep(0.6)
            assert robot.runtime.conversation_state == "idle"  # the tap's start never ran

    run(scenario)


def test_the_bumper_chord_cancels_the_single_bumper_actions(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            bind(robot, "left_bumper", "tap", "start_conversation")
            bind(robot, "right_bumper", "tap", "start_conversation")
            await button(robot, "left_bumper").press()
            await button(robot, "right_bumper").press()
            await button(robot, "left_bumper").release()
            await button(robot, "right_bumper").release()
            await asyncio.sleep(0.7)
            assert robot.runtime.conversation_state == "idle"
            await tap(robot, "left_bumper")  # alone again it works
            assert robot.runtime.conversation_state == "listening"

    run(scenario)


# --- stop, clear and a button during thinking -------------------------------------------


def test_stop_keeps_the_lines_and_stop_and_clear_forgets(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            bind(robot, "middle_head", "tap", "stop_conversation")
            bind(robot, "rear_head", "tap", "stop_and_clear")
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(robot.runtime.transcript) == 2)
            await tap(robot, "middle_head")
            assert robot.runtime.conversation_state == "idle"
            assert len(robot.runtime.transcript) == 2
            await tap(robot, "rear_head")
            assert robot.runtime.transcript == []
            assert robot.runtime._conversation.history() == []

    run(scenario)


def test_a_stop_during_thinking_leaves_no_answer_and_no_follow_up_behind(tmp_path, monkeypatch):
    async def scenario():
        backend = HeldBackend()
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            await robot.connect()
            bind(robot, "front_head", "tap", "start_conversation")
            bind(robot, "middle_head", "tap", "stop_conversation")
            backend.hold = asyncio.Event()
            await robot.runtime.send_message("Bist du da?")
            await until(lambda: robot.runtime.conversation_state == "thinking")
            await tap(robot, "front_head")  # start is refused while the answer is pending
            assert robot.runtime.conversation_state == "thinking"
            await tap(robot, "middle_head")
            await until(lambda: robot.runtime.conversation_state == "idle")
            backend.hold.set()  # the late answer
            await asyncio.sleep(0.8)
            assert robot.runtime.conversation_state == "idle"
            assert robot.nao.said == []  # nothing was spoken
            assert eyes(robot)[-1] == "idle"
            assert "speaking" not in eyes(robot)
            assert "listening" not in eyes(robot)  # no follow-up window opened

    run(scenario)


# --- stop by voice while listening ---------------------------------------------------------


@pytest.mark.parametrize("name", ["NAO", "Nau", "Now", "Milo"])
def test_the_stop_phrase_with_each_name_ends_a_listening_turn(tmp_path, monkeypatch, name):
    async def scenario():
        backend = HeldBackend()
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            await robot.connect()
            project = robot.opener.projects[-1]
            assert project.session.activation == "manual"
            assert project.session.barge_in is False  # voice never interrupts an answer
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(robot.runtime.transcript) == 2)
            await robot.runtime.start_conversation()
            await until(lambda: robot.runtime.conversation_state == "listening")
            asked = len(backend.asked)
            await robot.runtime.send_message(f"{name} stopp")  # the same command matcher as speech
            await until(lambda: robot.runtime.conversation_state == "idle")
            await until(lambda: robot.runtime.transcript == [])  # the spoken stop clears (#479)
            assert len(backend.asked) == asked

    run(scenario)
