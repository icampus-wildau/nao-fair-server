"""Scenario documents: a language draft plus the interactions, stored as one document."""

from __future__ import annotations

from typing import Any

from nao_fair.models import InteractionsDraft, LlmDraft


def combination(payload: dict) -> dict:
    """The stored part of a scenario, checked as a language draft plus triggers."""
    llm = LlmDraft.model_validate({key: payload[key] for key in LlmDraft.model_fields})
    interaction_payload = {"triggers": payload["triggers"]}
    if "dialogs" in payload:
        interaction_payload["dialogs"] = payload["dialogs"]
    if "active_dialog_id" in payload:
        interaction_payload["active_dialog_id"] = payload["active_dialog_id"]
    if "autostart_enabled" in payload:
        interaction_payload["autostart_enabled"] = payload["autostart_enabled"]
    interactions = InteractionsDraft.model_validate(interaction_payload)
    return {
        **llm.model_dump(mode="json"),
        "triggers": {key: value.model_dump(mode="json") for key, value in interactions.triggers.items()},
        "dialogs": [item.model_dump(mode="json") for item in interactions.dialogs],
        "active_dialog_id": interactions.active_dialog_id,
        "autostart_enabled": interactions.autostart_enabled,
    }


def content_ids(document: dict) -> set[str]:
    ids = {document[key] for key in ("system_prompt_id", "local_context_id", "personality_id") if isinstance(document.get(key), str)}
    ids.update(value for value in document.get("knowledge_ids", []) if isinstance(value, str))
    return ids


def replace_content_id(document: dict, item_id: str, replacement_id: str) -> dict:
    updated = dict(document)
    for key in ("system_prompt_id", "local_context_id", "personality_id"):
        if updated.get(key) == item_id:
            updated[key] = replacement_id
    if isinstance(updated.get("knowledge_ids"), list):
        updated["knowledge_ids"] = list(dict.fromkeys(replacement_id if value == item_id else value for value in updated["knowledge_ids"]))
    return updated


def public_scenario(row: dict[str, Any]) -> dict[str, Any]:
    """A stored scenario; a language setting added later takes its default (#632)."""
    document = row["document"]
    defaults = {
        name: field.get_default(call_default_factory=True)
        for name, field in LlmDraft.model_fields.items()
        if not field.is_required() and name not in document
    }
    return {"id": row["id"], "name": row["name"], "description": row["description"], **defaults, **document}
