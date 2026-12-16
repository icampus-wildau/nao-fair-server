"""First-boot defaults. Existing operator databases are left unchanged."""

from __future__ import annotations

from uuid import uuid4

from nao_fair import defaults
from nao_fair.models import Applied, default_triggers
from nao_fair.store import Store, now_iso


def seed_if_needed(store: Store) -> None:
    if store.seed_complete():
        return
    stamp = now_iso()
    personality_id = str(uuid4())
    system_id = str(uuid4())
    content = [
        _item(personality_id, "personality", "Standard", defaults.PERSONALITY, stamp),
        _item(system_id, "system_prompt", "Standard", defaults.SYSTEM_PROMPT, stamp),
    ]
    applied = Applied(
        revision=1,
        volume=defaults.OUTPUT_VOLUME,
        speech_speed=defaults.SPEECH_SPEED,
        tts_language=defaults.TTS_LANGUAGE,
        posture=defaults.POSTURE,
        microphone_enabled=True,
        stt_enabled=True,
        llm_enabled=True,
        listen_seconds=defaults.LISTEN_SECONDS,
        history_reset_seconds=defaults.HISTORY_RESET_SECONDS,
        response_timeout_seconds=defaults.RESPONSE_TIMEOUT_SECONDS,
        follow_up_delay_seconds=defaults.FOLLOW_UP_DELAY_SECONDS,
        llm_model=defaults.LLM_MODEL,
        temperature=None,
        max_tokens=None,
        region=defaults.REGION,
        endpointing_seconds=defaults.ENDPOINTING_SECONDS,
        max_utterance_seconds=defaults.MAX_UTTERANCE_SECONDS,
        audio_enhancer=defaults.AUDIO_ENHANCER,
        language=defaults.LANGUAGE,
        system_prompt_id=system_id,
        knowledge_ids=[],
        local_context_id=None,
        personality_id=personality_id,
        tts_replacements=[],
        stt_vocabulary=[],
        triggers=default_triggers(),
    )
    store.insert_seed(content=content, applied=applied)


def _item(item_id: str, kind: str, name: str, markdown: str, stamp: str) -> dict:
    return {
        "id": item_id,
        "kind": kind,
        "name": name,
        "markdown": markdown,
        "updated_at": stamp,
    }
