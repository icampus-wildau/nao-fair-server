import sqlite3

from fastapi.testclient import TestClient
from zuruf import Credentials

from baseline_support import instruction_sections
from nao_fair.app import create_app
from nao_fair.models import LlmDraft


def sections(runtime) -> list[str]:
    return instruction_sections(runtime.project("Milo"))


def test_first_start_uses_generic_defaults_and_empty_optional_content(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text("invalid TOML, must not be read")
    monkeypatch.setenv("NAO_FAIR_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("NAO_FAIR_PROMPTS", str(tmp_path / "missing-prompts"))
    app = create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
    runtime = app.state.runtime
    try:
        applied = runtime.applied
        assert applied.volume == 50
        assert applied.speech_speed == 80
        assert applied.tts_language == "de"
        assert applied.posture == "Sit"
        assert applied.knowledge_ids == []
        assert applied.local_context_id is None
        assert applied.tts_replacements == []
        assert applied.stt_vocabulary == []
        assert applied.dialogs == []
        assert applied.active_dialog_id is None
        assert runtime.store.list_scenarios() == []
        assert {item["kind"] for item in runtime.store.list_content()} == {"system_prompt", "personality"}
        assert len(runtime.store.list_content()) == 2
        assert all(binding.action is None for trigger in applied.triggers.values()
                   for binding in (trigger.tap, trigger.double_tap, trigger.long_press))
        composed = sections(runtime)
        assert len(composed) == 2
        assert "Milo" in composed[0]
        assert "{robot_name}" not in "\n".join(composed)
        assert all(runtime.applied_content.values())
        project = runtime.project("Milo")
        keys = Credentials({"OPENAI_API_KEY": "test-openai", "GLADIA_API_KEY": "test-gladia"})
        report = project.check(keys)
        assert report.ok, [finding.message for finding in report.findings]
        assert project.knowledge.documents == []
        assert project.prompt.personality is not None and project.prompt.system_prompt is not None
        assert project.language == applied.language == "de"
    finally:
        runtime.store.close()


def test_empty_context_can_be_applied_and_saved_in_a_scenario(tmp_path):
    app = create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
    with TestClient(app) as client:
        applied = client.get("/api/config/applied").json()["applied"]
        draft = {key: applied[key] for key in LlmDraft.model_fields}
        context = client.post("/api/content", json={
            "kind": "local_context", "name": "Messe", "markdown": "Teststand",
        }).json()
        draft["local_context_id"] = context["id"]
        selected = client.post("/api/config/apply", json={
            "screen": "llm", "draft": draft, "expected_revision": applied["revision"],
        })
        assert selected.status_code == 200
        assert "Teststand" in sections(app.state.runtime)
        draft["local_context_id"] = None
        cleared = client.post("/api/config/apply", json={
            "screen": "llm", "draft": draft,
            "expected_revision": selected.json()["applied"]["revision"],
        })
        assert cleared.status_code == 200
        assert "Teststand" not in sections(app.state.runtime)
        assert context["id"] not in client.get("/api/config/applied-content").json()["items"]
        saved = client.post("/api/scenarios", json={
            **draft, "name": "Ohne Kontext", "triggers": applied["triggers"],
        })
        assert saved.status_code == 200
        assert saved.json()["local_context_id"] is None
        invalid = {**draft, "local_context_id": "missing"}
        assert client.post("/api/scenarios", json={
            **invalid, "name": "Ungültig", "triggers": applied["triggers"],
        }).status_code == 422


def test_restart_preserves_existing_content_settings_and_scenarios(tmp_path):
    options = {"db_path": tmp_path / "fair.sqlite", "secrets_path": tmp_path / "secrets.json"}
    app = create_app(**options)
    runtime = app.state.runtime
    with TestClient(app) as client:
        applied = runtime.applied.model_dump(mode="json")
        context = client.post("/api/content", json={
            "kind": "local_context", "name": "Vorhandener Ort", "markdown": "Unser Stand",
        }).json()
        prompt_id = applied["system_prompt_id"]
        client.put(f"/api/content/{prompt_id}", json={"name": "Eigener Prompt", "markdown": "Eigene Regeln"})
        draft = {key: applied[key] for key in LlmDraft.model_fields}
        draft["local_context_id"] = context["id"]
        assert client.post("/api/config/apply", json={
            "screen": "llm", "draft": draft, "expected_revision": applied["revision"],
        }).status_code == 200
        assert client.patch("/api/robot/audio", json={"volume": 37}).status_code == 200
        assert client.post("/api/scenarios", json={
            **draft, "name": "Vorhandenes Szenario", "triggers": applied["triggers"],
        }).status_code == 200
        before = runtime.applied.model_dump(mode="json")
        content = runtime.store.list_content()
        scenarios = runtime.store.list_scenarios()

    restarted = create_app(**options).state.runtime
    try:
        assert restarted.applied.model_dump(mode="json") == before
        assert restarted.store.list_content() == content
        assert restarted.store.list_scenarios() == scenarios
        assert "Eigene Regeln" in sections(restarted)
        assert "Unser Stand" in sections(restarted)
    finally:
        restarted.store.close()


def _rows(path) -> dict[str, list[tuple]]:
    with sqlite3.connect(path) as conn:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {table: sorted(conn.execute(f"SELECT * FROM {table}").fetchall()) for table in tables}


def test_an_existing_database_is_started_without_being_rewritten(tmp_path):
    """No migration (vschroeter/Zuruf#500): starting reads the database, it writes nothing.

    Keys and tables of earlier versions (the prompt snapshot, setups) stay as they are.
    """
    options = {"db_path": tmp_path / "fair.sqlite", "secrets_path": tmp_path / "secrets.json"}
    with TestClient(create_app(**options)):
        pass
    with sqlite3.connect(options["db_path"]) as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES('prompt_snapshot', '[\"alt\"]')")
        conn.execute("CREATE TABLE setups (id TEXT PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO setups VALUES('s1', 'Alt')")
    before = _rows(options["db_path"])

    app = create_app(**options)
    with TestClient(app) as client:
        assert client.get("/api/config/applied").json().keys() == {"applied"}
        assert client.get("/api/system").json()["api_version"] == 3
    assert _rows(options["db_path"]) == before


def test_a_fresh_database_has_only_the_current_tables(tmp_path):
    with TestClient(create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")):
        pass
    rows = _rows(tmp_path / "fair.sqlite")
    assert set(rows) == {"meta", "content_items", "scenarios"}
    assert {key for key, _ in rows["meta"]} == {"applied", "applied_content", "seed_complete"}
