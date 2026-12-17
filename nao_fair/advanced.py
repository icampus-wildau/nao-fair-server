"""Advanced Zuruf settings: a free-form overlay the operator applies over the curated screens.

The operator edits a mapping in the shape of Zuruf's ``ProjectOverlay`` (vschroeter/Zuruf#624).
Only the parts listed in ``ALLOWED`` may be set; Fair owns everything else (the robot's
activation and stop command, speech output, audio, instructions, knowledge, providers).
The server enforces the list; the frontend only hides what it may not show. The form is
generated from ``ZurufProject.schema()``, so a new Zuruf setting needs no work here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import asdict
from functools import cache
from typing import Any

from pydantic import ValidationError
from zuruf import ContextError, Credentials, ProjectOverlay, ZurufProject

LABEL = "NAO Fair advanced settings"
"""The overlay's label, shown as the origin of its parts."""

ALLOWED_TOP = ("answer", "phrases", "session", "services")
"""Top-level tables of the overlay an operator may set."""

ALLOWED_SERVICES = ("stt", "llm")
"""Services an operator may set: speech output stays with the robot and the browser."""

SESSION_EXCLUDED = ("activation", "commands", "recordings_directory", "trace_directory")
"""``[session]`` settings Fair owns: the robot's buttons need manual activation and the
stop command; recordings and traces would write visitor audio and text to disk."""

_SECRET_KEY = re.compile(
    r"(^|[_-])(api[_-]?key|key|token|secret|password|passwd|authorization|bearer)$",
    re.IGNORECASE,
)
"""A key name that ends in a credential word (``api_key``, ``access_token``); not a count
such as ``max_tokens`` or a name such as ``secret_env``."""
_SECRET_VALUE = re.compile(r"^(sk-|sk_|gsk_|xai-|Bearer\s)", re.IGNORECASE)
_ALLOWED_SECRET_KEYS = ("secret_env",)
"""``secret_env`` names an environment variable, never a key."""


def finding(severity: str, message: str, path: str | None = None) -> dict[str, Any]:
    return {"severity": severity, "message": message, "path": path}


def disallowed(settings: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One error per path outside ``ALLOWED_TOP``, ``ALLOWED_SERVICES`` and ``SESSION_EXCLUDED``."""
    found = []
    for key, value in settings.items():
        if key not in ALLOWED_TOP:
            found.append(_owned(key))
        elif key == "services" and isinstance(value, Mapping):
            found += [
                _owned(f"services.{name}")
                for name in value
                if name not in ALLOWED_SERVICES
            ]
        elif key == "session" and isinstance(value, Mapping):
            found += [
                _owned(f"session.{name}") for name in value if name in SESSION_EXCLUDED
            ]
    return found


def secrets_in(settings: Mapping[str, Any]) -> list[dict[str, Any]]:
    """An error per key that looks like a credential; never the value itself."""
    found = []
    for path, key, value in _walk(settings, ""):
        if key not in _ALLOWED_SECRET_KEYS and _SECRET_KEY.search(key):
            found.append(
                finding(
                    "error",
                    f"{path}: Schlüssel gehören nicht in die erweiterten Einstellungen. Unter System → Schlüssel oder in der Umgebung des Servers hinterlegen.",
                    path,
                )
            )
        elif isinstance(value, str) and _SECRET_VALUE.match(value.strip()):
            found.append(
                finding(
                    "error",
                    f"{path}: Der Wert sieht wie ein Schlüssel aus. Schlüssel gehören nicht in die erweiterten Einstellungen.",
                    path,
                )
            )
    return found


def overlay(settings: Mapping[str, Any]) -> ProjectOverlay:
    """The settings as Zuruf's overlay; raises ``ValidationError`` for an unknown or wrong value."""
    return ProjectOverlay(label=LABEL, **deepcopy(dict(settings)))


def parse_findings(settings: Mapping[str, Any]) -> list[dict[str, Any]]:
    try:
        overlay(settings)
    except ValidationError as error:
        return [
            finding(
                "error",
                _problem(problem),
                ".".join(str(part) for part in problem["loc"]) or None,
            )
            for problem in error.errors(include_input=False, include_url=False)
        ]
    except TypeError as error:
        return [finding("error", str(error))]
    return []


def check(
    settings: Mapping[str, Any],
    compose: Any,
    credentials: Credentials,
) -> tuple[list[dict[str, Any]], ZurufProject | None]:
    """All findings for ``settings`` and the composed project, or ``None`` when it fails.

    ``compose(settings)`` returns the conversation's project with these settings. Missing
    keys are warnings: the curated screens apply without keys, too. So is an error the
    project has without these settings: it does not come from them and blocks no Apply here.
    """
    found = disallowed(settings) + secrets_in(settings)
    if found:
        return found, None
    found = parse_findings(settings)
    if found:
        return found, None
    try:
        project = compose(settings)
    except (ContextError, ValueError) as error:  # the composed project is invalid
        return [
            finding("error", f"Die Einstellungen passen nicht zum Projekt: {error}")
        ], None
    known = {
        item.message
        for item in compose({}).check(credentials).findings
        if item.severity == "error"
    }
    for item in project.check(credentials).findings:
        severity = (
            "warning" if item.needs == "key" or item.message in known else item.severity
        )
        found.append(finding(severity, item.message, ".".join(item.parts) or None))
    return found, project


def errors(findings: Iterable[Mapping[str, Any]]) -> list[str]:
    return [item["message"] for item in findings if item["severity"] == "error"]


def allowed_values(project: ZurufProject) -> dict[str, Any]:
    """The allowed part of the project's effective settings, defaults included.

    ``phrases`` holds every phrase of each conversation language: the phrase pack with the
    project's own phrases applied.
    """
    data = project.data(defaults=True)
    session = {
        key: value
        for key, value in (data.get("session") or {}).items()
        if key not in SESSION_EXCLUDED
    }
    services = data.get("services") or {}
    return {
        "answer": data.get("answer") or {},
        "phrases": {
            language: _plain(asdict(project.phrases_for(language)))
            for language in project.languages
        },
        "session": session,
        "services": {name: services.get(name) or {} for name in ALLOWED_SERVICES},
    }


def allowed_schema(languages: Iterable[str]) -> dict[str, Any]:
    """The allowed part of ``ZurufProject.schema()``, its ``$ref``s resolved.

    ``phrases`` lists the conversation languages as properties, so a form can show them;
    any other two-letter language stays possible through its pattern.
    """
    schema = _project_schema()
    definitions = schema.get("$defs", {})
    properties = schema["properties"]
    resolved = {
        name: _resolve(properties[name], definitions, ()) for name in ALLOWED_TOP
    }
    session = resolved["session"]
    session["properties"] = {
        key: value
        for key, value in session.get("properties", {}).items()
        if key not in SESSION_EXCLUDED
    }
    session["required"] = [
        key for key in session.get("required", []) if key not in SESSION_EXCLUDED
    ]
    services = resolved["services"]
    services["properties"] = {
        key: value
        for key, value in services.get("properties", {}).items()
        if key in ALLOWED_SERVICES
    }
    phrases = resolved["phrases"]
    phrase_table = next(iter(phrases.get("patternProperties", {}).values()), {})
    phrases["properties"] = {
        language: deepcopy(phrase_table) for language in dict.fromkeys(languages)
    }
    return {
        "$schema": schema.get("$schema"),
        "title": "NAO Fair advanced settings",
        "type": "object",
        "additionalProperties": False,
        "properties": resolved,
    }


def _resolve(node: Any, definitions: Mapping[str, Any], seen: tuple[str, ...]) -> Any:
    if isinstance(node, list):
        return [_resolve(item, definitions, seen) for item in node]
    if not isinstance(node, Mapping):
        return node
    reference = node.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        name = reference.removeprefix("#/$defs/")
        if name in seen:  # a recursive type: leave it to the raw editor
            return {key: value for key, value in node.items() if key != "$ref"}
        target = _resolve(definitions.get(name, {}), definitions, (*seen, name))
        extra = {
            key: _resolve(value, definitions, seen)
            for key, value in node.items()
            if key != "$ref"
        }
        return {**target, **extra}
    return {key: _resolve(value, definitions, seen) for key, value in node.items()}


def _walk(data: Any, prefix: str):
    if isinstance(data, Mapping):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield path, str(key), value
            yield from _walk(value, path)
    elif isinstance(data, list):
        for index, value in enumerate(data):
            path = f"{prefix}[{index}]"
            yield path, "", value
            yield from _walk(value, path)


def _owned(path: str) -> dict[str, Any]:
    return finding(
        "error",
        f"{path}: Diese Einstellung verwaltet NAO Fair; sie ist in den erweiterten Einstellungen nicht erlaubt.",
        path,
    )


def _problem(problem: Mapping[str, Any]) -> str:
    location = ".".join(str(part) for part in problem["loc"])
    message = str(problem["msg"]).removeprefix("Value error, ")
    return f"{location}: {message}" if location else message


@cache
def _project_schema() -> dict[str, Any]:
    """Zuruf's schema, built once; ``_resolve`` copies what it returns."""
    return ZurufProject.schema()


def _plain(value: Any) -> Any:
    """``value`` with tuples as lists, as JSON has them."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value
