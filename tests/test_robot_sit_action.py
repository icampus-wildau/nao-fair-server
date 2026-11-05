import asyncio
from types import SimpleNamespace

from nao_fair.robot.live import LiveLink
from naoqi_control.log import _StdLog
from naoqi_control.motion import Motion


def test_sit_gesture_releases_body_after_posture_move():
    async def run():
        commands = []

        class Future:
            def isFinished(self):
                return True

            def value(self):
                return True

        class Posture:
            def goToPosture(self, name, speed, _async=False):
                commands.append(('posture', name, speed, _async))
                return Future() if _async else True

            def getPosture(self):
                return 'Sit'

        class Body:
            def setStiffnesses(self, chain, value):
                commands.append(('stiffness', chain, value))

        services = {'ALMotion': Body(), 'ALRobotPosture': Posture()}
        session = SimpleNamespace(service=lambda name: services[name])

        async def call_qi(fn, *args, **kwargs):
            return fn(*args)

        body = Motion(session, call_qi, lambda: False, _StdLog())
        nao = SimpleNamespace(session=session, motion=body, call_qi=call_qi)
        link = LiveLink(None, nao, 'NAO')
        await link.execute_motion('sit')
        assert commands == [
            ('stiffness', 'Body', 1.0),
            ('posture', 'Sit', 0.5, True),
            ('stiffness', 'Body', 0.0),
        ]

    asyncio.run(run())


def test_failed_sit_does_not_release_stiffness():
    async def run():
        import pytest

        commands = []

        class Future:
            def isFinished(self):
                return True

            def value(self):
                return False

        class Posture:
            def goToPosture(self, name, speed, _async=False):
                return Future()

        class Body:
            def setStiffnesses(self, chain, value):
                commands.append((chain, value))

        services = {'ALMotion': Body(), 'ALRobotPosture': Posture()}
        session = SimpleNamespace(service=lambda name: services[name])

        async def call_qi(fn, *args, **kwargs):
            return fn(*args)

        body = Motion(session, call_qi, lambda: False, _StdLog())
        link = LiveLink(None, SimpleNamespace(session=session, motion=body, call_qi=call_qi), 'NAO')
        with pytest.raises(RuntimeError, match='hinsetzen'):
            await link.execute_motion('sit')
        assert commands == [('Body', 1.0)]

    asyncio.run(run())


def test_stopped_sit_does_not_release_stiffness_while_moving():
    async def run():
        commands = []
        started = asyncio.Event()
        done = asyncio.Event()

        class Future:
            def isFinished(self):
                return done.is_set()

        class Posture:
            def goToPosture(self, name, speed, _async=False):
                started.set()
                return Future()

        class Body:
            def setStiffnesses(self, chain, value):
                commands.append((chain, value))

            def stopMove(self):
                pass

        services = {'ALMotion': Body(), 'ALRobotPosture': Posture()}
        session = SimpleNamespace(service=lambda name: services[name])

        async def call_qi(fn, *args, **kwargs):
            return fn(*args)

        body = Motion(session, call_qi, lambda: False, _StdLog())
        link = LiveLink(None, SimpleNamespace(session=session, motion=body, call_qi=call_qi), 'NAO')
        task = asyncio.create_task(link.execute_motion('sit'))
        await asyncio.wait_for(started.wait(), 1)
        await link.stop_motion()
        done.set()
        await asyncio.wait_for(task, 1)
        assert commands == [('Body', 1.0)]

    asyncio.run(run())
