"""The microphone bridge as a Zuruf audio source (vschroeter/Zuruf#488). Simulated only.

No robot and no cloud: a local aiohttp server plays the robot's bridge with
``nao-websocket-bridge-protocol`` messages, the Zuruf session runs its ``fake``
services, and NAOqi is a fake controller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from nao_websocket_bridge_protocol import audio_format_payload, status_message
from zuruf import AudioSourceLost, ZurufDevice, ZurufProject, ZurufSession

from nao_fair.app import create_app
from nao_fair.models import Connection
from nao_fair.programs import _bridge_version
from nao_fair.robot import autostart
from nao_fair.robot.bridge_audio import NaoBridgeMicrophone
from nao_fair.robot.live import LiveLink
from nao_support import FakeEyes, fake_buttons

TOKEN = "geheim"
FORMAT = audio_format_payload()
BLOCK = b"\1\0" * 320  # 20 ms of 16 kHz mono PCM16


def status(dropped: int, subscribed: bool = True, version: str | None = None) -> str:
    return status_message(dropped, subscribed, version)


class FakeBridge:
    """The robot's bridge process. ``connections`` script what each connection sends.

    Bytes are PCM, numbers pauses, dicts JSON, other strings raw text. ``"STREAM"``
    sends ``BLOCK`` every 20 ms until the laptop closes its socket. After the script
    the bridge closes the connection. A wrong path token is refused.
    """

    def __init__(self, *connections, accept_delay: float = 0.0):
        self.connections = list(connections)
        self.accept_delay = accept_delay
        self.accepted = 0
        self.refused = 0
        self.open = 0
        self.laptop_closed = asyncio.Event()

    async def handle(self, request):
        if request.match_info["token"] != TOKEN:
            self.refused += 1
            raise web.HTTPForbidden()
        if self.accept_delay:
            await asyncio.sleep(self.accept_delay)
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        script = self.connections[min(self.accepted, len(self.connections) - 1)]
        self.accepted += 1
        self.open += 1
        try:
            for item in script:
                if item == "STREAM":
                    await self._stream(socket)
                    return socket
                if isinstance(item, bytes):
                    await socket.send_bytes(item)
                elif isinstance(item, (int, float)):
                    await asyncio.sleep(item)
                elif isinstance(item, str):
                    await socket.send_str(item)
                else:
                    await socket.send_str(json.dumps(item))
            await socket.close()
        except (ConnectionError, RuntimeError):
            pass
        finally:
            self.open -= 1
        return socket

    async def _stream(self, socket) -> None:
        reader = asyncio.ensure_future(socket.receive())
        try:
            while not reader.done() and not socket.closed:
                await socket.send_bytes(BLOCK)
                await asyncio.wait({reader}, timeout=0.02)
        except (ConnectionError, RuntimeError):
            pass
        finally:
            # Also when aiohttp cancels the handler because the laptop went away.
            reader.cancel()
            self.laptop_closed.set()

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/{token}", self.handle)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        self.port = self.server.port
        return self

    async def __aexit__(self, *args):
        await self.server.close()

    def microphone(self, token: str = TOKEN, **kwargs) -> NaoBridgeMicrophone:
        return NaoBridgeMicrophone("127.0.0.1", self.port, token, **kwargs)


async def read_all(stream) -> tuple[list[bytes], AudioSourceLost | None]:
    received = []
    try:
        async for block in stream:
            received.append(block)
    except AudioSourceLost as lost:
        return received, lost
    return received, None


async def until(ready, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not ready():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


def run(scenario) -> None:
    asyncio.run(asyncio.wait_for(scenario(), 30))


def drain(events: asyncio.Queue) -> list:
    seen = []
    while not events.empty():
        seen.append(events.get_nowait())
    return seen


class Robot(ZurufDevice):
    """The microphone part of the robot device; C2 (#489) adds speech, eyes and buttons."""

    turn_end = "release"

    def __init__(self, source, link: LiveLink | None = None):
        self.source = source
        self.link = link

    def microphone(self):
        return self.source

    async def start(self):
        if self.link is not None:
            await self.link.attach_device(self)

    async def stop(self):
        if self.link is not None:
            self.link.detach_device(self)


def open_session(device: Robot):
    return ZurufSession.open(ZurufProject(), credentials={}, device=device)


# -- the bridge contract


def test_format_status_and_audio_are_read_per_the_bridge_contract(caplog):
    async def scenario():
        script = [FORMAT, status(0, version="v1.2.0"), BLOCK, status(3), BLOCK]
        async with FakeBridge(script) as bridge:
            states = []
            microphone = bridge.microphone(on_change=lambda state, detail: states.append(state))
            with caplog.at_level(logging.WARNING, logger="nao_fair.robot.bridge_audio"):
                received, lost = await read_all(microphone.stream())
        assert received == [BLOCK, BLOCK]
        assert microphone.source_format.sample_rate == 16000
        assert microphone.source_format.channels == 1
        assert microphone.bridge_version == "v1.2.0"
        assert microphone.dropped_chunks == 3 and microphone.subscribed is True
        assert "dropped 3 chunks" in caplog.text
        assert "closed the connection" in lost.detail
        assert states == ["ready", "lost"]  # "connecting" is the initial state
        assert microphone.detail == lost.detail

    run(scenario)


@pytest.mark.parametrize(
    ("script", "detail"),
    [
        ([BLOCK], "audio before its format"),
        ([{**FORMAT, "sample_rate": 48000}, BLOCK], "sample_rate"),
        ([{**FORMAT, "channels": 2}, BLOCK], "channels"),
        ([{**FORMAT, "encoding": "pcm_f32le"}, BLOCK], "encoding"),
        ([{key: value for key, value in FORMAT.items() if key != "type"}, BLOCK], "unusable format"),
        (["kein json", BLOCK], "not a JSON object"),
        ([FORMAT, BLOCK, b"\1\0\1"], "not whole"),
        ([FORMAT, BLOCK, {**FORMAT, "sample_rate": 8000}, BLOCK], "changed its format"),
        ([FORMAT, BLOCK, status(0, subscribed=False), BLOCK], "released the robot's microphone"),
    ],
)
def test_a_broken_contract_drops_the_connection(script, detail):
    async def scenario():
        async with FakeBridge([*script, 1.0]) as bridge:
            microphone = bridge.microphone()
            received, lost = await read_all(microphone.stream())
        assert lost is not None and detail in lost.detail
        assert received in ([], [BLOCK])
        assert microphone.state == "lost"

    run(scenario)


def test_a_wrong_token_is_refused_and_stays_out_of_details():
    async def scenario():
        async with FakeBridge([FORMAT, BLOCK]) as bridge:
            microphone = bridge.microphone(token="falsch")
            received, lost = await read_all(microphone.stream())
            assert bridge.refused == 1 and bridge.accepted == 0
        assert received == [] and lost.detail.startswith("Could not connect")
        assert "falsch" not in lost.detail and "falsch" not in repr(microphone)

    run(scenario)


def test_a_new_connection_starts_clean_after_a_partial_block():
    # A half sample never reaches Zuruf, and the next connection announces its format again.
    async def scenario():
        async with FakeBridge([FORMAT, BLOCK, b"\1"], [BLOCK], [FORMAT, BLOCK]) as bridge:
            microphone = bridge.microphone()
            first, lost = await read_all(microphone.stream())
            assert first == [BLOCK] and "not whole" in lost.detail
            second, lost = await read_all(microphone.stream())
            assert second == [] and "audio before its format" in lost.detail
            third, lost = await read_all(microphone.stream())
            assert third == [BLOCK] and "closed the connection" in lost.detail
            assert bridge.accepted == 3

    run(scenario)


# -- capture switched off, disconnect, late dial


def test_a_reader_that_stops_closes_the_socket_without_a_loss():
    """A paused input (vschroeter/Zuruf#487): Zuruf stops reading, the socket closes,
    the state is ``idle``, not ``lost``; reading again dials anew."""

    async def scenario():
        async with FakeBridge([FORMAT, "STREAM"]) as bridge:
            states = []
            microphone = bridge.microphone(on_change=lambda state, detail: states.append(state))
            stream = microphone.stream()
            assert [await anext(stream) for _ in range(3)] == [BLOCK] * 3
            await stream.aclose()
            await asyncio.wait_for(bridge.laptop_closed.wait(), 1)
            await asyncio.sleep(0.2)
            assert microphone.state == "idle" and bridge.open == 0
            again = microphone.stream()
            assert await anext(again) == BLOCK and bridge.accepted == 2
            await again.aclose()
            await microphone.close()
        assert states == ["ready", "idle", "connecting", "ready", "idle", "closed"]

    run(scenario)


def test_close_shuts_the_laptop_socket_at_once_and_never_dials_again():
    async def scenario():
        async with FakeBridge([FORMAT, "STREAM"]) as bridge:
            microphone = bridge.microphone()
            blocks = []

            async def read():
                async for block in microphone.stream():
                    blocks.append(block)

            reading = asyncio.create_task(read())
            await until(lambda: len(blocks) >= 3)
            closed_at = time.monotonic()
            await microphone.close()
            await asyncio.wait_for(bridge.laptop_closed.wait(), 1)
            assert time.monotonic() - closed_at < 0.5
            await asyncio.wait_for(reading, 1)
            assert await read_all(microphone.stream()) == ([], None)
            await asyncio.sleep(0.2)
            assert bridge.accepted == 1 and bridge.open == 0

    run(scenario)


def test_a_dial_that_succeeds_after_close_is_dropped_unread():
    async def scenario():
        async with FakeBridge([FORMAT, "STREAM"], accept_delay=0.4) as bridge:
            microphone = bridge.microphone()
            reading = asyncio.create_task(read_all(microphone.stream()))
            await asyncio.sleep(0.1)  # the handshake is still pending
            await microphone.close()
            assert await asyncio.wait_for(reading, 1) == ([], None)
            await asyncio.sleep(0.6)
            assert bridge.open == 0
            assert microphone.state == "closed"

    run(scenario)


# -- in a Zuruf session: redial, availability events, activation


def test_loss_while_listening_ends_the_turn_and_the_session_redials():
    async def scenario():
        first = [FORMAT, BLOCK, 0.5]
        async with FakeBridge(first, [FORMAT, "STREAM"]) as bridge:
            microphone = bridge.microphone()
            async with open_session(Robot(microphone)) as session:
                with session.subscribe("audio_source", "interrupted") as events:
                    assert await asyncio.wait_for(session.activate(), 5)
                    lost_turn = session.turn_id
                    seen = []
                    async with asyncio.timeout(10):
                        while len(seen) < 3:
                            event = await events.get()
                            seen.append((event.kind, event.text, (event.details or {}).get("detail")))
                    assert seen == [
                        ("audio_source", "unavailable", "The device closed the connection (code 1000)."),
                        ("interrupted", "audio_source_lost", None),
                        ("audio_source", "available", ""),
                    ]
                    assert bridge.accepted == 2 and microphone.state == "ready"
                    # The new connection's audio opens no turn by itself.
                    assert session.turn_id is None
                    assert await asyncio.wait_for(session.activate(), 5)
                    assert session.turn_id not in (None, lost_turn)

    run(scenario)


def test_no_stt_before_activation():
    async def scenario():
        async with FakeBridge([FORMAT, "STREAM"]) as bridge:
            microphone = bridge.microphone()
            async with open_session(Robot(microphone)) as session:
                with session.subscribe("input_level") as levels, session.subscribe() as events:
                    await until(lambda: microphone.state == "ready")
                    await asyncio.sleep(1.5)
                    before = drain(events)
                    assert levels.qsize() > 0  # the session hears the bridge all along
                    assert not [event for event in before if event.kind in ("transcript", "committed")]
                    assert session.turn_id is None
                    # Push to talk: the gate passes the bridge's audio to STT only now.
                    assert await asyncio.wait_for(session.activate(), 5)
                    await asyncio.sleep(0.5)
                    await session.finish_input()
                    async with asyncio.timeout(5):
                        while True:
                            event = await events.get()
                            if event.kind == "transcript":
                                break
                    assert bridge.accepted == 1

    run(scenario)


def test_closing_the_session_closes_the_socket_without_redial():
    async def scenario():
        async with FakeBridge([FORMAT, "STREAM"]) as bridge:
            microphone = bridge.microphone()
            async with open_session(Robot(microphone)):
                await until(lambda: microphone.state == "ready")
            await asyncio.wait_for(bridge.laptop_closed.wait(), 2)
            await asyncio.sleep(0.8)
            assert bridge.accepted == 1 and bridge.open == 0

    run(scenario)


# -- the robot link: NAOqi stays in charge


class Memory:
    """ALMemory of the robot with an autostart process that acknowledges every lease."""

    def __init__(self):
        self.data = {autostart.ARMED_STATE: json.dumps({"armed": True, "change": "c1"})}
        self.leases = []

    def getData(self, key):
        return self.data[key]

    def insertData(self, key, value):
        self.data[key] = value

    def raiseEvent(self, key, value):
        self.data[key] = value
        if key == autostart.LEASE_SEQ:
            self.leases.append(self.data[autostart.LEASE_COMMAND])
            self.data[autostart.LEASE_ACK_SEQ] = value


class Finished:
    def isFinished(self):
        return True


class FakeNao:
    """A NAOqi controller: speech, gestures, memory and a health probe."""

    def __init__(self):
        self.memory = Memory()
        self.healthy = True
        self.said = []
        self.motions = []
        self.closed = False
        self.eyes = FakeEyes()
        self.buttons = fake_buttons()
        system = SimpleNamespace(robotName=self._robot_name)
        services = {"ALMemory": self.memory, "ALSystem": system}
        self.session = SimpleNamespace(service=lambda name: services[name])
        self.tts = SimpleNamespace(_post_say=self._post_say, stop_async=self._nothing)
        self.motion = SimpleNamespace(
            nod_and_wait=lambda: self._move("nod"), cancel=self._nothing, stop=self._nothing
        )

    def _robot_name(self):
        if not self.healthy:
            raise RuntimeError("Socket closed")
        return "NAO"

    def _post_say(self, text):
        self.said.append(text)
        return Finished()

    async def _move(self, name):
        self.motions.append(name)

    async def _nothing(self):
        return None

    async def call_qi(self, fn, *args, timeout=None):
        return fn(*args)

    async def close(self):
        self.closed = True


async def connected_link(tmp_path, bridge: FakeBridge) -> tuple[object, LiveLink, FakeNao]:
    runtime = create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json").state.runtime
    runtime.attach_loop(asyncio.get_running_loop())
    nao = FakeNao()
    link = LiveLink(runtime, nao, "NAO")
    link._address, link._bridge_port, link._bridge_token = "127.0.0.1", bridge.port, TOKEN
    link.autostart_synced = True
    link.open_microphone(runtime.applied)
    with runtime.lock:
        runtime._link = link
        runtime.connection = Connection(state="connected", address="127.0.0.1", name="NAO", failure=None)
    await link._read_robot_armed(force=True)
    await link.hold_autostart()
    return runtime, link, nao


def test_while_the_bridge_is_down_speech_gestures_armed_and_lease_keep_working(tmp_path):
    async def scenario():
        async with FakeBridge([]) as bridge:  # the bridge accepts and drops at once
            runtime, link, nao = await connected_link(tmp_path, bridge)
            changes = runtime.hub.subscribe()
            assert runtime.applied.autostart_enabled is True
            device = Robot(link.microphone, link)
            async with open_session(device) as session:
                await until(lambda: runtime._bridge_ready is False)
                assert not session.audio_source_available
                acks = link.last_autostart_ack
                await link.speak("Hallo, ich bin NAO.")
                await link.execute_motion("nod")
                await until(lambda: link.last_autostart_ack != acks, timeout=3)
                assert bridge.accepted >= 2  # Zuruf keeps redialing meanwhile
                assert nao.said == ["Hallo, ich bin NAO."] and nao.motions == ["nod"]
                assert runtime.applied.autostart_enabled is True
                assert runtime.connection.state == "connected" and runtime.connection.failure is None
                assert link._lease_task is not None and not link._lease_task.done()
                assert set(nao.memory.leases) == {"hold"}
                assert {"type": "bridge.changed", "ready": False} in [
                    {"type": item["type"], "ready": item.get("ready")} for item in drain(changes)
                ]

                # A failed NAOqi health check still disconnects.
                nao.healthy = False
                link._health = asyncio.create_task(link._watch_naoqi())
                await until(lambda: nao.closed, timeout=5)
                assert runtime.connection.state == "disconnected"
                assert runtime.connection.failure.startswith("NAOqi link dropped")
                assert runtime.connection.address == "127.0.0.1"
                assert nao.memory.leases[-1] == "release"
                assert link.microphone.state == "closed"
                assert not device.available

    run(scenario)


def test_disconnect_closes_the_laptop_socket_and_leaves_the_bridge_running(tmp_path):
    async def scenario():
        async with FakeBridge([FORMAT, status(2, version="v1.2.0"), "STREAM"]) as bridge:
            runtime, link, nao = await connected_link(tmp_path, bridge)
            async with open_session(Robot(link.microphone, link)) as session:
                await until(lambda: runtime._bridge_ready is True)
                assert link.bridge_socket_open()
                await until(lambda: link.bridge_status()["dropped_chunks"] == 2)
                assert link.bridge_status()["version"] == _bridge_version(runtime) == "v1.2.0"
                with session.subscribe("audio_source") as events:
                    await runtime.disconnect()
                    await asyncio.wait_for(bridge.laptop_closed.wait(), 1)
                    event = await asyncio.wait_for(events.get(), 1)
                    assert (event.text, event.details["detail"]) == ("unavailable", "Der Roboter wurde getrennt.")
                await asyncio.sleep(0.8)
                assert bridge.accepted == 1  # no redial to the old address
                assert runtime.connection.state == "disconnected" and runtime.connection.failure is None
                assert nao.closed and link.microphone.closed
            # The bridge process on the robot still accepts the next laptop.
            received, _ = await read_all(_first_blocks(bridge.microphone(), 2))
            assert received == [BLOCK, BLOCK] and bridge.accepted == 2

    run(scenario)


async def _first_blocks(microphone: NaoBridgeMicrophone, count: int):
    async for block in microphone.stream():
        yield block
        count -= 1
        if count == 0:
            await microphone.close()


def test_a_paused_input_is_not_a_bridge_loss(tmp_path):
    """Microphone off is ``Nao.pause_input`` (vschroeter/Zuruf#487): the socket closes,
    the session reports the input paused (not lost), readiness is unknown, and resuming
    dials again."""
    from nao_fair.robot.device import Nao

    async def scenario():
        async with FakeBridge([FORMAT, "STREAM"]) as bridge:
            runtime, link, _ = await connected_link(tmp_path, bridge)
            device = Nao(link)
            async with open_session(device) as session:
                await until(lambda: runtime._bridge_ready is True)
                changes = runtime.hub.subscribe()
                with session.subscribe("audio_source") as events:
                    await device.pause_input("Mikrofon aus")
                    await asyncio.wait_for(bridge.laptop_closed.wait(), 1)
                    paused = await asyncio.wait_for(events.get(), 1)
                    assert (paused.text, paused.details) == (
                        "unavailable", {"detail": "Mikrofon aus", "reason": "input_paused"}
                    )
                    await asyncio.sleep(0.6)
                    assert runtime._bridge_ready is None and device.input_state == "paused"
                    assert link.microphone.state == "idle" and bridge.open == 0
                    assert not await session.activate()  # refused at once
                    await device.resume_input()
                    await until(lambda: runtime._bridge_ready is True)
                    resumed = await asyncio.wait_for(events.get(), 1)
                    assert resumed.text == "available" and bridge.accepted == 2
                ready = [item["ready"] for item in drain(changes) if item["type"] == "bridge.changed"]
                assert ready == [None, True]
            await link.close()

    run(scenario)
