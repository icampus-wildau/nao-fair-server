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
    assert body["speech_speed_range"] == {"min": 50, "max": 400, "step": 1}
    assert body["gladia_regions"] == ["eu-west", "us-west"]
    assert body["language_pattern"] == catalog.LANGUAGE_PATTERN


def test_settings_carry_zurufs_names():
    names = set(Applied.model_fields)
    assert {"listen_seconds", "follow_up_delay_seconds", "history_reset_seconds",
            "response_timeout_seconds", "region", "endpointing_seconds",
            "max_utterance_seconds", "audio_enhancer", "language"} <= names
    assert not [name for name in names if name.startswith("gladia_") or name.endswith("_secs")]


@pytest.mark.parametrize("model", ["robot", "audio"])
def test_speech_speed_has_one_range(client, model):
    applied = _applied(client)
    for value, accepted in ((50, True), (400, True), (49, False), (401, False)):
        if model == "audio":
            response = client.patch("/api/robot/audio", json={"speech_speed": value})
        else:
            response = _apply(client, "robot", _robot(applied, speech_speed=value), applied["revision"])
        assert (response.status_code == 200) is accepted, (value, response.text)
        applied = _applied(client)


@pytest.mark.parametrize(
    ("screen", "key", "value"),
    [
        ("robot", "listen_seconds", 0.1),
        ("robot", "listen_seconds", 60),
        ("robot", "follow_up_delay_seconds", 0),
        ("robot", "follow_up_delay_seconds", 2),
        ("llm", "endpointing_seconds", 0.01),
        ("llm", "endpointing_seconds", 10),
        ("llm", "max_utterance_seconds", 5),
        ("llm", "max_utterance_seconds", 60),
        ("llm", "region", "us-west"),
        ("llm", "language", "en"),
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
        ("robot", "listen_seconds", 0, "0.1 to 60"),
        ("robot", "listen_seconds", 60.5, "0.1 to 60"),
        ("robot", "follow_up_delay_seconds", 2.1, "0 to 2"),
        ("robot", "follow_up_delay_seconds", -0.1, "0 to 2"),
        ("robot", "follow_up_delay_seconds", "0.3", "number"),
        ("robot", "tts_language", "de-DE", "language code"),
        ("llm", "endpointing_seconds", 0, "0.01 to 10"),
        ("llm", "endpointing_seconds", 10.5, "0.01 to 10"),
        ("llm", "max_utterance_seconds", 4, "5 to 60"),
        ("llm", "max_utterance_seconds", 61, "5 to 60"),
        ("llm", "max_utterance_seconds", 10.5, "whole number"),
        ("llm", "max_utterance_seconds", 10.0, "whole number"),
        ("llm", "max_utterance_seconds", True, "number"),
        ("llm", "region", "eu", "eu-west, us-west"),
        ("llm", "region", "", "eu-west, us-west"),
        ("llm", "language", "DE", "language code"),
        ("llm", "language", "deu", "language code"),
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
    bad = _llm(applied, max_utterance_seconds=12.5, llm_model="other")
    assert _apply(client, "llm", bad, applied["revision"]).status_code == 422
    assert runtime.applied.llm_model == applied["llm_model"]
    assert runtime.prompt_snapshot == snapshot
    assert runtime.conversation_state == state
    assert runtime.store.load_runtime()[0].model_dump(mode="json") == applied


def test_scenario_save_rejects_invalid_settings_without_storing(client):
    applied = _applied(client)
    response = client.post("/api/scenarios", json=_scenario_body(applied, "Kaputt", region="eu"))
    assert response.status_code == 422
    assert "region" in response.text
    assert client.get("/api/scenarios").json() == []


def test_new_scenario_round_trips_through_store_and_apply(client):
    applied = _applied(client)
    body = _scenario_body(
        applied,
        "Englisch",
        region="us-west",
        endpointing_seconds=0.25,
        max_utterance_seconds=20,
        language="en",
    )
    created = client.post("/api/scenarios", json=body)
    assert created.status_code == 200, created.text
    stored = client.get(f"/api/scenarios/{created.json()['id']}").json()
    for key in ("region", "endpointing_seconds", "max_utterance_seconds", "language"):
        assert stored[key] == body[key]
    response = _apply(client, "llm", _llm(stored), applied["revision"])
    assert response.status_code == 200
    assert response.json()["applied"]["max_utterance_seconds"] == 20


def test_fresh_store_applied_validates_and_round_trips(client):
    applied = _applied(client)
    assert Applied.model_validate(applied).model_dump(mode="json") == applied
    for name, spec in catalog.TIMING_RANGES.items():
        assert spec["min"] <= applied[name] <= spec["max"], name
    assert applied["region"] in catalog.GLADIA_REGIONS
    assert isinstance(applied["max_utterance_seconds"], int)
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
    response = _apply(client, "llm", _llm(applied, region="sk-secret-value"), applied["revision"])
    assert response.status_code == 422
    assert "sk-secret-value" not in response.text
