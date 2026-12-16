import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from nao_fair.app import create_app
from nao_fair.operator_gateway import CONTROL_PATH, WATCH_PATH
from operator_support import Refused, Window, refused_status, serving
from session_support import LiveRobot, lines, run, until


def client_for(tmp_path):
    return TestClient(create_app(db_path=tmp_path/'fair.sqlite',secrets_path=tmp_path/'secrets.json'))


def test_system_reports_local_readiness_without_revealing_secrets(tmp_path):
    with client_for(tmp_path) as client:
        client.put('/api/secrets/openai',json={'value':'private-test-secret'})
        result=client.get('/api/system')
        assert result.status_code==200
        body=result.json()
        assert body['api_version']>=2
        assert body['checks']['nao']['state']=='disconnected'
        assert body['checks']['openai']['state']=='ready'
        assert body['checks']['gladia']['state']=='missing'
        assert 'private-test-secret' not in result.text


def test_saved_scenario_keeps_prompt_selection_and_leaves_volume_out(tmp_path):
    with client_for(tmp_path) as client:
        applied=client.get('/api/config/applied').json()['applied']
        from nao_fair.models import LlmDraft
        body={key:applied[key] for key in LlmDraft.model_fields}
        body.update({'name':'Test','triggers':applied['triggers']})
        response=client.post('/api/scenarios',json=body)
        assert response.status_code==200
        scenario=response.json()
        assert scenario['personality_id']==applied['personality_id']
        assert scenario['system_prompt_id']==applied['system_prompt_id']
        assert 'volume' not in scenario
        client.patch('/api/robot/audio',json={'volume':62})
        assert client.get(f"/api/scenarios/{scenario['id']}").json()['personality_id']==applied['personality_id']


def test_referenced_content_requires_a_valid_replacement_and_updates_scenarios(tmp_path):
    with client_for(tmp_path) as client:
        original=client.get('/api/content',params={'kind':'system_prompt'}).json()[0]
        replacement=client.post('/api/content',json={'kind':'system_prompt','name':'Z Ersatz','markdown':'Hallo'}).json()
        from nao_fair.models import LlmDraft
        applied=client.get('/api/config/applied').json()['applied']
        scenario={key:applied[key] for key in LlmDraft.model_fields}
        scenario.update({'name':'Test','triggers':applied['triggers']})
        assert client.post('/api/scenarios',json=scenario).status_code==200
        refs=client.get(f"/api/content/{original['id']}/references")
        assert refs.status_code==200
        assert refs.json()['applied'] is True
        assert refs.json()['scenarios']
        assert client.delete(f"/api/content/{original['id']}").status_code==409
        # Running content stays protected, even with a replacement.
        assert client.delete(f"/api/content/{original['id']}",params={'replacement_id':replacement['id']}).status_code==409
        state=client.get('/api/config/applied').json()['applied']
        from nao_fair.models import LlmDraft
        draft={key:state[key] for key in LlmDraft.model_fields}
        draft['system_prompt_id']=replacement['id']
        assert client.post('/api/config/apply',json={'screen':'llm','draft':draft,'expected_revision':state['revision']}).status_code==200
        assert client.delete(f"/api/content/{original['id']}",params={'replacement_id':replacement['id']}).status_code==200
        assert all(item['system_prompt_id']!=original['id'] for item in client.get('/api/scenarios').json())


def test_interaction_apply_preserves_a_running_conversation(tmp_path, monkeypatch):
    from test_apply_stop_modes import held_speech, interactions_draft

    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot:
            await robot.connect()
            speech = held_speech(robot)
            speech["hold"] = asyncio.Event()
            await robot.runtime.send_message("Erzähl etwas.")
            await until(lambda: robot.runtime.conversation_state == "speaking")
            draft = interactions_draft(robot.runtime)
            draft["triggers"]["middle_head"]["tap"]["action"] = "stop_speech"
            await robot.runtime.apply("interactions", draft, robot.runtime.applied.revision)
            await asyncio.sleep(0.2)
            assert robot.runtime.conversation_state == "speaking" and speech["cancelled"] == 0
            speech["hold"].set()

    run(scenario)


def test_system_does_not_mark_a_disconnected_audio_stream_ready(tmp_path):
    from types import SimpleNamespace
    app=create_app(db_path=tmp_path/'fair.sqlite',secrets_path=tmp_path/'secrets.json')
    with TestClient(app) as client:
        runtime=app.state.runtime
        runtime.connection.state='connected'
        status={'state': 'connecting', 'detail': '', 'version': None, 'dropped_chunks': None}
        runtime._link=SimpleNamespace(bridge_status=lambda: dict(status))
        try:
            assert client.get('/api/system').json()['checks']['bridge']['state']=='waiting'
            status.update(state='ready', version='1.2.0', dropped_chunks=3)
            bridge=client.get('/api/system').json()['checks']['bridge']
            assert bridge['state']=='ready'
            assert 'Version 1.2.0' in bridge['detail'] and '3 verworfene' in bridge['detail']
        finally:
            runtime._link=None
            runtime.connection.state='disconnected'


# --- Roles and policy of the operator channel (vschroeter/Zuruf#493) ---------------------


def test_a_watcher_cannot_mutate_the_robot_session(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            await robot.connect()
            await robot.runtime.send_message("Hallo")
            await until(lambda: len(lines(robot)) == 2)
            history = robot.runtime._conversation.history()
            for path in (CONTROL_PATH, WATCH_PATH):
                watcher = await Window.join(port, "watch", path)
                for request_id, message in enumerate((
                    {"type": "text", "text": "Darf ich?"},
                    {"type": "say", "text": "Ich spreche."},
                    {"type": "start"},
                    {"type": "interrupt"},
                    {"type": "clear_history"},
                    {"type": "command", "name": "stop"},
                )):
                    await watcher.send({**message, "id": request_id})
                    answer = await watcher.read_until(lambda m: m["type"] == "error")
                    assert (answer["code"], answer["id"]) == ("not_allowed", request_id)
                await watcher.close()
            assert robot.runtime._conversation.history() == history
            assert robot.runtime.conversation_state == "idle" and len(lines(robot)) == 2
            # The watch-only route refuses a control hello.
            with pytest.raises(Refused) as refused:
                await Window.join(port, "control", WATCH_PATH)
            assert refused.value.message["code"] == "forbidden_role"

    run(scenario)


def test_the_robot_session_offers_no_device_attachment(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            await robot.connect()
            for path in (CONTROL_PATH, WATCH_PATH):
                with pytest.raises(Refused) as refused:
                    await Window.join(port, "device", path, name="kiosk")
                assert refused.value.message["code"] == "forbidden_role"
            # No Realtime endpoints on the robot session: E1's browser test has its own.
            for path in ("/v1/realtime", "/api/zuruf/realtime"):
                assert await refused_status(port, path) in (403, 404)
            assert robot.runtime._conversation is not None

    run(scenario)


def test_foreign_origins_and_hosts_are_refused(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            await robot.connect()
            for path in (CONTROL_PATH, WATCH_PATH):
                assert await refused_status(port, path, origin="http://evil.example") == 403
                assert await refused_status(port, path, origin="null") == 403
                # DNS rebinding: a foreign Host header while Fair listens on loopback.
                assert await refused_status(port, path, host_header="evil.example") == 403
            # The app's own origin and the Vite dev server on this machine are admitted.
            for origin in (f"http://127.0.0.1:{port}", "http://localhost:5173"):
                window = await Window.join(port, "control", origin=origin)
                await window.close()

    run(scenario)


def test_the_operator_channel_carries_no_keys(tmp_path, monkeypatch):
    async def scenario():
        async with LiveRobot(tmp_path, monkeypatch) as robot, serving(robot.app) as port:
            robot.runtime.secrets.put("openai", "private-test-secret")
            robot.runtime.secrets.put("gladia", "private-gladia-secret")
            await robot.connect()
            window = await Window.join(port, "control")
            seen = json.dumps(window.ready) + json.dumps(robot.drain())
            _queue, picture = robot.runtime.open_stream()
            seen += json.dumps(picture)
            assert "private-test-secret" not in seen and "private-gladia-secret" not in seen
            assert set(picture["zuruf_session"]) == {"id"}
            await window.close()

    run(scenario)
