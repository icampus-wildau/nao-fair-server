"""Holding phrases and spoken error feedback reach the robot's and the browser's own speech.

The session runs with ``services.tts = fake``: nothing is synthesized in Zuruf. The robot
(``Nao.speak``) gets a holding phrase as segment 0 of the turn's answer and spoken feedback
as a ``say`` line; the browser test's Realtime device gets both as
``response.output_text.delta`` events, which its page speaks (vschroeter/Zuruf#632).
Simulated: fake NAOqi, fake bridge, Zuruf's fake services, one local WebRTC call.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from session_support import FakeOpener, HeldBackend, LiveRobot, lines, run, until
from test_browser_test import BASE, OFFER, make_app

from nao_fair.browser_test import CALLS_PATH, BrowserTest
from nao_fair.models import RobotDraft

DEFAULT_HOLDING = ("Moment.", "Einen Moment.", "Moment, bitte.")
EXTENSION_EVENT = "zuruf."
"""The prefix of Zuruf's Realtime extension events (a protocol name, no module path)."""


def test_a_holding_phrase_reaches_the_robots_own_speech(tmp_path, monkeypatch):
    async def scenario():
        backend = HeldBackend()
        backend.hold = asyncio.Event()
        opener = FakeOpener(
            backend=backend,
            session={"holding_phrases": {"mode": "delay", "late_seconds": 0.2}},
        )
        async with LiveRobot(tmp_path, monkeypatch, opener) as robot:
            await robot.connect()
            assert opener.projects[-1].services.tts.provider == "fake"
            await robot.runtime.send_message("Wie spät ist es?")
            await until(lambda: len(robot.nao.said) == 1)
            assert robot.nao.said[0] in DEFAULT_HOLDING
            backend.hold.set()
            await until(lambda: len(robot.nao.said) == 2)
            assert robot.nao.said[1] == "Okay."
            # The holding phrase never enters the history.
            assert [line["text"] for line in lines(robot)] == [
                "Wie spät ist es?",
                "Okay.",
            ]

    run(scenario)


def robot_draft(runtime, **changes) -> dict:
    return {
        key: getattr(runtime.applied, key) for key in RobotDraft.model_fields
    } | changes


def test_the_curated_holding_phrase_and_timeout_text_reach_the_robot(
    tmp_path, monkeypatch
):
    async def scenario():
        backend = HeldBackend()
        opener = FakeOpener(backend=backend, session={"listen_seconds": 0.3})
        async with LiveRobot(tmp_path, monkeypatch, opener) as robot:
            await robot.connect()
            await until(lambda: robot.runtime._bridge_ready is True)
            runtime = robot.runtime
            draft = robot_draft(
                runtime,
                holding_phrases_enabled=True,
                holding_late_seconds=0.2,
                phrases={
                    "holding_phrases": ["Moment, ich überlege."],
                    "no_speech": "Ich habe dich nicht gehört.",
                },
            )
            await runtime.apply("robot", draft, runtime.applied.revision)
            await until(lambda: runtime._conversation is not None)
            # Nobody speaks after the activation: its own no_speech text (vschroeter/Zuruf#631).
            await runtime.start_conversation()
            await until(
                lambda: robot.nao.said == ["Ich habe dich nicht gehört."], timeout=5
            )
            await until(lambda: runtime.conversation_state == "idle")
            backend.hold = asyncio.Event()
            await runtime.send_message("Wie spät ist es?")
            await until(lambda: len(robot.nao.said) == 2)
            assert robot.nao.said[1] == "Moment, ich überlege."
            backend.hold.set()
            await until(lambda: len(robot.nao.said) == 3)
            assert robot.nao.said[2] == "Okay."

    run(scenario)


def test_spoken_feedback_reaches_the_browser_tests_own_speech(tmp_path):
    aiortc = pytest.importorskip("aiortc")
    from aiortc.mediastreams import AudioStreamTrack

    async def scenario():
        app, _ = make_app(tmp_path, FakeOpener(session={"listen_seconds": 0.3}))
        runtime = app.state.runtime
        runtime.attach_loop(asyncio.get_running_loop())
        test = runtime.claim_browser_test(BrowserTest(runtime))
        await test.start()
        secret = (await test.mint())["value"]
        peer = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
        peer.addTrack(AudioStreamTrack())  # silence: nobody speaks after the activation
        channel = peer.createDataChannel("oai-events")
        events: asyncio.Queue = asyncio.Queue()
        channel.on("message", lambda message: events.put_nowait(json.loads(message)))

        async def until_event(kind: str) -> dict:
            while (event := await asyncio.wait_for(events.get(), 15))["type"] != kind:
                pass
            return event

        try:
            await peer.setLocalDescription(await peer.createOffer())
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
                response = await client.post(
                    CALLS_PATH,
                    content=peer.localDescription.sdp.encode(),
                    headers={
                        **OFFER,
                        "Authorization": f"Bearer {secret}",
                        "Origin": BASE,
                    },
                )
            assert response.status_code == 201, response.text
            await peer.setRemoteDescription(
                aiortc.RTCSessionDescription(response.text, "answer")
            )
            await until_event("session.created")
            extensions = ["input.activate", "state", "output_text.played"]
            channel.send(
                json.dumps(
                    {
                        "type": "session.update",
                        "session": {
                            "type": "realtime",
                            "output_modalities": ["text"],
                            "zuruf": {"version": 1, "extensions": extensions},
                        },
                    }
                )
            )
            await until_event("session.updated")
            channel.send(json.dumps({"type": f"{EXTENSION_EVENT}input.activate"}))
            delta = await until_event("response.output_text.delta")
            assert delta["delta"] == "Ich habe leider nichts gehört."
        finally:
            await peer.close()
            await runtime.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 60))
