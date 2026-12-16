"""The content captured at a language Apply is what the composed project says.

Library edits change nothing until the next language Apply, survive restarts, and a
robot Apply keeps the captured content (vschroeter/Zuruf#477, #485).
"""

from fastapi.testclient import TestClient
from zuruf import Credentials

from baseline_support import instruction_sections
from nao_fair.app import create_app
from nao_fair.models import LlmDraft, RobotDraft


def sections(runtime) -> list[str]:
    return instruction_sections(runtime.project("Milo"))


def test_content_edits_take_effect_only_after_llm_apply_and_survive_restart(tmp_path):
    options = {"db_path": tmp_path / "fair.sqlite", "secrets_path": tmp_path / "secrets.json"}
    app = create_app(**options)
    with TestClient(app) as client:
        runtime = app.state.runtime
        applied = client.get("/api/config/applied").json()["applied"]
        prompt_id = applied["system_prompt_id"]
        original = sections(runtime)
        original_project = runtime.project("Milo")
        original_markdown = client.get("/api/config/applied-content").json()["items"][prompt_id]
        response = client.put(f"/api/content/{prompt_id}", json={"name": "Test", "markdown": "Neuer Text für {robot_name}"})
        assert response.status_code == 200
        assert sections(runtime) == original
        assert runtime.project("Milo") == original_project
        assert client.get("/api/config/applied-content").json()["items"][prompt_id] == original_markdown

        robot = {key: applied[key] for key in RobotDraft.model_fields}
        result = client.post("/api/config/apply", json={"screen": "robot", "draft": robot, "expected_revision": applied["revision"]})
        assert result.status_code == 200
        assert sections(runtime) == original
        assert runtime.project("Milo") == original_project
        applied = result.json()["applied"]

    app = create_app(**options)
    with TestClient(app) as client:
        runtime = app.state.runtime
        assert sections(runtime) == original
        draft = {key: applied[key] for key in LlmDraft.model_fields}
        result = client.post("/api/config/apply", json={"screen": "llm", "draft": draft, "expected_revision": applied["revision"]})
        assert result.status_code == 200
        assert "Neuer Text für Milo" in sections(runtime)
        assert runtime.project("Milo").prompt.system_prompt == "Neuer Text für {assistant_name}"
        assert client.get("/api/config/applied-content").json()["items"][prompt_id] == "Neuer Text für {robot_name}"

    app = create_app(**options)
    with TestClient(app):
        assert "Neuer Text für Milo" in sections(app.state.runtime)
        assert app.state.runtime.project("Milo").prompt.system_prompt == "Neuer Text für {assistant_name}"


def test_scenario_keeps_the_content_id_and_apply_reads_the_latest_wording(tmp_path):
    app = create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
    with TestClient(app) as client:
        applied = client.get("/api/config/applied").json()["applied"]
        content = client.post("/api/content", json={"kind": "personality", "name": "Messe", "markdown": "Freundlich"}).json()
        scenario = {key: applied[key] for key in LlmDraft.model_fields}
        scenario.update({"name": "Messe", "description": "", "personality_id": content["id"], "triggers": applied["triggers"]})
        saved = client.post("/api/scenarios", json=scenario)
        assert saved.status_code == 200
        assert saved.json()["personality_id"] == content["id"]
        draft = {key: scenario[key] for key in LlmDraft.model_fields}
        applied_now = client.post("/api/config/apply", json={"screen": "llm", "draft": draft, "expected_revision": applied["revision"]})
        assert applied_now.status_code == 200
        runtime = app.state.runtime
        assert "Freundlich" in sections(runtime)
        client.put(f"/api/content/{content['id']}", json={"name": "Messe", "markdown": "Sachlich"})
        assert "Freundlich" in sections(runtime)
        assert saved.json()["personality_id"] == content["id"]
        again = client.post("/api/config/apply", json={"screen": "llm", "draft": draft, "expected_revision": applied_now.json()["applied"]["revision"]})
        assert again.status_code == 200
        assert "Sachlich" in sections(runtime)
        assert client.get("/api/robot/status").json()["state"] == "disconnected"


KEYS = Credentials({"OPENAI_API_KEY": "test-openai", "GLADIA_API_KEY": "test-gladia"})


def _apply_scenario(client, **changes):
    applied = client.get("/api/config/applied").json()["applied"]
    draft = {key: applied[key] for key in LlmDraft.model_fields}
    draft.update(changes)
    result = client.post("/api/config/apply", json={"screen": "llm", "draft": draft, "expected_revision": applied["revision"]})
    assert result.status_code == 200, result.text
    return result.json()["applied"]


def _content(client, kind, markdown):
    return client.post("/api/content", json={"kind": kind, "name": f"{kind} {len(markdown)}", "markdown": markdown}).json()["id"]


def test_the_applied_scenario_composes_one_checked_project(tmp_path):
    app = create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
    with TestClient(app) as client:
        runtime = app.state.runtime
        first = _content(client, "knowledge", "<!-- intern -->Halle 3 gehört {robot_name}.")
        second = _content(client, "knowledge", "Der Stand ist offen.")
        local = _content(client, "local_context", "Wir sind in Wildau.<!-- Notiz -->")
        _apply_scenario(
            client,
            knowledge_ids=[second, first],
            local_context_id=local,
            language="en",
            region="us-west",
            endpointing_seconds=0.25,
            max_utterance_seconds=20,
            audio_enhancer=False,
            llm_model="gpt-test",
            temperature=0.4,
            max_tokens=300,
            stt_vocabulary=[{"term": "Wildau", "enabled": True}, {"term": "Aus", "enabled": False}],
            tts_replacements=[{"source": "NAO", "replacement": "Nau", "enabled": True}],
        )
        robot = runtime.project("Milo")
        browser = runtime.project()

        assert robot.check(KEYS).ok
        robot.check(KEYS).raise_problems()
        assert browser.check(KEYS).ok
        documents = [(item.name, item.text, item.always) for item in robot.knowledge.entries()]
        assert documents == [
            ("knowledge-1", "Der Stand ist offen.", True),
            ("knowledge-2", "Halle 3 gehört {assistant_name}.", True),
            ("local-context", "Wir sind in Wildau.", True),
        ]
        assert [origin["origin"] for origin in robot.origins() if origin["kind"] == "document"] == ["overlay"] * 3
        assert robot.language == "en"
        assert robot.services.stt.provider == "gladia"
        assert robot.services.stt.options == {
            "region": "us-west", "endpointing_seconds": 0.25,
            "max_utterance_seconds": 20, "audio_enhancer": False,
        }
        assert robot.services.stt.vocabulary == ["Wildau"]
        assert robot.stt_settings.vocabulary == ["Wildau", "Milo"]
        llm = robot.services.llm
        assert (llm.provider, llm.wire_api, llm.model, llm.temperature, llm.max_tokens) == (
            "openai", "responses", "gpt-test", 0.4, 300,
        )
        session = robot.session
        assert (session.activation, session.turn_detection, session.follow_up, session.barge_in) == (
            "manual", "smart_turn", True, False,
        )
        assert session.wakeword is None
        assert session.commands.stop_clears_history
        assert session.feedback == type(session.feedback)()
        assert (session.listen_seconds, session.follow_up_delay_seconds,
                session.history_reset_seconds, session.response_timeout_seconds) == (3.5, 0.3, 30.0, 20.0)
        assert [setting.kind for setting in robot.providers.values()] == ["clock"]

        # Device-specific: the robot's name and its pronunciation; the content is shared.
        assert robot.assistant_names == ("Milo", "NAO", "Nau", "Now")
        assert browser.assistant_names == ("NAO", "Nau", "Now")
        assert robot.services.tts.replacements == browser.services.tts.replacements == {}
        assert robot.replaced({**robot.model_dump(), "assistant": browser.assistant.model_dump()}) == browser


def test_optional_parts_and_a_disabled_model(tmp_path):
    app = create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
    with TestClient(app) as client:
        runtime = app.state.runtime
        robot = runtime.project("NAO")
        assert robot.knowledge.documents == []
        assert robot.assistant.aliases == ["Nau", "Now"]
        applied = client.get("/api/config/applied").json()["applied"]
        draft = {key: applied[key] for key in RobotDraft.model_fields}
        draft["llm_enabled"] = False
        result = client.post("/api/config/apply", json={"screen": "robot", "draft": draft, "expected_revision": applied["revision"]})
        assert result.status_code == 200
        project = runtime.project("NAO")
        assert project.services.llm.provider == "none"
        assert project.check(Credentials({"GLADIA_API_KEY": "test-gladia"})).ok
        assert project.prompt.personality.startswith('Du bist ein NAO-Roboter namens "{assistant_name}"')
