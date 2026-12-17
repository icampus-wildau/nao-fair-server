"""Production logging: Fair at info, Zuruf and Pipecat quiet (F2 finding, vschroeter/Zuruf#501, #518)."""

from __future__ import annotations

import logging

from loguru import logger

from nao_fair.main import configure_logging


def loguru_debug(module: str, text: str) -> None:
    """A loguru DEBUG record logged from ``module``, as Pipecat or Zuruf's engine log."""
    scope = {"__name__": module}
    source = "from loguru import logger\ndef emit(text):\n    logger.debug(text)\n"
    exec(compile(source, module, "exec"), scope)
    scope["emit"](text)


def test_production_logging_shows_fair_info_and_hides_zuruf_and_pipecat_debug(capfd, monkeypatch):
    monkeypatch.delenv("ZURUF_LOG", raising=False)
    emitted: list[str] = []
    logs = configure_logging()
    sink = logger.add(lambda message: emitted.append(message.record["message"]))
    try:
        loguru_debug("pipecat.audio.fake", "pipecat debug line")
        loguru_debug("zuruf.fake", "zuruf loguru debug line")
        logging.getLogger("nao_fair.test").info("fair info line")
        logging.getLogger("zuruf.session").info("zuruf info line")
    finally:
        logger.remove(sink)
        logs.remove()
    err = capfd.readouterr().err
    assert "fair info line" in err
    assert "zuruf info line" not in err
    assert emitted == []
