import pytest

from baseline_support import build_baseline, seed


@pytest.fixture
def baseline(tmp_path, monkeypatch):
    """Synthetic scenario on a temporary SQLite store, a fake robot and no cloud keys."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GLADIA_API_KEY", raising=False)
    instance = build_baseline(tmp_path)
    with instance.client:
        seed(instance)
        yield instance
