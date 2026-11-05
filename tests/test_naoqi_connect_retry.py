import asyncio

import pytest

from nao_fair.robot.live import _connect_with_retry


def test_transient_disconnected_is_retried():
    attempts = []
    expected = object()

    def connect():
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError('disconnected')
        return expected

    assert asyncio.run(_connect_with_retry(connect, timeout=2, retry_delay=0.01)) is expected
    assert len(attempts) == 3


def test_permanent_error_is_not_retried():
    attempts = []

    def connect():
        attempts.append(1)
        raise RuntimeError('invalid configuration')

    with pytest.raises(RuntimeError, match='invalid configuration'):
        asyncio.run(_connect_with_retry(connect, timeout=2, retry_delay=0.01))
    assert len(attempts) == 1
