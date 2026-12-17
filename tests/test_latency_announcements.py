"""Latency and announcement settings on the curated screens (vschroeter/Zuruf#632).

Each field reaches the composed project; empty keeps Zuruf's default; a database or a
scenario from before loads with today's behaviour; the advanced settings still win.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from nao_fair.app import create_app
from nao_fair.compose import compose_project, zuruf_defaults
from nao_fair.models import Applied, LlmDraft, RobotDraft

NEW_FIELDS = (
    "reasoning_effort",
    "prompt_warmup",
    "history_turns",
    "answer_timeout_seconds",
    "follow_up",
    "holding_phrases_enabled",
    "holding_late_seconds",
    "feedback",
    "feedback_cooldown_seconds",
    "voice_commands",
    "phrases",
)


@pytest.fixture
def client(tmp_path):
    app = create_app(
        db_path=tmp_path / "fair.sqlite",
        secrets_path=tmp_path / "secrets.json",
        serve_frontend=False,
    )
    with TestClient(app) as test_client:
        yield test_client


def _applied(client) -> dict:
    return client.get("/api/config/applied").json()["applied"]


def _apply(client, screen: str, **changes):
    applied = _applied(client)
    model = RobotDraft if screen == "robot" else LlmDraft
    draft = {key: applied[key] for key in model.model_fields} | changes
    return client.post(
        "/api/config/apply",
        json={
            "screen": screen,
            "draft": draft,
            "expected_revision": applied["revision"],
        },
    )


def _project(client, settings: dict | None = None):
    runtime = client.app.state.runtime
    applied = runtime.applied
    if settings is not None:
        applied = applied.model_copy(update={"zuruf_settings": settings})
    return compose_project(applied, runtime.applied_content)


def test_a_fresh_store_keeps_todays_behaviour(client):
    project = _project(client)
    assert project.services.llm.reasoning_effort is None
    assert project.session.follow_up is True
    assert project.session.holding_phrases is None
    assert project.session.commands.enabled == ["stop"]
    assert project.session.commands.stop_clears_history is True
    feedback = project.session.feedback
    assert (feedback.timeout, feedback.cooldown_seconds) == (True, 10.0)
    assert project.phrases_for("de").timeout == "Das hat leider zu lange gedauert."
    assert project.data(defaults=True)["answer"]["prompt_warmup"] == "off"


def test_reasoning_effort_reaches_the_model_and_leaves_with_the_model_off(client):
    assert _apply(client, "llm", reasoning_effort="low").status_code == 200
    assert _project(client).services.llm.reasoning_effort == "low"
    assert _apply(client, "robot", llm_enabled=False).status_code == 200
    assert _project(client).services.llm.provider == "none"


def test_an_unknown_reasoning_effort_is_refused(client):
    response = _apply(client, "llm", reasoning_effort="extreme")
    assert response.status_code == 422


def test_answer_settings_reach_the_answer_table(client):
    response = _apply(
        client, "llm", prompt_warmup=True, history_turns=6, answer_timeout_seconds=12.5
    )
    assert response.status_code == 200
    answer = _project(client).data(defaults=True)["answer"]
    assert answer["prompt_warmup"] == "on_activation"
    assert answer["history_turns"] == 6
    assert answer["timeout_seconds"] == 12.5


@pytest.mark.parametrize(
    ("field", "value"),
    [("history_turns", -1), ("history_turns", 1.5), ("answer_timeout_seconds", 0)],
)
def test_answer_numbers_outside_the_catalog_are_refused(client, field, value):
    assert _apply(client, "llm", **{field: value}).status_code == 422


def test_follow_up_can_be_switched_off(client):
    assert _apply(client, "robot", follow_up=False).status_code == 200
    assert _project(client).session.follow_up is False


def test_holding_phrases_follow_the_delay_with_the_operators_phrases(client):
    response = _apply(
        client,
        "robot",
        holding_phrases_enabled=True,
        holding_late_seconds=1.2,
        phrases={"holding_phrases": [" Moment, ich überlege. ", ""]},
    )
    assert response.status_code == 200
    assert response.json()["applied"]["phrases"] == {
        "holding_phrases": ["Moment, ich überlege."]
    }
    holding = _project(client).session.holding_phrases
    assert (holding.mode, holding.late_seconds, holding.prewarm) == (
        "delay",
        1.2,
        False,
    )
    assert _project(client).phrases_for("de").holding_phrases == (
        "Moment, ich überlege.",
    )


def test_holding_phrases_without_a_delay_use_zurufs(client):
    assert _apply(client, "robot", holding_phrases_enabled=True).status_code == 200
    holding = _project(client).session.holding_phrases
    assert holding.late_seconds == zuruf_defaults()["holding_late_seconds"]
    assert _project(client).phrases_for("de").holding_phrases == (
        "Moment.",
        "Einen Moment.",
        "Moment, bitte.",
    )


def test_feedback_switches_cooldown_and_texts(client):
    response = _apply(
        client,
        "robot",
        feedback={"timeout": False, "connection_lost": True},
        feedback_cooldown_seconds=0,
        phrases={"not_understood": "Wie bitte?", "timeout": ""},
    )
    assert response.status_code == 200
    project = _project(client)
    assert project.session.feedback.timeout is False
    assert project.session.feedback.listen_failed is True
    assert project.session.feedback.cooldown_seconds == 0
    phrases = project.phrases_for("de")
    assert phrases.not_understood == "Wie bitte?"
    assert phrases.timeout == "Das hat leider zu lange gedauert."  # empty: Zuruf's


def test_an_unknown_feedback_class_or_phrase_is_refused(client):
    assert _apply(client, "robot", feedback={"no_such_class": False}).status_code == 422
    assert _apply(client, "robot", phrases={"echo": "x"}).status_code == 422
    assert _apply(client, "robot", phrases={"timeout": ["x"]}).status_code == 422


def test_voice_commands_add_to_stop_with_their_phrases(client):
    response = _apply(
        client,
        "robot",
        voice_commands=["start_over", "repeat", "repeat"],
        phrases={"repeat": ["nochmal bitte"], "stop": ["{name} aufhören"]},
    )
    assert response.status_code == 200
    assert response.json()["applied"]["voice_commands"] == ["repeat", "start_over"]
    project = _project(client)
    assert project.session.commands.enabled == ["stop", "repeat", "start_over"]
    assert project.session.commands.stop_clears_history is True
    assert project.phrases_for("de").repeat == ("nochmal bitte",)
    assert project.phrases_for("de").stop == ("{name} aufhören",)


def test_a_phrase_zuruf_refuses_fails_the_apply_and_changes_nothing(client):
    revision = _applied(client)["revision"]
    response = _apply(client, "robot", phrases={"stop": ["{robot} halt"]})
    assert response.status_code == 422
    assert _applied(client)["revision"] == revision


def test_the_advanced_settings_still_win_over_the_new_fields(client):
    assert (
        _apply(
            client,
            "robot",
            follow_up=False,
            feedback={"timeout": False},
            phrases={"timeout": "Zu langsam."},
        ).status_code
        == 200
    )
    assert (
        _apply(client, "llm", reasoning_effort="low", history_turns=4).status_code
        == 200
    )
    project = _project(
        client,
        {
            "session": {"follow_up": True, "feedback": {"timeout": True}},
            "phrases": {"de": {"timeout": "Das dauerte zu lange."}},
            "services": {"llm": {"reasoning_effort": "high"}},
            "answer": {"history_turns": 10},
        },
    )
    assert project.session.follow_up is True
    assert project.session.feedback.timeout is True
    assert project.phrases_for("de").timeout == "Das dauerte zu lange."
    assert project.services.llm.reasoning_effort == "high"
    assert project.data(defaults=True)["answer"]["history_turns"] == 10


def test_a_database_from_before_loads_with_todays_behaviour(tmp_path):
    options = {
        "db_path": tmp_path / "fair.sqlite",
        "secrets_path": tmp_path / "secrets.json",
    }
    with TestClient(create_app(**options, serve_frontend=False)) as client:
        applied = _applied(client)
        scenario = {key: applied[key] for key in LlmDraft.model_fields}
        scenario.update(
            {"name": "Alt", "description": "", "triggers": applied["triggers"]}
        )
        assert client.post("/api/scenarios", json=scenario).status_code == 200
    connection = sqlite3.connect(tmp_path / "fair.sqlite")
    old = {key: value for key, value in applied.items() if key not in NEW_FIELDS}
    connection.execute(
        "UPDATE meta SET value = ? WHERE key = 'applied'", (json.dumps(old),)
    )
    rows = connection.execute("SELECT id, document FROM scenarios").fetchall()
    for row_id, document in rows:
        stripped = {
            key: value
            for key, value in json.loads(document).items()
            if key not in NEW_FIELDS
        }
        connection.execute(
            "UPDATE scenarios SET document = ? WHERE id = ?",
            (json.dumps(stripped), row_id),
        )
    connection.commit()
    connection.close()
    with TestClient(create_app(**options, serve_frontend=False)) as client:
        loaded = _applied(client)
        assert loaded == applied
        defaults = Applied.model_fields
        for name in NEW_FIELDS:
            assert loaded[name] == defaults[name].get_default(
                call_default_factory=True
            ), name
        listed = [
            item
            for item in client.get("/api/scenarios").json()
            if item["name"] == "Alt"
        ]
        assert listed[0]["reasoning_effort"] is None
        assert listed[0]["prompt_warmup"] is False
        assert _apply(client, "robot").status_code == 200


def test_the_defaults_endpoint_names_zurufs_values(client):
    defaults = client.get("/api/config/zuruf-defaults").json()
    assert defaults["history_turns"] == 40
    assert defaults["holding_late_seconds"] == 0.7
    assert defaults["feedback"]["timeout"] is True
    assert defaults["phrases"]["timeout"] == "Das hat leider zu lange gedauert."
    assert defaults["phrases"]["holding_phrases"] == [
        "Moment.",
        "Einen Moment.",
        "Moment, bitte.",
    ]
    assert "stop" in defaults["phrases"] and "start_over" in defaults["phrases"]


def test_capabilities_list_the_choices(client):
    caps = client.get("/api/robot/capabilities").json()
    assert caps["reasoning_efforts"] == ["none", "low", "medium", "high"]
    assert "timeout" in caps["feedback_classes"]
    assert caps["voice_commands"] == ["repeat", "start_over"]
