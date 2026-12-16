"""The Zuruf project of a conversation, composed from the applied snapshot.

One path for the robot and the browser test: the packaged base ``zuruf.toml``, a
``ProjectOverlay`` built from ``Applied`` and the content captured at its Apply, and
``Credentials`` from the operator secrets. ``prompt_sections`` still feeds the old booth
pipeline until it is removed (vschroeter/Zuruf#500).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from zuruf import Credentials, ProjectOverlay, ZurufProject

from nao_fair.models import Applied
from nao_fair.secrets import ENV_NAMES, SecretStore
from nao_fair.store import Store

BASE_PROJECT = Path(__file__).with_name("zuruf.toml")
"""The packaged base project; the overlay carries everything the operator applies."""

DEFAULT_ROBOT_NAME = "NAO"
"""The assistant's name without a connected robot, e.g. in the browser test."""

NAME_ALIASES = ("NAO", "Nau", "Now")
"""Spellings speech recognition produces for the robot. They match the name in voice
commands ("Nau stopp") and never rewrite a transcript (vschroeter/Zuruf#271)."""

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_ROBOT_NAME = "{robot_name}"
_ASSISTANT_NAME = "{assistant_name}"


def strip_comments(text: str) -> str:
    return _COMMENT.sub("", text)


def prompt_sections(store: Store, applied: Applied, robot_name: str) -> list[str]:
    """Personality, system prompt, knowledge, then local context.

    ``{robot_name}`` is filled here. The booth injector appends the clock.
    """
    name = robot_name.strip() or "NAO"

    def fill(markdown: str) -> str:
        return strip_comments(markdown).replace("{robot_name}", name).strip()

    personality = _markdown(store, applied.personality_id, "personality")
    system = _markdown(store, applied.system_prompt_id, "system_prompt")
    local = _markdown(store, applied.local_context_id, "local_context") if applied.local_context_id else ""
    sections = [fill(personality), fill(system)]
    for knowledge_id in applied.knowledge_ids:
        sections.append(fill(_markdown(store, knowledge_id, "knowledge")))
    sections.append(fill(local))
    return [section for section in sections if section]


def enabled_replacements(applied: Applied) -> list[tuple[str, str]]:
    return [
        (item.source, item.replacement)
        for item in applied.tts_replacements
        if item.enabled and item.source and item.replacement
    ]


def enabled_vocabulary(applied: Applied) -> list[str]:
    return [item.term for item in applied.stt_vocabulary if item.enabled and item.term.strip()]


def _markdown(store: Store, item_id: str, kind: str) -> str:
    item = store.get_content(item_id)
    if item is None or item["kind"] != kind:
        raise ValueError(f"missing {kind}")
    return str(item["markdown"])


def base_project() -> ZurufProject:
    """The packaged ``zuruf.toml`` every conversation starts from."""
    return ZurufProject.load(BASE_PROJECT)


def compose_project(
    applied: Applied, content: Mapping[str, str], robot_name: str | None = None
) -> ZurufProject:
    """The conversation's project: the base with the applied overlay.

    ``content`` is the Markdown captured at the last LLM Apply (``Runtime.applied_content``),
    so library edits change nothing until the next Apply. ``robot_name`` is the connected
    robot's name; without one (the browser test) the assistant is called NAO.
    """
    return base_project().with_overlay(applied_overlay(applied, content, robot_name))


def applied_overlay(
    applied: Applied, content: Mapping[str, str], robot_name: str | None = None
) -> ProjectOverlay:
    """What the operator applied, as Zuruf settings over the base project.

    Personality, system prompt, the selected knowledge in its order and the optional
    local context keep their captured text without HTML comments; ``{robot_name}``
    becomes Zuruf's ``{assistant_name}``, which Zuruf fills with ``[assistant] name``.
    So both devices share identical content and differ only in the name. All selected
    material is always part of the instruction (vschroeter/Zuruf#477). Hardware
    settings (volume, speech speed, TTS language, posture, microphone) and the NAO's
    pronunciation rules stay with Fair; see ``pronunciation``.
    """
    name = (robot_name or "").strip() or DEFAULT_ROBOT_NAME
    prompt = {
        field: text
        for field, item_id in (
            ("personality", applied.personality_id),
            ("system_prompt", applied.system_prompt_id),
        )
        if (text := _captured(content, item_id))
    }
    selected = [(f"knowledge-{index}", item_id) for index, item_id in enumerate(applied.knowledge_ids, 1)]
    if applied.local_context_id is not None:
        selected.append(("local-context", applied.local_context_id))
    documents = [
        {"name": document, "text": text, "always": True}
        for document, item_id in selected
        if (text := _captured(content, item_id))
    ]
    settings: dict[str, Any] = {
        "language": applied.language,
        "assistant": {
            "name": name,
            "aliases": [alias for alias in NAME_ALIASES if alias.casefold() != name.casefold()],
        },
        "knowledge": {"documents": documents},
        "services": {"stt": _stt(applied), "llm": _llm(applied)},
        "session": {
            "listen_seconds": applied.listen_seconds,
            "follow_up_delay_seconds": applied.follow_up_delay_seconds,
            "history_reset_seconds": applied.history_reset_seconds,
            "response_timeout_seconds": applied.response_timeout_seconds,
            "delivery_seconds_per_character": delivery_seconds_per_character(applied),
        },
    }
    if prompt:
        settings["prompt"] = prompt
    return ProjectOverlay(label="NAO Fair applied scenario", **settings)


CHARACTER_SECONDS = 0.1
"""The delivery budget per answer character at 100 % speech speed (vschroeter/Zuruf#490).

The NAO reads about 12-15 characters a second at 100 % (to be measured on the robot);
0.1 s leaves a margin on top of Zuruf's fixed 30 s, so a long answer the robot speaks
slowly is not cut by ``delivery_timeout``."""


def delivery_seconds_per_character(applied: Applied) -> float:
    """``[session] delivery_seconds_per_character`` for the applied speech speed."""
    return min(1.0, round(CHARACTER_SECONDS * 100 / max(applied.speech_speed, 1), 4))


def pronunciation(applied: Applied) -> dict[str, str]:
    """The NAO's enabled pronunciation rules, for the robot's own speech only."""
    return dict(enabled_replacements(applied))


def project_credentials(secrets: SecretStore) -> Credentials:
    """The cloud keys of a session: an operator secret wins over the environment.

    Only these keys, never an overlay; ``from_env`` registers them for Zuruf's log mask.
    """
    values = {ENV_NAMES[slot]: value for slot in ENV_NAMES if (value := secrets.value(slot))}
    return Credentials.from_env(values)


def _stt(applied: Applied) -> dict[str, Any]:
    return {
        "provider": "gladia",
        "vocabulary": enabled_vocabulary(applied),
        "options": {
            "region": applied.region,
            "endpointing_seconds": applied.endpointing_seconds,
            "max_utterance_seconds": applied.max_utterance_seconds,
            "audio_enhancer": applied.audio_enhancer,
        },
    }


def _llm(applied: Applied) -> dict[str, Any]:
    if not applied.llm_enabled:
        return {"provider": "none"}
    llm: dict[str, Any] = {"provider": "openai", "api": "responses", "model": applied.llm_model}
    if applied.max_tokens is not None:
        llm["max_tokens"] = applied.max_tokens
    if applied.temperature is not None:
        llm["temperature"] = applied.temperature
    return llm


def _captured(content: Mapping[str, str], item_id: str) -> str:
    if item_id not in content:
        raise ValueError(f"applied content {item_id} is missing")
    return strip_comments(content[item_id]).replace(_ROBOT_NAME, _ASSISTANT_NAME).strip()
