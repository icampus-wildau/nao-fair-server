"""Synthetic scenario and fake event sources for the migration baseline.

Everything here is invented: no visitor content, no real keys, no operator
data. The server runs on a temporary SQLite file and the deterministic
``TestDriver`` stands in for NAOqi and the microphone bridge. This is a
simulation. It says nothing about a physical NAO or the live cloud services.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from zuruf import ZurufProject

from nao_fair.app import create_app
from nao_fair.models import LlmDraft
from nao_fair.test_driver import TestDriver
from nao_fair.test_server import play_turn, wait_until

ROBOT_ADDRESS = "192.0.2.10"
ROBOT_NAME = "Milo"


def instruction_sections(project: ZurufProject) -> list[str]:
    """The composed instruction in its order: personality, system prompt, then every
    always-included document (knowledge, local context), the name filled in."""
    prompt = project.prompt
    texts = [prompt.personality, prompt.system_prompt]
    texts += [entry.text for entry in project.knowledge.entries()]
    return [text.replace("{assistant_name}", project.assistant_name) for text in texts if text]

KNOWLEDGE = {
    "Studiengänge": "Telematik und Informatik werden in Wildau angeboten.",
    "Campus": "Der Campus liegt am Bahnhof Wildau.",
    "Labore": "Es gibt ein Robotiklabor mit NAO-Robotern.",
}
LOCAL_CONTEXT = "Heute ist der Stand im Foyer, Halle 2."
TTS_RULES = [
    {"source": "NAO", "replacement": "Nau", "enabled": True},
    {"source": "TH", "replacement": "Technische Hochschule", "enabled": False},
]
VOCABULARY = [
    {"term": "Telematik", "enabled": True},
    {"term": "Wildau", "enabled": False},
]
DIALOG = {
    "id": "tour",
    "name": "Rundgang",
    "wrap": False,
    "idle_reset_secs": None,
    "lines": [
        {"id": "plan", "speaker": "human", "text": "Frage nach dem Studium", "delivery": "plain"},
        {"id": "hello", "speaker": "nao", "text": "Willkommen am Stand.", "delivery": "plain"},
        {"id": "wave", "speaker": "nao", "text": "Schön, dass du da bist.", "delivery": "motion", "motion": "wave_right"},
    ],
}


@dataclass
class Baseline:
    """The booted app, its fake robot and the ids of the synthetic content."""

    app: FastAPI
    client: TestClient
    driver: TestDriver
    ids: dict[str, str] = field(default_factory=dict)
    knowledge_ids: list[str] = field(default_factory=list)

    @property
    def runtime(self):
        return self.app.state.runtime

    def applied(self) -> dict:
        return self.client.get("/api/config/applied").json()["applied"]

    def connect(self) -> None:
        response = self.client.post("/api/robot/connect", json={"address": ROBOT_ADDRESS})
        assert response.status_code == 200
        assert response.json()["state"] == "connected"

    def apply(self, screen: str, draft: dict, revision: int | None = None):
        if revision is None:
            revision = self.applied()["revision"]
        return self.client.post(
            "/api/config/apply",
            json={"screen": screen, "draft": draft, "expected_revision": revision},
        )

    def llm_draft(self, **changes) -> dict:
        applied = self.applied()
        draft = {key: applied[key] for key in LlmDraft.model_fields}
        draft.update(changes)
        return draft

    def scenario_body(self, name: str, **changes) -> dict:
        applied = self.applied()
        body = self.llm_draft()
        body.update(
            name=name,
            description="",
            triggers=applied["triggers"],
            dialogs=applied["dialogs"],
            active_dialog_id=applied["active_dialog_id"],
            autostart_enabled=applied["autostart_enabled"],
        )
        body.update(changes)
        return body


def _content(client: TestClient, kind: str, name: str, markdown: str) -> str:
    response = client.post("/api/content", json={"kind": kind, "name": name, "markdown": markdown})
    assert response.status_code == 200
    return response.json()["id"]


def build_baseline(tmp_path: Path) -> Baseline:
    """Create the app on a temporary store. Call ``client.__enter__`` via ``start``.

    The robot runs a real Zuruf session with fake services (``TestDriver(session=True)``,
    vschroeter/Zuruf#494), so the visible lines are the session's history.
    """
    driver = TestDriver(name=ROBOT_NAME, session=True)
    assert driver.services is not None
    app = create_app(
        driver=driver,
        db_path=tmp_path / "baseline.sqlite",
        secrets_path=tmp_path / "secrets.json",
        open_session=driver.services.open,
        prepare_project=driver.services.prepare,
    )
    return Baseline(app=app, client=TestClient(app), driver=driver)


def seed(baseline: Baseline) -> Baseline:
    """Content for the first draft: three knowledge items, optional context, rules, vocabulary,
    one dialog, a disabled binding. Applied, then a second draft is stored as a scenario."""
    client = baseline.client
    for name, markdown in KNOWLEDGE.items():
        baseline.knowledge_ids.append(_content(client, "knowledge", name, markdown))
    baseline.ids["local_context"] = _content(client, "local_context", "Stand", LOCAL_CONTEXT)
    baseline.ids["personality_b"] = _content(client, "personality", "Sachlich", "Sachlich und kurz.")

    applied = baseline.applied()
    llm = baseline.llm_draft(
        knowledge_ids=list(baseline.knowledge_ids),
        local_context_id=baseline.ids["local_context"],
        tts_replacements=TTS_RULES,
        stt_vocabulary=VOCABULARY,
    )
    assert baseline.apply("llm", llm, applied["revision"]).status_code == 200

    applied = baseline.applied()
    triggers = applied["triggers"]
    triggers["right_hand"]["tap"].update(action="dialog_next")
    # A binding with an action that is switched off keeps the action.
    triggers["left_hand"]["tap"].update(action="speak", phrase="Hallo zusammen", enabled=False)
    triggers["front_head"]["tap"].update(action="toggle_conversation")
    interactions = {
        "triggers": triggers,
        "dialogs": [DIALOG],
        "active_dialog_id": DIALOG["id"],
        "autostart_enabled": True,
    }
    assert baseline.apply("interactions", interactions, applied["revision"]).status_code == 200

    first = client.post("/api/scenarios", json=baseline.scenario_body("Messe Tag 1"))
    assert first.status_code == 200
    baseline.ids["scenario_first"] = first.json()["id"]
    # Second draft: another personality, no local context, one knowledge item.
    second = client.post(
        "/api/scenarios",
        json=baseline.scenario_body(
            "Messe Tag 2",
            personality_id=baseline.ids["personality_b"],
            local_context_id=None,
            knowledge_ids=baseline.knowledge_ids[:1],
        ),
    )
    assert second.status_code == 200
    baseline.ids["scenario_second"] = second.json()["id"]
    return baseline


def record_events(baseline: Baseline) -> list[dict]:
    """Collect every event the hub publishes, in order, without a socket.

    Wrapping ``emit`` keeps the test deterministic: nothing blocks on a
    WebSocket read and nothing depends on timing.
    """
    events: list[dict] = []
    hub = baseline.runtime.hub
    original = hub.emit

    def emit(event_type, **payload):
        event = original(event_type, **payload)
        events.append(event)
        return event

    hub.emit = emit
    return events


class ScriptedRobot:
    """Plays a fixed visitor/robot exchange as a turn of the robot's session, and presses.

    A ``turn`` is a typed visitor turn answered with exactly the given text (the test
    server's driver turn); it returns once the turn is in the session's history.
    """

    EXCHANGE = (("turn", "Welche Studiengänge gibt es?", "Wir bieten Telematik an."),)

    def __init__(self, baseline: Baseline) -> None:
        self.baseline = baseline

    def _on_loop(self, coro) -> None:
        runtime = self.baseline.runtime
        asyncio.run_coroutine_threadsafe(coro, runtime._loop).result(timeout=20)

    def play(self, steps=EXCHANGE) -> None:
        runtime = self.baseline.runtime
        driver = self.baseline.driver
        self._on_loop(wait_until(lambda: runtime._conversation is not None, "the session"))
        for step in steps:
            if step[0] == "turn":
                self._on_loop(play_turn(runtime, driver, {"visitor": step[1], "nao": step[2]}))
            elif step[0] == "press":
                driver.press(step[1])
            else:
                raise ValueError(step[0])
