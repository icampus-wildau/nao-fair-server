"""The browser microphone test's lifecycle and credentials (vschroeter/Zuruf#496).

A real ``ZurufSession`` with Zuruf's fake services (``FakeOpener``), the test driver as
robot, temporary data and fake key values; no network except one local WebRTC call.
"""

import asyncio
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import nao_fair.browser_test as browser
from nao_fair.app import create_app
from nao_fair.browser_test import CALLS_PATH, BrowserTest
from nao_fair.models import RobotDraft
from nao_fair.test_driver import TestDriver
from session_support import FakeOpener, until

BASE = "http://127.0.0.1"
SOCKET = "ws://127.0.0.1/api/browser-test"  # the test client's sockets ignore base_url
OFFER = {"Content-Type": "application/sdp"}
PROVIDER_KEYS = ("test-gladia-key-value", "test-openai-key-value")


def make_app(tmp_path, opener=None):
    opener = opener or FakeOpener()
    app = create_app(
        driver=TestDriver(),
        db_path=tmp_path / "db",
        secrets_path=tmp_path / "secrets",
        open_session=opener,
        prepare_project=opener.prepare,
        serve_frontend=False,
    )
    app.state.runtime.secrets.put("gladia", PROVIDER_KEYS[0])
    app.state.runtime.secrets.put("openai", PROVIDER_KEYS[1])
    return app, opener


@pytest.fixture
def fair(tmp_path):
    app, opener = make_app(tmp_path)
    with TestClient(app, base_url=BASE) as client:
        yield SimpleNamespace(app=app, client=client, opener=opener, runtime=app.state.runtime)


def receive(ws, kind):
    while True:
        message = ws.receive_json()
        if message["type"] == kind:
            return message
        assert message["type"] in ("starting", "secret"), message


def call(client, secret=None, **headers):
    sent = dict(OFFER, **headers)
    if secret is not None:
        sent["Authorization"] = f"Bearer {secret}"
    return client.post(CALLS_PATH, content=b"v=0\r\n", headers=sent)


def closed(session) -> bool:
    return str(session.state) == "closed"


def no_keys(text: str, *secrets: str) -> bool:
    return not any(value in text for value in (*PROVIDER_KEYS, *secrets))


def test_a_start_opens_an_isolated_session_and_hands_out_a_bound_secret(fair):
    with fair.client.websocket_connect(SOCKET) as ws:
        starting = receive(ws, "starting")
        ready = receive(ws, "ready")
        assert ready["test_id"] == starting["test_id"]
        secret = ready["client_secret"]["value"]
        assert secret.startswith("ek_")
        assert ready["calls_url"] == CALLS_PATH  # no key in the URL
        test = fair.runtime.browser_test
        assert not closed(test.session) and test.session is not fair.runtime._conversation
        assert fair.opener.projects[-1].assistant.name == "NAO"
        # A fresh secret before a reconnect; still the same test.
        ws.send_json({"type": "secret"})
        again = receive(ws, "secret")["client_secret"]["value"]
        assert again.startswith("ek_") and again != secret
        assert no_keys(json.dumps(ready)) and test._token not in json.dumps(ready)
        ws.send_json({"type": "stop"})
        assert receive(ws, "closed")["message"] == "Test beendet."
    assert fair.runtime.browser_test is None and test.session is None
    assert closed(fair.opener.sessions[-1])


def test_concurrent_starts_admit_one_and_refuse_the_second_window(fair):
    fair.opener.hold = asyncio.Event()
    with fair.client.websocket_connect(SOCKET) as first:
        receive(first, "starting")
        with fair.client.websocket_connect(SOCKET) as second:
            assert "läuft bereits" in receive(second, "error")["message"]
        fair.client.portal.call(fair.opener.hold.set)
        receive(first, "ready")
        with fair.client.websocket_connect(SOCKET) as third:
            assert "läuft bereits" in receive(third, "error")["message"]
        assert len(fair.opener.sessions) == 1
    assert fair.runtime.browser_test is None


def test_a_robot_cannot_connect_while_a_test_starts_or_runs_and_a_test_waits_for_no_robot(fair):
    fair.opener.hold = asyncio.Event()
    with fair.client.websocket_connect(SOCKET) as ws:
        receive(ws, "starting")
        refused = fair.client.post("/api/robot/connect", json={"address": "10.0.0.5"})
        assert refused.status_code == 409
        fair.client.portal.call(fair.opener.hold.set)
        receive(ws, "ready")
        assert fair.client.post("/api/robot/connect", json={"address": "10.0.0.5"}).status_code == 409
        ws.send_json({"type": "stop"})
        receive(ws, "closed")
    connected = fair.client.post("/api/robot/connect", json={"address": "10.0.0.5"})
    assert connected.json()["state"] == "connected"
    with fair.client.websocket_connect(SOCKET) as ws:
        assert "Roboter trennen" in receive(ws, "error")["message"]
    assert fair.runtime.browser_test is None


def test_a_failed_setup_releases_the_test_without_key_material(fair):
    fair.opener.fail = RuntimeError(f"upstream refused {PROVIDER_KEYS[0]}")
    with fair.client.websocket_connect(SOCKET) as ws:
        error = receive(ws, "error")["message"]
        assert "konnte nicht starten" in error and no_keys(error)
    assert fair.runtime.browser_test is None
    fair.opener.fail = None
    with fair.client.websocket_connect(SOCKET) as ws:
        receive(ws, "ready")


def test_leaving_during_setup_closes_the_session_once_it_opened(fair):
    fair.opener.hold = asyncio.Event()
    with fair.client.websocket_connect(SOCKET) as ws:
        receive(ws, "starting")
        test = fair.runtime.browser_test
        # The socket's end waits for the session still opening: release it meanwhile.
        threading.Timer(0.3, fair.client.portal.call, (fair.opener.hold.set,)).start()
    fair.client.portal.call(asyncio.wait_for, test.ended.wait(), 10)
    assert fair.runtime.browser_test is None
    assert fair.opener.sessions and closed(fair.opener.sessions[-1])
    assert test.gateway is None


def test_stop_twice_and_a_stale_close_leave_the_next_test_alone(fair):
    with fair.client.websocket_connect(SOCKET) as ws:
        old_secret = receive(ws, "ready")["client_secret"]["value"]
        old = fair.runtime.browser_test
        ws.send_json({"type": "stop"})
        receive(ws, "closed")
    fair.client.portal.call(old.close, "noch einmal")  # returns at once
    fair.client.portal.call(fair.runtime.stop_browser_test, "keiner")
    with fair.client.websocket_connect(SOCKET) as ws:
        receive(ws, "ready")
        current = fair.runtime.browser_test
        assert current is not old
        fair.runtime.release_browser_test(old)  # a late cleanup of the old test
        assert fair.runtime.browser_test is current
        # The old test's secret cannot revive anything: the new gateway does not know it.
        refused = call(fair.client, old_secret)
        assert refused.status_code == 401 and no_keys(refused.text, old_secret)
        ws.send_json({"type": "stop"})
        receive(ws, "closed")


def test_a_start_right_after_a_stop_waits_for_the_closing_test(fair):
    """The page's Stop then Start: the old socket's test may still be closing."""

    async def event():
        return asyncio.Event()

    closing = SimpleNamespace(closing=True, ended=fair.client.portal.call(event))
    fair.runtime.browser_test = closing

    async def finish():
        await asyncio.sleep(0.3)
        fair.runtime.release_browser_test(closing)
        closing.ended.set()

    fair.client.portal.start_task_soon(finish)
    with fair.client.websocket_connect(SOCKET) as ws:
        receive(ws, "ready")
        assert fair.runtime.browser_test is not closing
        ws.send_json({"type": "stop"})
        receive(ws, "closed")


def test_calls_need_the_current_tests_unexpired_secret_from_an_allowed_page(fair, monkeypatch):
    assert call(fair.client, "ek_whatever").status_code == 409  # no test
    with fair.client.websocket_connect(SOCKET) as ws:
        secret = receive(ws, "ready")["client_secret"]["value"]
        token = fair.runtime.browser_test._token
        for response in (
            call(fair.client),
            call(fair.client, "ek_" + "x" * 43),
            call(fair.client, "not-a-secret"),
        ):
            assert response.status_code == 401
            assert no_keys(response.text, secret, token)
        foreign = call(fair.client, secret, Origin="http://evil.example")
        assert foreign.status_code == 403 and no_keys(foreign.text, secret)
        rebound = fair.client.post(
            "http://evil.example" + CALLS_PATH, content=b"v=0", headers={**OFFER, "Authorization": f"Bearer {secret}"}
        )
        assert rebound.status_code == 403
        # A valid secret passes the checks and reaches the offer (this one is no SDP).
        assert call(fair.client, secret, Origin=BASE).status_code == 400
        # Two minutes later the 60 s secret has expired (wall clock only, no Zuruf internals).
        now = time.time
        monkeypatch.setattr(time, "time", lambda: now() + 120)
        expired = call(fair.client, secret)
        assert expired.status_code == 401 and no_keys(expired.text, secret)
        monkeypatch.undo()
        ws.send_json({"type": "stop"})
        receive(ws, "closed")
    assert call(fair.client, secret).status_code == 409


def test_foreign_pages_cannot_open_the_owner_socket(fair):
    for headers, url in (
        ({"Origin": "http://evil.example"}, SOCKET),
        ({}, "ws://evil.example/api/browser-test"),
    ):
        with pytest.raises(WebSocketDisconnect):
            with fair.client.websocket_connect(url, headers=headers) as ws:
                ws.receive_json()
    assert fair.runtime.browser_test is None


def test_apply_ends_the_test_and_the_socket_says_why(fair):
    with fair.client.websocket_connect(SOCKET) as ws:
        receive(ws, "ready")
        session = fair.runtime.browser_test.session
        applied = fair.runtime.applied
        draft = {key: getattr(applied, key) for key in RobotDraft.model_fields} | {"volume": 40}
        response = fair.client.post("/api/config/apply", json={
            "screen": "robot", "expected_revision": applied.revision, "draft": draft,
        })
        assert response.status_code == 200, response.text
        assert "erneut starten" in receive(ws, "closed")["message"]
    assert fair.runtime.browser_test is None and closed(session)


def test_no_browser_call_ends_the_test(fair, monkeypatch):
    monkeypatch.setattr(browser, "JOIN_TIMEOUT_SECS", 0.2)
    monkeypatch.setattr(browser, "WATCH_INTERVAL_SECS", 0.05)
    with fair.client.websocket_connect(SOCKET) as ws:
        receive(ws, "ready")
        assert receive(ws, "closed")["message"] == browser.NO_CALL
    assert fair.runtime.browser_test is None


def test_unknown_messages_end_the_test(fair):
    with fair.client.websocket_connect(SOCKET) as ws:
        receive(ws, "ready")
        ws.send_text("{nonsense")
        assert "Unbekannte Nachricht" in receive(ws, "error")["message"]
    assert fair.runtime.browser_test is None


def test_shutdown_closes_a_running_test(tmp_path):
    app, opener = make_app(tmp_path)
    with TestClient(app, base_url=BASE) as client:
        ws = client.websocket_connect(SOCKET).__enter__()
        receive(ws, "ready")
        session = app.state.runtime.browser_test.session
        client.portal.call(app.state.runtime.stop_browser_test, "Server wird beendet.")
        assert receive(ws, "closed")["message"] == "Server wird beendet."
        ws.__exit__(None, None, None)
    assert closed(session)


def test_the_retired_pcm_socket_is_gone(fair):
    with pytest.raises(WebSocketDisconnect):
        with fair.client.websocket_connect("ws://127.0.0.1/api/browser-audio") as ws:
            ws.receive_json()


def test_a_browser_only_install_needs_no_robot_packages(tmp_path):
    code = f"""
import sys
from pathlib import Path
for name in ("qi", "naoqi_control", "nao_websocket_bridge_client", "nao_websocket_bridge_protocol"):
    sys.modules[name] = None  # importing them fails
from fastapi.testclient import TestClient
from nao_fair.app import create_app
app = create_app(db_path=Path({str(tmp_path / 'db')!r}), secrets_path=Path({str(tmp_path / 's')!r}), serve_frontend=False)
with TestClient(app, base_url="http://127.0.0.1") as client:
    with client.websocket_connect({SOCKET!r}) as ws:
        assert ws.receive_json()["type"] == "error"  # no keys here; the route itself loads
    # A fresh database, no robot: the operator API answers and reports no conversation.
    assert client.get("/api/config/applied").json()["applied"]["revision"] == 1
    report = client.get("/api/system").json()
    assert report["checks"]["nao"]["state"] == "disconnected" and not report["conversation_ready"]
    assert client.post("/api/conversation/start").status_code == 409
import nao_fair.browser_test
assert not any(name.startswith("nao_fair.robot") for name in sys.modules), sorted(sys.modules)
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


def test_closing_the_test_ends_a_real_webrtc_call(tmp_path):
    aiortc = pytest.importorskip("aiortc")
    from aiortc.mediastreams import AudioStreamTrack

    async def scenario():
        app, _ = make_app(tmp_path)
        runtime = app.state.runtime
        runtime.attach_loop(asyncio.get_running_loop())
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
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
                response = await client.post(
                    CALLS_PATH,
                    content=peer.localDescription.sdp.encode(),
                    headers={**OFFER, "Authorization": f"Bearer {secret}", "Origin": BASE},
                )
            assert response.status_code == 201, response.text
            assert "ek_" not in response.headers["location"]
            await peer.setRemoteDescription(aiortc.RTCSessionDescription(response.text, "answer"))
            while (event := await asyncio.wait_for(events.get(), 15))["type"] != "session.created":
                assert event["type"] != "error", event
            assert [client.role for client in test.gateway.clients] == ["device"]
            session = test.session
            await runtime.stop_browser_test("Test beendet.")
            assert closed(session) and runtime.browser_test is None
            await until(lambda: channel.readyState == "closed" or peer.connectionState in ("closed", "failed"), 10)
        finally:
            await peer.close()
            await runtime.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 60))
