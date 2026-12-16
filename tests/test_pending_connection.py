from __future__ import annotations

import asyncio

from zuruf import State

from nao_fair.app import create_app
from nao_fair.test_driver import TestDriver
from session_support import FakeOpener, LiveRobot, conversation_tasks, run, until


class DelayedDriver(TestDriver):
    def __init__(self):
        super().__init__(name="Milo")
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def open(self, address):
        self.started.set()
        await self.release.wait()
        return self.name


def test_disconnect_aborts_pending_connection(tmp_path):
    async def scenario():
        driver = DelayedDriver()
        app = create_app(driver=driver, db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
        runtime = app.state.runtime
        runtime.attach_loop(asyncio.get_running_loop())
        connecting = asyncio.create_task(runtime.connect("192.0.2.10"))
        await driver.started.wait()
        await runtime.disconnect()
        driver.release.set()
        await connecting
        assert runtime.status()["state"] == "disconnected"
        await runtime.shutdown()

    asyncio.run(scenario())


def test_disconnect_while_the_session_opens_closes_the_late_session(tmp_path, monkeypatch):
    async def scenario():
        opener = FakeOpener()
        opener.hold = asyncio.Event()
        async with LiveRobot(tmp_path, monkeypatch, opener) as robot:
            await robot.runtime.connect("127.0.0.1")
            await asyncio.wait_for(opener.started.wait(), 2)
            disconnecting = asyncio.create_task(robot.runtime.disconnect())
            await asyncio.sleep(0.1)
            assert not disconnecting.done()  # teardown waits for the half-open session
            opener.hold.set()
            await asyncio.wait_for(disconnecting, 10)
            assert robot.runtime._conversation is None
            assert [session.state for session in opener.sessions] == [State.CLOSED]
            assert robot.links[-1]._device is None and robot.nao.closed
            assert conversation_tasks() == []
            failures = [item for item in robot.drain() if item["type"] == "action.failed"]
            assert failures == []

    run(scenario)


def test_switching_robots_replaces_the_session(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            first = robot.runtime._conversation
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(robot.runtime.transcript) == 2)
            await robot.runtime.connect("localhost")
            await until(lambda: robot.runtime._conversation not in (None, first))
            assert first.closed and robot.naos[0].closed and not robot.naos[1].closed
            assert robot.runtime.connection.address == "localhost"
            assert robot.runtime.transcript == []
            assert robot.runtime._conversation.history() == []

    run(scenario)


def test_event_stream_unsubscribes_when_browser_disconnects(tmp_path):
    from nao_fair.app import events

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
        app = create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
        runtime = app.state.runtime
        runtime.attach_loop(asyncio.get_running_loop())
        socket = Socket(app)
        await asyncio.wait_for(events(socket), timeout=1)
        assert socket.sent[0]["type"] == "picture"
        assert runtime.hub._subscribers == []
        await runtime.shutdown()

    asyncio.run(scenario())
