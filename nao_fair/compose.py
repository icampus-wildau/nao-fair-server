"""The Zuruf project of a conversation, composed from the applied snapshot.

One path for the robot and the browser test: the packaged base ``zuruf.toml``, a
``ProjectOverlay`` built from ``Applied`` and the content captured at its Apply, and
``Credentials`` from the operator secrets. It is the only place the applied content
becomes an instruction (vschroeter/Zuruf#485, #500).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from zuruf import Credentials, ProjectOverlay, ZurufProject

from nao_fair.advanced import overlay as advanced_overlay
from nao_fair.catalog import FEEDBACK_CLASSES, PHRASE_KEYS
from nao_fair.models import Applied
from nao_fair.secrets import ENV_NAMES, SecretStore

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


def enabled_replacements(applied: Applied) -> list[tuple[str, str]]:
    return [
        (item.source, item.replacement)
        for item in applied.tts_replacements
        if item.enabled and item.source and item.replacement
    ]


def enabled_vocabulary(applied: Applied) -> list[str]:
    return [item.term for item in applied.stt_vocabulary if item.enabled and item.term.strip()]


def base_project() -> ZurufProject:
    """The packaged ``zuruf.toml`` every conversation starts from."""
    return ZurufProject.load(BASE_PROJECT)


def compose_project(
    applied: Applied,
    content: Mapping[str, str],
    robot_name: str | None = None,
    *,
    advanced: Mapping[str, Any] | None = None,
) -> ZurufProject:
    """The conversation's project: the base, the applied overlay, then the advanced one.

    ``content`` is the Markdown captured at the last LLM Apply (``Runtime.applied_content``),
    so library edits change nothing until the next Apply. ``robot_name`` is the connected
    robot's name; without one (the browser test) the assistant is called NAO.
    ``advanced`` replaces ``applied.zuruf_settings``, e.g. to check a draft before Apply.
    The advanced settings win over the curated ones (vschroeter/Zuruf#624).
    """
    settings = dict(applied.zuruf_settings if advanced is None else advanced)
    project = base_project().with_overlay(applied_overlay(applied, content, robot_name, advanced=settings))
    extra = effective_advanced(applied, settings)
    return project.with_overlay(advanced_overlay(extra)) if extra else project


def effective_advanced(applied: Applied, settings: Mapping[str, Any]) -> dict[str, Any]:
    """The advanced settings that take effect: with the LLM switched off, its table is ignored.

    The robot screen's LLM switch stays the operator's one way to turn answers off.
    """
    result = dict(settings)
    services = result.get("services")
    if not applied.llm_enabled and isinstance(services, Mapping) and "llm" in services:
        services = {key: value for key, value in services.items() if key != "llm"}
        if services:
            result["services"] = services
        else:
            del result["services"]
    return result


def switched_provider(settings: Mapping[str, Any], service: str, curated: str) -> str | None:
    """The provider the advanced settings choose for ``service`` instead of ``curated``."""
    services = settings.get("services")
    table = services.get(service) if isinstance(services, Mapping) else None
    provider = table.get("provider") if isinstance(table, Mapping) else None
    return provider if isinstance(provider, str) and provider != curated else None


def applied_overlay(
    applied: Applied,
    content: Mapping[str, str],
    robot_name: str | None = None,
    *,
    advanced: Mapping[str, Any] | None = None,
) -> ProjectOverlay:
    """What the operator applied, as Zuruf settings over the base project.

    Personality, system prompt, the selected knowledge in its order and the optional
    local context keep their captured text without HTML comments; ``{robot_name}``
    becomes Zuruf's ``{assistant_name}``, which Zuruf fills with ``[assistant] name``.
    So both devices share identical content and differ only in the name. All selected
    material is always part of the instruction (vschroeter/Zuruf#477). Hardware
    settings (volume, speech speed, TTS language, posture, microphone) and the NAO's
    pronunciation rules stay with Fair; see ``pronunciation``.

    When the advanced settings choose another STT or LLM provider, the curated block of
    that service is left out, so no Gladia option ends up under another provider; the STT
    vocabulary is kept, as it applies to every provider.
    """
    settings = effective_advanced(applied, applied.zuruf_settings if advanced is None else advanced)
    services: dict[str, Any] = {"stt": _stt(applied), "llm": _llm(applied)}
    if stt := switched_provider(settings, "stt", "gladia"):
        services["stt"] = {"provider": stt, "vocabulary": enabled_vocabulary(applied)}
    if applied.llm_enabled and switched_provider(settings, "llm", "openai"):
        del services["llm"]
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
        "services": services,
        "session": {
            "listen_seconds": applied.listen_seconds,
            "follow_up_delay_seconds": applied.follow_up_delay_seconds,
            "history_reset_seconds": applied.history_reset_seconds,
            "response_timeout_seconds": applied.response_timeout_seconds,
            "delivery_seconds_per_character": delivery_seconds_per_character(applied),
            **_announcements(applied),
        },
        "answer": _answer(applied),
    }
    if applied.phrases:
        settings["phrases"] = {PHRASE_LANGUAGE: dict(applied.phrases)}
    if prompt:
        settings["prompt"] = prompt
    return ProjectOverlay(label="NAO Fair applied scenario", **settings)


PHRASE_LANGUAGE = "de"
"""The robot screen edits the German phrases (vschroeter/Zuruf#632)."""


def _announcements(applied: Applied) -> dict[str, Any]:
    """``[session]`` follow-up, holding phrases, spoken feedback and voice commands.

    Holding phrases follow the delay alone: Fair configures no intent classes. Nothing
    is prewarmed: the robot and the browser speak themselves (``services.tts = fake``).
    ``stop`` is always on; ``stop_clears_history`` stays from the base file.
    """
    session: dict[str, Any] = {
        "follow_up": applied.follow_up,
        "commands": {"enabled": ["stop", *applied.voice_commands]},
    }
    if applied.holding_phrases_enabled:
        holding: dict[str, Any] = {"mode": "delay", "prewarm": False}
        if applied.holding_late_seconds is not None:
            holding["late_seconds"] = applied.holding_late_seconds
        session["holding_phrases"] = holding
    feedback: dict[str, Any] = dict(applied.feedback)
    if applied.feedback_cooldown_seconds is not None:
        feedback["cooldown_seconds"] = applied.feedback_cooldown_seconds
    if feedback:
        session["feedback"] = feedback
    return session


def _answer(applied: Applied) -> dict[str, Any]:
    answer: dict[str, Any] = {"prompt_warmup": "on_activation" if applied.prompt_warmup else "off"}
    if applied.history_turns is not None:
        answer["history_turns"] = applied.history_turns
    if applied.answer_timeout_seconds is not None:
        answer["timeout_seconds"] = applied.answer_timeout_seconds
    return answer


def zuruf_defaults() -> dict[str, Any]:
    """Zuruf's values for the optional curated fields, shown where a field is empty.

    From the packaged base project: Zuruf's defaults and its built-in German phrases.
    """
    project = base_project().with_overlay(
        ProjectOverlay(label="defaults", session={"holding_phrases": {"mode": "delay"}})
    )
    data = project.data(defaults=True)
    answer, session = data["answer"], data["session"]
    feedback = session["feedback"]
    phrases = project.phrases_for(PHRASE_LANGUAGE)
    return {
        "history_turns": answer["history_turns"],
        "answer_timeout_seconds": answer["timeout_seconds"],
        "holding_late_seconds": session["holding_phrases"]["late_seconds"],
        "feedback_cooldown_seconds": feedback["cooldown_seconds"],
        "feedback": {name: feedback[name] for name in FEEDBACK_CLASSES},
        "phrases": {
            key: list(value) if isinstance(value, (list, tuple)) else value
            for key in PHRASE_KEYS
            if (value := getattr(phrases, key)) is not None
        },
    }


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
    if applied.reasoning_effort is not None:
        llm["reasoning_effort"] = applied.reasoning_effort
    return llm


def _captured(content: Mapping[str, str], item_id: str) -> str:
    if item_id not in content:
        raise ValueError(f"applied content {item_id} is missing")
    return strip_comments(content[item_id]).replace(_ROBOT_NAME, _ASSISTANT_NAME).strip()
