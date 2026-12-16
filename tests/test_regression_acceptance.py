"""Cross-repository acceptance gap found in F3 (vschroeter/Zuruf#502).

Simulated, credential-free, no fixed sleeps: every wait is on an event or a condition.
The other items of the F3 list are covered where they belong (docs/acceptance.md).
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from nao_fair.app import create_app
from nao_fair.browser_test import CALLS_PATH, BrowserTest
from nao_fair.conversation import open_zuruf_session
from test_browser_test import BASE, OFFER, closed, make_app
from test_native_speech import DelayedTts, ScriptedBackend, answers, speak_tasks, speaking_robot
from session_support import FakeOpener, LiveRobot, lines, run, until

TWO = "Erster Satz. Zweiter Satz."
ROUNDS = 4


def test_rapid_cancel_and_restart_ends_each_turn_once_and_keeps_one_line_each(tmp_path, monkeypatch):
    """The timing of #471 on the robot's path: a cancel is followed by a press at once.

    Every cut turn ends once and as interrupted, never also as delivered; the cut answer
    never sounds beside the next one; no visitor line or answer repeats.
    """

    async def scenario():
        backend = ScriptedBackend(TWO)
        async with LiveRobot(tmp_path, monkeypatch, FakeOpener(backend=backend)) as robot:
            tts = DelayedTts(0.05)
            tts.durations = [30.0] * ROUNDS  # the cut answers would sound for ever
            await speaking_robot(robot, tts)
            session = robot.runtime._conversation.session
            with session.subscribe("turn_finished", "interrupted", "delivery_completed") as events:
                for number in range(ROUNDS):
                    await robot.runtime.send_message(f"Frage {number}.")
                    await until(lambda: len(tts.posted) == number + 1)
                    await robot.runtime.stop_speech()
                tts.durations = [0.05]
                backend.text = "Letzte Antwort."
                await robot.runtime.send_message("Letzte Frage.")
                await until(lambda: "Letzte Antwort." in tts.said and not tts.sounding())
                await until(lambda: robot.runtime.conversation_state == "idle")
                seen = []
                while not events.empty():
                    seen.append(events.get_nowait())
            turn_ids = [event.turn_id for event in seen if event.kind == "turn_finished"]
            assert len(turn_ids) == len(set(turn_ids)) == ROUNDS + 1
            assert [event.turn_id for event in seen if event.kind == "interrupted"] == turn_ids[:ROUNDS]
            assert [event.turn_id for event in seen if event.kind == "delivery_completed"] == turn_ids[ROUNDS:]
            assert tts.overlaps == 0
            assert len([item for item in tts.posted if item.cut]) == ROUNDS
            assert tts.said[:ROUNDS] == ["Erster Satz."] * ROUNDS and tts.said[-1] == "Letzte Antwort."
            visitor = [line["text"] for line in lines(robot) if line["speaker"] == "visitor"]
            assert visitor == [f"Frage {number}." for number in range(ROUNDS)] + ["Letzte Frage."]
            assert answers(robot)[-1]["content"] == "Letzte Antwort."
            assert speak_tasks() == []

    run(scenario)


ROOT = Path(__file__).resolve().parents[1]


def test_only_a_test_entry_point_can_bring_the_driver_and_fake_services():
    """The test driver and the fake services reach the app only through ``create_test_app``.

    ``main()`` builds the app with no arguments, no module of the package imports the
    test server, and a fresh interpreter that builds the production app has neither the
    test server nor any ``/api/test`` route.
    """
    main = ast.parse((ROOT / "nao_fair" / "main.py").read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(main) if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "create_app"]
    assert len(calls) == 1 and not calls[0].args and not calls[0].keywords
    importers = [
        path.name
        for path in (ROOT / "nao_fair").rglob("*.py")
        if re.search(r"^\s*(from|import)\s+nao_fair(\.test_server|\s+import\s+test_server)", path.read_text(encoding="utf-8"), re.M)
        and path.name != "test_server.py"
    ]
    assert importers == []
    fakes = [
        path.name
        for path in (ROOT / "nao_fair").rglob("*.py")
        if path.name not in ("test_server.py", "test_driver.py") and re.search(r"FakeServices|\"provider\": \"fake\"", path.read_text(encoding="utf-8"))
    ]
    assert fakes == []
    code = f"""
import os, sys
os.environ["NAO_FAIR_DB"] = {str(ROOT / "nonexistent" / "x.sqlite")!r}
os.environ["NAO_FAIR_SECRETS"] = {str(ROOT / "nonexistent" / "s.json")!r}
import nao_fair.main
assert "nao_fair.test_server" not in sys.modules, "the test server was imported"
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


def test_the_production_app_runs_the_real_services_and_refuses_without_keys(tmp_path, monkeypatch):
    for variable in ("OPENAI_API_KEY", "GLADIA_API_KEY"):
        monkeypatch.delenv(variable, raising=False)
    app = create_app(db_path=tmp_path / "db", secrets_path=tmp_path / "secrets", serve_frontend=False)
    runtime = app.state.runtime
    assert runtime.driver is None
    assert runtime._open_session is open_zuruf_session
    assert not [path for path in app.openapi()["paths"] if path.startswith("/api/test")]
    project = runtime.project()
    assert project.services.stt.provider == "gladia" and project.services.llm.provider == "openai"
    assert runtime._prepare_project(project) is project
    with TestClient(app, base_url=BASE) as client:
        with client.websocket_connect("ws://127.0.0.1/api/browser-test") as ws:
            message = ws.receive_json()
        assert message["type"] == "error" and "Schlüssel" in message["message"]
        assert runtime.browser_test is None
        assert client.get("/api/test/driver").status_code == 404
        assert client.post("/api/test/driver", json={"events": []}).status_code == 404
        assert runtime._conversation is None


CYCLES = 3


def test_repeated_webrtc_start_and_stop_leave_no_call_session_or_old_secret(tmp_path):
    """Several real WebRTC calls in a row, each ended by the test's own stop (#496, #497)."""
    aiortc = pytest.importorskip("aiortc")
    from aiortc.mediastreams import AudioStreamTrack

    async def one_cycle(app, runtime) -> str:
        test = runtime.claim_browser_test(BrowserTest(runtime))
        await test.start()
        secret = (await test.mint())["value"]
        peer = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
        peer.addTrack(AudioStreamTrack())
        channel = peer.createDataChannel("oai-events")
        events: asyncio.Queue = asyncio.Queue()
        channel.on("message", lambda message: events.put_nowait(json.loads(message)))
        try:
            await peer.setLocalDescription(await peer.createOffer())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
                response = await client.post(
                    CALLS_PATH,
                    content=peer.localDescription.sdp.encode(),
                    headers={**OFFER, "Authorization": f"Bearer {secret}", "Origin": BASE},
                )
            assert response.status_code == 201, response.text
            await peer.setRemoteDescription(aiortc.RTCSessionDescription(response.text, "answer"))
            while (event := await asyncio.wait_for(events.get(), 15))["type"] != "session.created":
                assert event["type"] != "error", event
            assert [client.role for client in test.gateway.clients] == ["device"]
            session, gateway = test.session, test.gateway
            await runtime.stop_browser_test("Test beendet.")
            assert closed(session) and runtime.browser_test is None
            await until(lambda: channel.readyState == "closed" or peer.connectionState in ("closed", "failed"), 10)
            assert not gateway.clients
        finally:
            await peer.close()
        return secret

    async def scenario():
        app, _ = make_app(tmp_path)
        runtime = app.state.runtime
        runtime.attach_loop(asyncio.get_running_loop())
        secrets = []
        try:
            for _ in range(CYCLES):
                secrets.append(await one_cycle(app, runtime))
            assert len(set(secrets)) == CYCLES  # a fresh secret for every test
            # An old test's secret opens nothing: no test exists, so 409, not a resurrected call.
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
                late = await client.post(
                    CALLS_PATH, content=b"v=0\r\n", headers={**OFFER, "Authorization": f"Bearer {secrets[0]}", "Origin": BASE}
                )
            assert late.status_code in (401, 409) and runtime.browser_test is None
        finally:
            await runtime.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 90))
