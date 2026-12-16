"""A4: one settings contract (catalog ranges) for validation, scenarios, Apply and the UI.

The ranges follow Zuruf 4ce121b5: listen_seconds >0..60, follow_up_delay_seconds 0..2,
Gladia region eu-west/us-west, endpointing_seconds 0.01..10, max_utterance_seconds integer 5..60.
No robot is connected in any test.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nao_fair import catalog
from nao_fair.app import create_app
from nao_fair.models import Applied, LlmDraft, RobotDraft

ROBOT_KEYS = tuple(RobotDraft.model_fields)


def _robot(applied: dict, **changes) -> dict:
    draft = {key: applied[key] for key in ROBOT_KEYS}
    draft.update(changes)
    return draft


def _llm(applied: dict, **changes) -> dict:
    draft = {key: applied[key] for key in LlmDraft.model_fields}
    draft.update(changes)
    return draft


@pytest.fixture
def client(tmp_path):
    app = create_app(db_path=tmp_path / "fair.sqlite", secrets_path=tmp_path / "secrets.json")
    with TestClient(app) as test_client:
        yield test_client


def _applied(client) -> dict:
    return client.get("/api/config/applied").json()["applied"]


def _apply(client, screen: str, draft: dict, revision: int):
    return client.post(
        "/api/config/apply",
        json={"screen": screen, "draft": draft, "expected_revision": revision},
    )


def _scenario_body(applied: dict, name: str, **changes) -> dict:
    body = _llm(applied, **changes)
    body.update(
        name=name,
        description="",
        triggers=applied["triggers"],
        dialogs=[],
        active_dialog_id=None,
        autostart_enabled=True,
    )
    return body


def test_capabilities_share_the_catalog(client):
    body = client.get("/api/robot/capabilities").json()
    assert body["timing_ranges"] == catalog.TIMING_RANGES
    assert body["gladia_regions"] == ["eu-west", "us-west"]
    assert body["language_pattern"] == catalog.LANGUAGE_PATTERN


@pytest.mark.parametrize(
    ("screen", "key", "value"),
    [
        ("robot", "listening_timeout_secs", 0.1),
        ("robot", "listening_timeout_secs", 60),
        ("robot", "unmute_delay_secs", 0),
        ("robot", "unmute_delay_secs", 2),
        ("llm", "gladia_endpointing", 0.01),
        ("llm", "gladia_endpointing", 10),
        ("llm", "gladia_max_utterance_secs", 5),
        ("llm", "gladia_max_utterance_secs", 60),
        ("llm", "gladia_region", "us-west"),
        ("llm", "gladia_language", "en"),
    ],
)
def test_boundary_values_are_accepted(client, screen, key, value):
    applied = _applied(client)
    draft = _robot(applied, **{key: value}) if screen == "robot" else _llm(applied, **{key: value})
    response = _apply(client, screen, draft, applied["revision"])
    assert response.status_code == 200, response.text
    assert response.json()["applied"][key] == value


@pytest.mark.parametrize(
    ("screen", "key", "value", "needle"),
    [
        ("robot", "listening_timeout_secs", 0, "0.1 to 60"),
        ("robot", "listening_timeout_secs", 60.5, "0.1 to 60"),
        ("robot", "unmute_delay_secs", 2.1, "0 to 2"),
        ("robot", "unmute_delay_secs", -0.1, "0 to 2"),
        ("robot", "unmute_delay_secs", "0.3", "number"),
        ("robot", "tts_language", "de-DE", "language code"),
        ("llm", "gladia_endpointing", 0, "0.01 to 10"),
        ("llm", "gladia_endpointing", 10.5, "0.01 to 10"),
        ("llm", "gladia_max_utterance_secs", 4, "5 to 60"),
        ("llm", "gladia_max_utterance_secs", 61, "5 to 60"),
        ("llm", "gladia_max_utterance_secs", 10.5, "whole number"),
        ("llm", "gladia_max_utterance_secs", 10.0, "whole number"),
        ("llm", "gladia_max_utterance_secs", True, "number"),
        ("llm", "gladia_region", "eu", "eu-west, us-west"),
        ("llm", "gladia_region", "", "eu-west, us-west"),
        ("llm", "gladia_language", "DE", "language code"),
        ("llm", "gladia_language", "deu", "language code"),
    ],
)
def test_out_of_range_apply_names_the_field_and_changes_nothing(client, screen, key, value, needle):
    applied = _applied(client)
    draft = _robot(applied, **{key: value}) if screen == "robot" else _llm(applied, **{key: value})
    response = _apply(client, screen, draft, applied["revision"])
    assert response.status_code == 422
    assert key in response.text
    assert needle in response.text
    assert _applied(client) == applied


def test_invalid_apply_keeps_the_previous_session(client):
    runtime = client.app.state.runtime
    applied = _applied(client)
    snapshot = runtime.prompt_snapshot
    state = runtime.conversation_state
    bad = _llm(applied, gladia_max_utterance_secs=12.5, llm_model="other")
    assert _apply(client, "llm", bad, applied["revision"]).status_code == 422
    assert runtime.applied.llm_model == applied["llm_model"]
    assert runtime.prompt_snapshot == snapshot
    assert runtime.conversation_state == state
    assert runtime.store.load_runtime()[0].model_dump(mode="json") == applied


def test_scenario_save_rejects_invalid_settings_without_storing(client):
    applied = _applied(client)
    response = client.post("/api/scenarios", json=_scenario_body(applied, "Kaputt", gladia_region="eu"))
    assert response.status_code == 422
    assert "gladia_region" in response.text
    assert client.get("/api/scenarios").json() == []


def test_new_scenario_round_trips_through_store_and_apply(client):
    applied = _applied(client)
    body = _scenario_body(
        applied,
        "Englisch",
        gladia_region="us-west",
        gladia_endpointing=0.25,
        gladia_max_utterance_secs=20,
        gladia_language="en",
    )
    created = client.post("/api/scenarios", json=body)
    assert created.status_code == 200, created.text
    stored = client.get(f"/api/scenarios/{created.json()['id']}").json()
    for key in ("gladia_region", "gladia_endpointing", "gladia_max_utterance_secs", "gladia_language"):
        assert stored[key] == body[key]
    response = _apply(client, "llm", _llm(stored), applied["revision"])
    assert response.status_code == 200
    assert response.json()["applied"]["gladia_max_utterance_secs"] == 20


def test_fresh_store_applied_validates_and_round_trips(client):
    applied = _applied(client)
    assert Applied.model_validate(applied).model_dump(mode="json") == applied
    for name, spec in catalog.TIMING_RANGES.items():
        assert spec["min"] <= applied[name] <= spec["max"], name
    assert applied["gladia_region"] in catalog.GLADIA_REGIONS
    assert isinstance(applied["gladia_max_utterance_secs"], int)
    assert _apply(client, "robot", _robot(applied), applied["revision"]).status_code == 200


def test_seed_does_not_import_the_booth():
    source = Path(__file__).resolve().parents[1] / "nao_fair" / "seed.py"
    imported = [
        node.module or ""
        for node in ast.walk(ast.parse(source.read_text()))
        if isinstance(node, ast.ImportFrom)
    ]
    assert not [name for name in imported if name.startswith("nao_fair.booth")]


def test_errors_never_echo_values(client):
    applied = _applied(client)
    response = _apply(client, "llm", _llm(applied, gladia_region="sk-secret-value"), applied["revision"])
    assert response.status_code == 422
    assert "sk-secret-value" not in response.text
