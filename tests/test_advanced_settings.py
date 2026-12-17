"""Advanced Zuruf settings: a free-form overlay over the curated screens (vschroeter/Zuruf#624).

Allowlist, composition after the curated overlay (the advanced value wins, a provider
switch leaves the curated block out), the check before Apply and the schema the form
reads. No keys: the cloud key variables are removed, so key findings are warnings.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from nao_fair import advanced
from nao_fair.app import create_app
from nao_fair.compose import compose_project
from nao_fair.models import Applied, RobotDraft

HOLDING = {
    "phrases": {"de": {"holding_phrases": ["Moment, ich überlege."]}},
    "session": {"holding_phrases": {"mode": "delay"}},
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "GLADIA_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPGRAM_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    app = create_app(
        db_path=tmp_path / "fair.sqlite",
        secrets_path=tmp_path / "secrets.json",
        serve_frontend=False,
    )
    with TestClient(app) as test_client:
        yield test_client


def _applied(client) -> dict:
    return client.get("/api/config/applied").json()["applied"]


def _apply(client, settings: dict, revision: int | None = None):
    if revision is None:
        revision = _applied(client)["revision"]
    return client.post(
        "/api/config/apply",
        json={
            "screen": "advanced",
            "draft": {"zuruf_settings": settings},
            "expected_revision": revision,
        },
    )


def _check(client, settings: dict) -> dict:
    response = client.post(
        "/api/config/advanced/check", json={"zuruf_settings": settings}
    )
    assert response.status_code == 200
    return response.json()


def _runtime(client):
    return client.app.state.runtime


@pytest.mark.parametrize(
    ("settings", "path"),
    [
        ({"audio": {"input_device": "x"}}, "audio"),
        ({"prompt": {"system_prompt": "x"}}, "prompt"),
        ({"providers": {}}, "providers"),
        ({"language": "en"}, "language"),
        ({"knowledge": {}}, "knowledge"),
        ({"assistant": {"name": "x"}}, "assistant"),
        ({"plugins": ["x"]}, "plugins"),
        ({"services": {"tts": {"provider": "openai"}}}, "services.tts"),
        ({"session": {"activation": "vad"}}, "session.activation"),
        ({"session": {"commands": {"enabled": []}}}, "session.commands"),
        ({"session": {"recordings_directory": "/tmp"}}, "session.recordings_directory"),
    ],
)
def test_a_path_fair_owns_is_a_finding_and_apply_refuses_it(client, settings, path):
    report = _check(client, settings)
    assert not report["ok"]
    assert [
        item["path"] for item in report["findings"] if item["severity"] == "error"
    ] == [path]
    revision = _applied(client)["revision"]
    response = _apply(client, settings, revision)
    assert response.status_code == 422
    assert path in response.json()["error"]
    assert _applied(client)["revision"] == revision
    assert _applied(client)["zuruf_settings"] == {}


def test_allowed_settings_check_clean_and_apply(client):
    report = _check(client, HOLDING)
    assert report["ok"], report
    assert report["effective"]["phrases"]["de"]["holding_phrases"] == [
        "Moment, ich überlege."
    ]
    response = _apply(client, HOLDING)
    assert response.status_code == 200
    assert response.json()["applied"]["zuruf_settings"] == HOLDING
    project = _runtime(client).project()
    assert project.phrases_for("de").holding_phrases == ("Moment, ich überlege.",)
    assert project.session.holding_phrases.mode == "delay"


def test_an_unknown_or_wrong_setting_is_a_finding(client):
    for settings in (
        {"session": {"no_such_setting": 1}},
        {"answer": {"history_turns": -1}},
        {"session": "x"},
    ):
        report = _check(client, settings)
        assert not report["ok"], settings
        assert _apply(client, settings).status_code == 422


def test_keys_never_enter_the_overlay(client):
    report = _check(
        client, {"services": {"llm": {"options": {"api_key": "not-a-real-key"}}}}
    )
    assert not report["ok"]
    assert all("not-a-real-key" not in item["message"] for item in report["findings"])
    assert not _check(client, {"services": {"llm": {"options": {"seed": "sk-abc"}}}})[
        "ok"
    ]
    assert _check(client, {"services": {"llm": {"secret_env": "MY_LLM_KEY"}}})["ok"]
    assert not _check(
        client, {"services": {"llm": {"options": {"access_token": "x"}}}}
    )["ok"]
    assert _check(client, {"services": {"llm": {"max_tokens": 300}}})["ok"]


def test_a_missing_key_is_a_warning_not_an_error(client):
    # With the LLM off, the curated project needs no OpenAI key; the advanced STT does.
    applied = _applied(client)
    robot = {key: applied[key] for key in RobotDraft.model_fields} | {
        "llm_enabled": False
    }
    response = client.post(
        "/api/config/apply",
        json={
            "screen": "robot",
            "draft": robot,
            "expected_revision": applied["revision"],
        },
    )
    assert response.status_code == 200
    report = _check(client, {"services": {"stt": {"provider": "openai"}}})
    keys = [item for item in report["findings"] if "OPENAI_API_KEY" in item["message"]]
    assert keys and all(item["severity"] == "warning" for item in keys)
    assert report["ok"]


def test_advanced_wins_over_the_curated_value(client):
    settings = {
        "services": {"llm": {"model": "gpt-other", "temperature": 0.3}},
        "session": {"listen_seconds": 7.5},
    }
    assert _apply(client, settings).status_code == 200
    project = _runtime(client).project()
    assert project.services.llm.provider == "openai"
    assert project.services.llm.model == "gpt-other"
    assert project.services.llm.temperature == 0.3
    assert project.session.listen_seconds == 7.5
    # The curated screens keep their own values; only the composed project changes.
    assert _applied(client)["listen_seconds"] != 7.5


def test_another_stt_provider_leaves_the_gladia_block_out_and_keeps_the_vocabulary(
    client,
):
    applied = Applied.model_validate(
        _applied(client) | {"stt_vocabulary": [{"term": "Telematik", "enabled": True}]}
    )
    content = _runtime(client).applied_content
    project = compose_project(
        applied,
        content,
        advanced={
            "services": {"stt": {"provider": "openai", "model": "gpt-4o-transcribe"}}
        },
    )
    assert project.services.stt.provider == "openai"
    assert project.services.stt.options == {}
    assert project.services.stt.model == "gpt-4o-transcribe"
    assert project.services.stt.vocabulary == ["Telematik"]
    same = compose_project(
        applied,
        content,
        advanced={"services": {"stt": {"options": {"region": "us-west"}}}},
    )
    assert same.services.stt.provider == "gladia"
    assert same.services.stt.options["region"] == "us-west"
    assert same.services.stt.options["audio_enhancer"] == applied.audio_enhancer


def test_another_llm_provider_leaves_the_curated_model_out(client):
    applied = Applied.model_validate(_applied(client))
    project = compose_project(
        applied,
        _runtime(client).applied_content,
        advanced={
            "services": {
                "llm": {
                    "provider": "openai-compatible",
                    "model": "qwen3:8b",
                    "base_url": "http://127.0.0.1:11434/v1",
                }
            }
        },
    )
    assert project.services.llm.provider == "openai-compatible"
    assert project.services.llm.model == "qwen3:8b"
    assert project.services.llm.api is None


def test_the_llm_switch_wins_over_an_advanced_llm(client):
    applied = Applied.model_validate(_applied(client)).model_copy(
        update={"llm_enabled": False}
    )
    project = compose_project(
        applied,
        _runtime(client).applied_content,
        advanced={"services": {"llm": {"provider": "openai-compatible", "model": "m"}}},
    )
    assert project.services.llm.provider == "none"


def test_apply_checks_the_revision(client):
    revision = _applied(client)["revision"]
    assert _apply(client, HOLDING, revision).status_code == 200
    assert _apply(client, {}, revision).status_code == 409
    assert _apply(client, {}).status_code == 200
    assert _applied(client)["zuruf_settings"] == {}


def test_a_curated_apply_keeps_the_advanced_settings(client):
    assert _apply(client, HOLDING).status_code == 200
    applied = _applied(client)
    robot = {key: applied[key] for key in RobotDraft.model_fields} | {
        "listen_seconds": 5.0
    }
    response = client.post(
        "/api/config/apply",
        json={
            "screen": "robot",
            "draft": robot,
            "expected_revision": applied["revision"],
        },
    )
    assert response.status_code == 200
    assert response.json()["applied"]["zuruf_settings"] == HOLDING


def test_the_view_serves_the_allowed_schema_and_values(client):
    assert _apply(client, {"answer": {"history_turns": 12}}).status_code == 200
    view = client.get("/api/config/advanced").json()
    schema = view["schema"]
    assert set(schema["properties"]) == set(advanced.ALLOWED_TOP)
    assert "$ref" not in str(schema)
    session = schema["properties"]["session"]["properties"]
    assert "listen_seconds" in session and session["listen_seconds"]["description"]
    assert not set(advanced.SESSION_EXCLUDED) & set(session)
    assert set(schema["properties"]["services"]["properties"]) == {"stt", "llm"}
    assert "de" in schema["properties"]["phrases"]["properties"]
    assert view["settings"] == {"answer": {"history_turns": 12}}
    assert view["base"]["answer"]["history_turns"] == 40
    assert view["effective"]["answer"]["history_turns"] == 12
    assert view["base"]["services"]["stt"]["provider"] == "gladia"
    assert view["base"]["phrases"]["de"]["holding_phrases"]
    assert "tts" not in view["base"]["services"]


def test_the_advanced_settings_reach_the_open_session(baseline):
    prepared = []
    original = baseline.runtime._prepare_project

    def record(project):
        prepared.append(project)
        return original(project)

    baseline.runtime._prepare_project = record
    baseline.connect()
    response = baseline.apply("advanced", {"zuruf_settings": HOLDING})
    assert response.status_code == 200, response.text
    assert prepared[-1].phrases_for("de").holding_phrases == ("Moment, ich überlege.",)


def test_stored_settings_that_no_longer_compose_still_show_the_page(client):
    # As after a Zuruf update that renamed a setting: the page and its check still answer.
    runtime = _runtime(client)
    runtime.applied = runtime.applied.model_copy(
        update={"zuruf_settings": {"session": {"renamed": 1}}}
    )
    view = client.get("/api/config/advanced").json()
    assert view["effective"] is None
    assert view["settings"] == {"session": {"renamed": 1}}
    assert not _check(client, view["settings"])["ok"]
    assert _check(client, {})["ok"]
