from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient
from starlette.websockets import WebSocket

from nao_fair.app import create_app, events
from nao_fair.catalog import MOTIONS, SENSORS
from nao_fair.operator_gateway import CLOSE_SESSION_ENDED, CLOSE_SHUTDOWN, WATCH_PATH
from nao_fair.test_driver import TestDriver
from operator_support import Window, refused_status, serving
from session_support import RELAY, LiveRobot, lines, run, until


def _robot_draft(applied: dict, **changes) -> dict:
    fields = (
        "volume",
        "speech_speed",
        "tts_language",
        "posture",
        "microphone_enabled",
        "stt_enabled",
        "llm_enabled",
        "listen_seconds",
        "history_reset_seconds",
        "response_timeout_seconds",
        "follow_up_delay_seconds",
    )
    draft = {name: applied[name] for name in fields}
    draft.update(changes)
    return draft


def test_event_stream_picture_then_live_reports(tmp_path) -> None:
    driver = TestDriver(name="Milo")
    app = create_app(
        driver=driver,
        db_path=tmp_path / "fair.sqlite",
        secrets_path=tmp_path / "secrets.json",
    )
    with TestClient(app) as client:
        with client.websocket_connect("/api/events") as ws:
            picture = ws.receive_json()
            assert picture["type"] == "picture"
            assert picture["sequence"] == 1
            assert picture["connection"] == {
                "state": "disconnected",
                "address": None,
                "name": None,
                "failure": None,
            }
            # The display state and the lines come from the operator channel only (#494).
            assert "conversation_state" not in picture and "transcript" not in picture
            assert "active_setup_id" not in picture  # retired with presets and setups (#500)
            assert "battery" not in picture
            assert "battery" not in picture["connection"]
            assert picture["known_robots"] == []

            response = client.post("/api/robot/connect", json={"address": "192.0.2.10"})
            assert response.status_code == 200
            assert response.json()["state"] == "connected"
            assert response.json()["name"] == "Milo"
            assert response.json()["failure"] is None
            assert response.json()["known_robots"] == [{"address": "192.0.2.10", "name": "Milo"}]

            driver.press("front_head")

            events = [ws.receive_json() for _ in range(7)]

        types = [picture["type"], *[event["type"] for event in events]]
        assert types == [
            "picture",
            "connection.changed",
            "connection.changed",
            "known_robots.changed",
            "autostart.changed",
            "bridge.changed",
            "autostart.answering",
            "sensor.pressed",
        ]
        sequences = [picture["sequence"], *[event["sequence"] for event in events]]
        assert sequences == list(range(1, 9))
        assert events[0]["connection"]["state"] == "disconnected"
        assert events[0]["connection"]["address"] == "192.0.2.10"
        assert events[0]["connection"]["failure"] is None
        assert events[1]["connection"]["state"] == "connected"
        assert events[1]["connection"]["name"] == "Milo"
        assert events[2] == {
            "type": "known_robots.changed",
            "sequence": 4,
            "known_robots": [{"address": "192.0.2.10", "name": "Milo"}],
        }
        assert events[3] == {"type": "autostart.changed", "sequence": 5, "synced": True}
        assert events[4] == {"type": "bridge.changed", "sequence": 6, "ready": True}
        assert events[5] == {"type": "autostart.answering", "sequence": 7, "answering": None}
        assert events[6]["sensor_id"] == "front_head"
        assert "action.completed" not in types

        status = client.get("/api/robot/status").json()
        assert status["state"] == "connected"
        assert status["name"] == "Milo"
        assert status["address"] == "192.0.2.10"
        assert "conversation_state" not in status
        caps = client.get("/api/robot/capabilities").json()
        assert [(item["id"], item["subscriber"]) for item in caps["sensors"]] == [
            (sensor_id, subscriber) for sensor_id, subscriber, _label in SENSORS
        ]
        assert caps["motions"] == list(MOTIONS)
        assert caps["voices"] == []
        assert caps["battery"] is False
        assert set(caps["timing_ranges"]) == {
            "listen_seconds",
            "history_reset_seconds",
            "response_timeout_seconds",
            "follow_up_delay_seconds",
            "endpointing_seconds",
            "max_utterance_seconds",
            "holding_late_seconds",
            "feedback_cooldown_seconds",
            "answer_timeout_seconds",
            "history_turns",
        }


def test_close_during_send_ends_the_stream(tmp_path) -> None:
    app = create_app(
        driver=TestDriver(name="Milo"),
        db_path=tmp_path / "fair.sqlite",
        secrets_path=tmp_path / "secrets.json",
    )

    async def drive() -> list[str]:
        incoming: asyncio.Queue = asyncio.Queue()
        sent: list[str] = []

        async def receive():
            return await incoming.get()

        async def send(_message):
            return None

        socket = WebSocket({"type": "websocket", "app": app}, receive, send)

        async def send_json(data, mode="text"):
            sent.append(data["type"])
            if data["type"] == "picture":
                app.state.runtime.hub.emit("autostart.changed", synced=True)
                return
            await incoming.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.sleep(0)

        socket.send_json = send_json
        await incoming.put({"type": "websocket.connect"})
        await events(socket)
        return sent

    try:
        sent = asyncio.run(drive())
    finally:
        app.state.runtime.store.close()

    assert sent == ["picture", "autostart.changed"]


def test_the_hub_relays_no_conversation(tmp_path, monkeypatch) -> None:
    """A whole exchange, stop-and-clear and disconnect: Fair's channel carries no state
    and no lines (vschroeter/Zuruf#494); windows read both from the operator channel."""

    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(lines(robot)) == 2)
            await robot.runtime.stop_and_clear()
            assert lines(robot) == []
            await robot.runtime.disconnect()
            seen = _hub_types(robot)
            assert "connection.changed" in seen and "zuruf.session" in seen
            assert not set(seen) & set(RELAY)
            _queue, picture = robot.runtime.open_stream()
            assert "conversation_state" not in picture and "transcript" not in picture

    run(scenario)


# --- The operator channel: Zuruf's control/watch protocol (vschroeter/Zuruf#493) ---------
#
# Simulated: fake NAOqi, fake bridge, Zuruf's fake STT and echo answers, a real uvicorn
# socket. Fair's hub relays no conversation (#494): the windows read it here.


def _hub_types(robot) -> list[str]:
    return [event["type"] for event in robot.drain()]


def _history(window: Window) -> list[tuple[str, str]]:
    return [(item["role"], item["content"]) for item in window.ready["snapshot"]["history"]]


def test_the_picture_names_no_session_without_a_robot(tmp_path) -> None:
    app = create_app(
        driver=TestDriver(name="Milo"),
        db_path=tmp_path / "fair.sqlite",
        secrets_path=tmp_path / "secrets.json",
    )
    with TestClient(app) as client:
        with client.websocket_connect("/api/events") as ws:
            assert ws.receive_json()["zuruf_session"] is None
        # The test driver's robot runs no session: still none after connect.
        client.post("/api/robot/connect", json={"address": "192.0.2.10"})
        with client.websocket_connect("/api/events") as ws:
            assert ws.receive_json()["zuruf_session"] is None


def test_two_windows_join_and_one_action_is_one_command(tmp_path, monkeypatch) -> None:
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            await robot.connect()
            announced = [e for e in robot.drain() if e["type"] == "zuruf.session"]
            assert announced == [
                {"type": "zuruf.session", "sequence": announced[0]["sequence"],
                 "session": robot.runtime.zuruf_session}
            ]
            queue, picture = robot.runtime.open_stream()
            robot.runtime.hub.unsubscribe(queue)
            assert picture["zuruf_session"] == robot.runtime.zuruf_session

            first = await Window.join(port, "control", name="pult-1")
            second = await Window.join(port, "watch", WATCH_PATH, name="pult-2")
            assert first.ready["client"] == {"name": "pult-1", "role": "control"}
            assert {c["name"] for c in second.ready["snapshot"]["clients"]} == {"pult-1", "pult-2"}
            assert second.ready["snapshot"]["device"] is None  # the Nao is no protocol device

            # One operator action through Fair's HTTP route: one session command.
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(lines(robot)) == 2)
            await until(lambda: robot.runtime.conversation_state in ("idle", "listening"))
            for window in (first, second):
                await window.drain()
                accepted = [e for e in window.events() if e["kind"] == "transcript" and e["text"] == "Hallo"]
                assert len(accepted) == 1
                assert len({e["turn_id"] for e in window.events() if e["turn_id"]}) == 1
            assert robot.nao.said == ["Du hast gesagt: Hallo"]  # echo answer, spoken once
            # Fair's own channel relays none of it (#494).
            assert not set(_hub_types(robot)) & set(RELAY)
            # A third window that joins now gets the same, retained conversation.
            third = await Window.join(port, "watch")
            assert _history(third) == [("user", "Hallo"), ("assistant", "Du hast gesagt: Hallo")]
            for window in (first, second, third):
                await window.close()

    run(scenario)


def test_join_before_attachment_waits_for_the_session(tmp_path, monkeypatch) -> None:
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            # No robot, no session: refused before the upgrade, zuruf-client retries.
            assert await refused_status(port) == 503
            assert await refused_status(port, WATCH_PATH) == 503
            await robot.connect()
            window = await Window.join(port, "control")
            assert window.ready["snapshot"]["history"] == []
            assert window.ready["snapshot"]["audio_source_available"] is True
            await window.close()

    run(scenario)


def test_session_replacement_closes_old_windows_and_drops_stale_events(tmp_path, monkeypatch) -> None:
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            await robot.connect()
            old_id = robot.runtime.zuruf_session["id"]
            window = await Window.join(port, "control")
            await robot.runtime.send_message("Vorher")
            await until(lambda: len(lines(robot)) == 2)
            await window.drain()
            robot.drain()

            await robot.runtime.disconnect()
            assert await window.closed_with() == CLOSE_SESSION_ENDED
            assert robot.runtime.zuruf_session is None
            assert [e["session"] for e in robot.drain() if e["type"] == "zuruf.session"] == [None]
            assert await refused_status(port) == 503

            await robot.connect()
            new_id = robot.runtime.zuruf_session["id"]
            assert new_id != old_id
            rejoined = await Window.join(port, "control")
            assert rejoined.ready["snapshot"]["history"] == []
            await robot.runtime.send_message("Nachher")
            await until(lambda: len(lines(robot)) == 2)
            await rejoined.drain()
            texts = {e["text"] for e in rejoined.events("transcript")}
            assert "Nachher" in texts and "Vorher" not in texts
            # The old window saw nothing of the new session.
            assert not any(e.get("text") == "Nachher" for e in window.messages)
            await rejoined.close()

    run(scenario)


def test_a_language_apply_keeps_the_windows_joined_and_clears_their_history(tmp_path, monkeypatch) -> None:
    from test_apply_stop_modes import llm_draft

    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            await robot.connect()
            session_id = robot.runtime.zuruf_session
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(lines(robot)) == 2)
            window = await Window.join(port, "watch")
            assert len(window.ready["snapshot"]["history"]) == 2
            await robot.runtime.apply("llm", llm_draft(robot.runtime), robot.runtime.applied.revision)
            await window.read_until(lambda m: m["type"] == "event" and m["kind"] == "history_cleared")
            assert robot.runtime.zuruf_session == session_id  # the same session runs on
            rejoined = await Window.join(port, "watch")
            assert rejoined.ready["snapshot"]["history"] == []
            for each in (window, rejoined):
                await each.close()

    run(scenario)


def test_disconnecting_an_operator_leaves_the_robot_alive(tmp_path, monkeypatch) -> None:
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            await robot.connect()
            conversation = robot.runtime._conversation
            await robot.runtime.send_message("Bleib da")
            await until(lambda: len(lines(robot)) == 2)
            window = await Window.join(port, "control")
            await window.close()
            # Longer than Zuruf's 5 s grace for a session's last participant.
            await asyncio.sleep(5.5)
            assert robot.runtime.connection.state == "connected"
            assert robot.runtime._conversation is conversation and not conversation.closed
            assert len(lines(robot)) == 2
            await robot.runtime.send_message("Noch da?")
            await until(lambda: len(lines(robot)) == 4)

    run(scenario)


def test_shutdown_closes_the_operator_windows(tmp_path, monkeypatch) -> None:
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            await robot.connect()
            conversation = robot.runtime._conversation
            window = await Window.join(port, "watch")
            # The app's lifespan order: the operator channel first, then the runtime.
            await robot.app.state.operator.shutdown()
            assert await window.closed_with() == CLOSE_SHUTDOWN
            assert await refused_status(port) == 503
            await robot.runtime.shutdown()
            assert conversation.closed

    run(scenario)
