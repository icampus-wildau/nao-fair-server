"""The Playwright backend's robot runs a real Zuruf session (vschroeter/Zuruf#494).

``create_test_app`` with ``TestDriver(session=True)``: a driver connect opens the session
with fake STT and scripted answers, ``/api/zuruf`` serves it to operator windows, a driver
``turn`` lands in its history, ``hold``/``release`` keep the robot thinking or speaking, and
a driver disconnect closes it. Simulated over a real local socket; no key, no network.
"""

from __future__ import annotations

import asyncio

import httpx
from operator_support import Window, refused_status, serving
from session_support import RELAY, lines, run, until

from nao_fair.operator_gateway import CLOSE_SESSION_ENDED
from nao_fair.test_driver import FakeLink
from nao_fair.test_server import create_test_app

CONNECT = {"type": "picture", "connection": {"state": "connected", "address": "192.0.2.10"}}
DISCONNECT = {"type": "picture", "connection": {"state": "disconnected"}}


def test_the_test_backend_serves_a_real_session_to_operator_windows(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GLADIA_API_KEY", raising=False)

    async def scenario():
        app = create_test_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
        runtime = app.state.runtime
        runtime.attach_loop(asyncio.get_running_loop())
        hub = runtime.hub.subscribe()  # the driver waits for one console
        try:
            async with serving(app) as port, httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:

                async def drive(*events) -> httpx.Response:
                    return await http.post("/api/test/driver", json={"events": list(events)}, timeout=20)

                assert await refused_status(port) == 503  # no robot, no session
                assert (await drive(CONNECT)).status_code == 204
                assert runtime._conversation is not None and runtime.zuruf_session is not None

                assert (await drive({"type": "turn", "visitor": "Frage", "nao": "Antwort"})).status_code == 204
                assert lines(runtime) == [{"speaker": "visitor", "text": "Frage"}, {"speaker": "nao", "text": "Antwort"}]
                window = await Window.join(port, "control")
                history = [(item["role"], item["content"]) for item in window.ready["snapshot"]["history"]]
                assert history == [("user", "Frage"), ("assistant", "Antwort")]

                held = await drive({"type": "turn", "visitor": "Noch was?", "nao": "Gleich.", "hold": "speaking"})
                assert held.status_code == 204
                assert runtime.conversation_state == "speaking"
                assert (await drive({"type": "release"})).status_code == 204
                await until(lambda: len(lines(runtime)) == 4)

                held = await drive({"type": "turn", "visitor": "Und?", "nao": "Moment.", "hold": "thinking"})
                assert held.status_code == 204 and runtime.conversation_state == "thinking"
                assert (await drive({"type": "release"})).status_code == 204
                await until(lambda: len(lines(runtime)) == 6)

                assert (await drive({"type": "transcript.message"})).status_code == 400  # the old relay is gone
                assert (await drive(DISCONNECT)).status_code == 204
                assert runtime._conversation is None and runtime.zuruf_session is None
                assert await window.closed_with() == CLOSE_SESSION_ENDED
                seen = []
                while not hub.empty():
                    seen.append(hub.get_nowait()["type"])
                assert "zuruf.session" in seen and not set(seen) & set(RELAY)
        finally:
            runtime.hub.unsubscribe(hub)
            await runtime.shutdown()

    run(scenario)


def test_the_stand_in_link_speaks_dialog_lines_like_the_robot_link():
    """``Runtime`` passes ``current`` to ``speak_dialog_line``; the stand-in once lacked it,
    so every dialog line in the Playwright backend failed with a TypeError (#500)."""

    async def scenario():
        link = FakeLink("NAO")
        started = []

        async def on_started() -> None:
            started.append(True)

        assert await link.speak_dialog_line("Hallo", "plain", None, on_started, current=lambda: True)
        assert not await link.speak_dialog_line("Alt", "plain", None, on_started, current=lambda: False)
        assert started == [True]

    run(scenario)
