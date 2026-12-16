"""Migration baseline: staff and visitor workflows on the current stack.

Each test names its owner in the migration epic (vschroeter/Zuruf#62) and says
whether the migration keeps the assertion or replaces it. The map is in
docs/migration-baseline.md. These are deterministic simulations on temporary
SQLite with the fake robot driver. They are not physical-NAO or live-cloud
evidence and they do not pin the old pipeline internals.

Fate tags: RETAINED stays true after the migration; REPLACED is the current
behavior that a named ticket changes on purpose.
"""

from __future__ import annotations

from baseline_support import (
    DIALOG,
    LOCAL_CONTEXT,
    ROBOT_ADDRESS,
    ScriptedRobot,
    record_events,
)


def _types(events: list[dict]) -> list[str]:
    return [event["type"] for event in events]


# --- Scenario content -------------------------------------------------------


def test_baseline_applied_scenario_composes_in_order(baseline):
    """B1 / A4. RETAINED: personality, system prompt, knowledge in order, then local context."""
    sections = baseline.runtime.sections_for(baseline.runtime.applied, "Milo")
    assert len(sections) == 6
    assert sections[2:5] == [
        "Telematik und Informatik werden in Wildau angeboten.",
        "Der Campus liegt am Bahnhof Wildau.",
        "Es gibt ein Robotiklabor mit NAO-Robotern.",
    ]
    assert sections[5] == LOCAL_CONTEXT
    applied = baseline.applied()
    assert [item["term"] for item in applied["stt_vocabulary"]] == ["Telematik", "Wildau"]
    assert [item["enabled"] for item in applied["tts_replacements"]] == [True, False]


def test_baseline_local_context_is_optional(baseline):
    """B1 / A4. RETAINED: a scenario without local context applies and composes."""
    revision = baseline.applied()["revision"]
    response = baseline.apply("llm", baseline.llm_draft(local_context_id=None), revision)
    assert response.status_code == 200
    sections = baseline.runtime.sections_for(baseline.runtime.applied, "Milo")
    assert len(sections) == 5
    assert LOCAL_CONTEXT not in sections


def test_baseline_library_edit_leaves_the_applied_scenario_alone(baseline):
    """B1. RETAINED: library edits do not change the applied snapshot until the next Apply."""
    before = baseline.runtime.sections_for(baseline.runtime.applied, "Milo")
    item = baseline.knowledge_ids[0]
    assert baseline.client.put(f"/api/content/{item}", json={"name": "Studiengänge", "markdown": "Neu."}).status_code == 200
    assert baseline.runtime.sections_for(baseline.runtime.applied, "Milo") == before
    assert baseline.apply("llm", baseline.llm_draft()).status_code == 200
    assert "Neu." in baseline.runtime.sections_for(baseline.runtime.applied, "Milo")


def test_baseline_second_draft_loads_without_applying(baseline):
    """B1 / D3. RETAINED: a stored second scenario is data until Apply."""
    revision = baseline.applied()["revision"]
    stored = baseline.client.get(f"/api/scenarios/{baseline.ids['scenario_second']}").json()
    assert stored["local_context_id"] is None
    assert stored["knowledge_ids"] == baseline.knowledge_ids[:1]
    assert baseline.applied()["revision"] == revision
    assert baseline.applied()["local_context_id"] == baseline.ids["local_context"]
    assert {item["name"] for item in baseline.client.get("/api/scenarios").json()} >= {"Messe Tag 1", "Messe Tag 2"}


def test_baseline_disabled_binding_keeps_its_action(baseline):
    """A4 / C2. RETAINED: a disabled gesture keeps its action; empty bindings do nothing."""
    triggers = baseline.applied()["triggers"]
    assert triggers["left_hand"]["tap"]["enabled"] is False
    assert triggers["left_hand"]["tap"]["action"] == "speak"
    assert triggers["right_hand"]["tap"]["action"] == "dialog_next"
    assert triggers["middle_head"]["tap"]["action"] is None


def test_baseline_dialog_keeps_planning_lines_unspoken(baseline):
    """B3 / C5. RETAINED: one active dialog; human planning lines are saved but skipped."""
    applied = baseline.applied()
    assert applied["active_dialog_id"] == DIALOG["id"]
    assert [line["speaker"] for line in applied["dialogs"][0]["lines"]] == ["human", "nao", "nao"]
    baseline.connect()
    assert baseline.client.post("/api/interactions/dialog-test", json={"action": "dialog_next"}).status_code == 200


def test_baseline_no_real_keys_in_the_fixture(baseline):
    """A1. RETAINED: no environment key is used; the system report shows missing slots."""
    checks = baseline.client.get("/api/system").json()["checks"]
    assert checks["openai"]["state"] == "missing"
    assert checks["gladia"]["state"] == "missing"


# --- Apply, stale revision, clean and dirty windows --------------------------


def test_baseline_stale_revision_is_rejected_and_changes_nothing(baseline):
    """B3 / D3. RETAINED: Apply with an old expected_revision returns 409."""
    stale = baseline.applied()["revision"]
    assert baseline.apply("interactions", {
        "triggers": baseline.applied()["triggers"],
        "dialogs": baseline.applied()["dialogs"],
        "active_dialog_id": None,
        "autostart_enabled": True,
    }, stale).status_code == 200
    now = baseline.applied()
    assert now["revision"] == stale + 1
    rejected = baseline.apply("llm", baseline.llm_draft(knowledge_ids=[]), stale)
    assert rejected.status_code == 409
    assert baseline.applied() == now


def test_baseline_every_window_receives_the_new_applied_state(baseline):
    """D1 / D3. RETAINED idea, REPLACED transport: all windows see config.applied.

    The event carries the full applied state today. D1 narrows the application hub; a
    window with a dirty draft keeps it and a clean one follows (frontend baseline).
    """
    events = record_events(baseline)
    revision = baseline.applied()["revision"]
    assert baseline.apply("llm", baseline.llm_draft(knowledge_ids=[]), revision).status_code == 200
    applied_events = [event for event in events if event["type"] == "config.applied"]
    assert len(applied_events) == 1
    assert applied_events[0]["applied"]["revision"] == revision + 1
    assert applied_events[0]["applied"]["knowledge_ids"] == []


def test_baseline_picture_after_reconnect_replaces_state(baseline):
    """D2. REPLACED: the picture carries applied state, transcript and connection.

    D2 renders the transcript from the gateway snapshot; the picture stays the
    way a rejoining window learns the applied configuration.
    """
    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    with baseline.client.websocket_connect("/api/events") as ws:
        picture = ws.receive_json()
    assert picture["type"] == "picture"
    assert picture["connection"]["state"] == "connected"
    assert picture["conversation_state"] == "speaking"
    assert [line["speaker"] for line in picture["transcript"]] == ["visitor", "nao"]
    assert picture["applied"]["revision"] == baseline.applied()["revision"]


# --- Apply and the visible transcript ----------------------------------------


def test_baseline_interactions_apply_keeps_conversation_and_transcript(baseline):
    """B3. RETAINED: interaction edits keep the conversation, state and visible lines."""
    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    applied = baseline.applied()
    triggers = applied["triggers"]
    triggers["middle_head"]["tap"]["action"] = "stop_speech"
    draft = {"triggers": triggers, "dialogs": applied["dialogs"], "active_dialog_id": applied["active_dialog_id"], "autostart_enabled": True}
    assert baseline.apply("interactions", draft, applied["revision"]).status_code == 200
    status = baseline.client.get("/api/robot/status").json()
    assert status["conversation_state"] == "speaking"
    assert len(baseline.runtime.transcript) == 2


def test_baseline_llm_apply_returns_to_idle_and_keeps_the_transcript_today(baseline):
    """B3 / D2. REPLACED. Deliberate change (#478): Apply of robot or language clears the
    visible transcript. Today the lines stay; the migration inverts the transcript assertion
    and keeps the return to idle.
    """
    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    events = record_events(baseline)
    assert baseline.apply("llm", baseline.llm_draft(knowledge_ids=[])).status_code == 200
    assert baseline.client.get("/api/robot/status").json()["conversation_state"] == "idle"
    assert "conversation.state_changed" in _types(events)
    # CURRENT behavior, replaced by B3/D2: the transcript survives.
    assert len(baseline.runtime.transcript) == 2
    assert "transcript.replaced" not in _types(events)


def test_baseline_robot_apply_returns_to_idle_and_keeps_the_transcript_today(baseline):
    """B3 / D2. REPLACED. Same deliberate change as the language Apply, for the robot screen."""
    from nao_fair.models import RobotDraft

    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    applied = baseline.applied()
    draft = {key: applied[key] for key in RobotDraft.model_fields}
    draft["volume"] = 55
    assert baseline.apply("robot", draft, applied["revision"]).status_code == 200
    assert baseline.client.get("/api/robot/status").json()["conversation_state"] == "idle"
    assert len(baseline.runtime.transcript) == 2  # CURRENT; B3/D2 clears it


def test_baseline_audio_sliders_keep_the_conversation(baseline):
    """B3. RETAINED: volume and speed keep the conversation and transcript."""
    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    assert baseline.client.patch("/api/robot/audio", json={"volume": 41}).status_code == 200
    assert baseline.client.get("/api/robot/status").json()["conversation_state"] == "speaking"
    assert len(baseline.runtime.transcript) == 2


# --- Interruption and disconnect ---------------------------------------------


def test_baseline_normal_stop_keeps_the_transcript(baseline):
    """B3 / C3. RETAINED: a normal stop ends the turn without clearing visible lines."""
    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    assert baseline.client.post("/api/conversation/stop").status_code == 200
    assert baseline.client.get("/api/robot/status").json()["conversation_state"] == "idle"
    assert len(baseline.runtime.transcript) == 2


def test_baseline_stop_and_clear_interrupts_and_clears(baseline):
    """B3 / C3. RETAINED: stop-and-clear (spoken stop, button) clears history and lines."""
    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    events = record_events(baseline)
    assert baseline.client.post("/api/conversation/stop-and-clear").status_code == 200
    assert baseline.runtime.transcript == []
    assert baseline.client.get("/api/robot/status").json()["conversation_state"] == "idle"
    assert "transcript.replaced" in _types(events)


def test_baseline_dialog_reset_keeps_the_conversation(baseline):
    """C5. RETAINED: dialog reset interrupts dialog speech but keeps conversation and lines."""
    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    assert baseline.client.post("/api/interactions/dialog-test", json={"action": "dialog_reset", "phrase": ""}).status_code == 200
    assert len(baseline.runtime.transcript) == 2


def test_baseline_disconnect_clears_lines_and_keeps_configuration(baseline):
    """B2 / F3. RETAINED: disconnect returns to idle, clears lines, keeps applied scenario."""
    baseline.connect()
    ScriptedRobot(baseline.driver).play()
    before = baseline.applied()
    events = record_events(baseline)
    baseline.driver.end_connection()
    assert baseline.runtime.connection.state == "disconnected"
    assert baseline.runtime.connection.address == ROBOT_ADDRESS
    assert baseline.runtime.transcript == []
    assert baseline.runtime.conversation_state == "idle"
    assert baseline.applied() == before
    assert "connection.changed" in _types(events)


def test_baseline_events_after_disconnect_are_refused(baseline):
    """B2 / F3. RETAINED: a late robot event cannot revive a conversation after disconnect."""
    import pytest

    baseline.connect()
    baseline.driver.end_connection()
    with pytest.raises(RuntimeError):
        baseline.driver.set_conversation_state("speaking")
    with pytest.raises(RuntimeError):
        baseline.driver.append_transcript("visitor", "zu spät")
    assert baseline.runtime.transcript == []


def test_baseline_hardware_commands_need_a_robot(baseline):
    """C1 / C2. RETAINED: without a robot, hardware commands return 409."""
    assert baseline.client.post("/api/speech/speak", json={"text": "Hallo"}).status_code == 409
    assert baseline.client.post("/api/conversation/stop-and-clear").status_code == 409
    assert baseline.client.post("/api/conversation/stop").status_code == 409


def test_baseline_refused_connection_keeps_the_failure(baseline):
    """C1. RETAINED: a failed attach keeps the address and the failure, never a name."""
    baseline.driver.refuse = "connection refused"
    response = baseline.client.post("/api/robot/connect", json={"address": ROBOT_ADDRESS})
    assert response.json() == {
        "state": "disconnected",
        "address": ROBOT_ADDRESS,
        "name": None,
        "failure": "connection refused",
    }


def test_baseline_fake_events_arrive_in_order(baseline):
    """A1. RETAINED: the scripted robot source produces the ordered four-state report."""
    baseline.connect()
    events = record_events(baseline)
    ScriptedRobot(baseline.driver).play(
        (("state", "listening"), ("line", "visitor", "Hallo"), ("state", "thinking"),
         ("line", "nao", "Guten Tag"), ("state", "speaking"), ("press", "front_head"), ("state", "idle"))
    )
    assert _types(events) == [
        "conversation.state_changed",
        "transcript.message",
        "conversation.state_changed",
        "transcript.message",
        "conversation.state_changed",
        "sensor.pressed",
        "conversation.state_changed",
    ]
    sequences = [event["sequence"] for event in events]
    assert sequences == sorted(sequences)
