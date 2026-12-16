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
        listening_timeout_secs=defaults.LISTENING_TIMEOUT_SECS,
        context_reset_timeout_secs=defaults.CONTEXT_RESET_TIMEOUT_SECS,
        thinking_timeout_secs=defaults.THINKING_TIMEOUT_SECS,
        unmute_delay_secs=defaults.UNMUTE_DELAY_SECS,
        llm_model=defaults.LLM_MODEL,
        temperature=None,
        max_tokens=None,
        gladia_region=defaults.GLADIA_REGION,
        gladia_endpointing=defaults.GLADIA_ENDPOINTING,
        gladia_max_utterance_secs=defaults.GLADIA_MAX_UTTERANCE_SECS,
        gladia_audio_enhancer=defaults.GLADIA_AUDIO_ENHANCER,
        gladia_language=defaults.GLADIA_LANGUAGE,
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
