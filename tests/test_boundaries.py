"""Source boundaries of the cutover (vschroeter/Zuruf#500).

Fair runs one conversation implementation: embedded Zuruf through its public API.
Pipecat comes only through Zuruf, and Fair reads no Zuruf internals, so a Zuruf update
can move anything that is not public.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted([*(ROOT / "nao_fair").rglob("*.py"), *(ROOT / "tests").rglob("*.py")])
PUBLIC = ("zuruf", "zuruf.homeassistant", "zuruf.voice", "zuruf.hermes")
"""The public modules of Zuruf (its AGENTS.md); everything else is internal."""


def _imports(path: Path) -> list[tuple[int, str, str | None]]:
    """(line, module, name) of every import; ``name`` is ``None`` for ``import module``."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name, None) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found += [(node.lineno, node.module, alias.name) for alias in node.names]
    return found


def _public_names(module: str) -> set[str]:
    try:
        imported = importlib.import_module(module)
    except ImportError:
        return set()  # an optional subpackage whose extra is not installed
    return set(getattr(imported, "__all__", ()))


def test_no_module_imports_pipecat():
    direct = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in SOURCES
        for line, module, _ in _imports(path)
        if module.split(".")[0] == "pipecat"
    ]
    assert direct == []


def test_pipecat_is_no_direct_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    requirements = list(project["dependencies"])
    for extra in project.get("optional-dependencies", {}).values():
        requirements += extra
    assert [item for item in requirements if re.match(r"pipecat", item, re.IGNORECASE)] == []


def test_zuruf_is_used_through_its_public_api_only():
    public = {module: _public_names(module) for module in PUBLIC}
    private = []
    for path in SOURCES:
        for line, module, name in _imports(path):
            if module.split(".")[0] != "zuruf":
                continue
            where = f"{path.relative_to(ROOT)}:{line} {module}"
            if module not in public:
                private.append(where)
            elif name is not None and name not in public[module]:
                private.append(f"{where}.{name}")
    assert private == []


def test_no_string_reaches_into_zuruf_internals():
    """A dotted path in a string (``monkeypatch.setattr`` on a Zuruf submodule) is private too."""
    # A module path (two dots and more): not the event `zuruf.session` or the file `zuruf.toml`.
    pattern = re.compile(r"""["']zuruf\.(?!homeassistant\b|voice\b|hermes\b)[a-z_]+\.[a-z_]""")
    found = [
        f"{path.relative_to(ROOT)}:{number}"
        for path in SOURCES
        for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(text)
    ]
    assert found == []


@pytest.mark.parametrize("retired", ["nao_fair.booth", "nao_fair.browser_audio"])
def test_the_old_pipeline_is_gone(retired):
    assert importlib.util.find_spec(retired) is None
    users = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in SOURCES
        for line, module, _ in _imports(path)
        if module == retired or module.startswith(retired + ".")
    ]
    assert users == []
