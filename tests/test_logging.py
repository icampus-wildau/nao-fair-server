"""Production logging: Fair at info, Zuruf and Pipecat quiet (F2 finding, vschroeter/Zuruf#501)."""

from __future__ import annotations

import logging

from nao_fair.main import configure_logging


def test_production_logging_shows_fair_info_and_hides_pipecat_debug(capfd, monkeypatch):
    monkeypatch.delenv("ZURUF_LOG", raising=False)
    logs = configure_logging()
    try:
        from loguru import logger

        source = "from loguru import logger\ndef emit(text):\n    logger.debug(text)\n"
        scope = {"__name__": "pipecat.audio.fake"}
        exec(compile(source, "pipecat_fake", "exec"), scope)
        scope["emit"]("pipecat debug line")
        logging.getLogger("nao_fair.test").info("fair info line")
        logging.getLogger("zuruf.session").info("zuruf info line")
        logger.complete()
    finally:
        logs.remove()
    err = capfd.readouterr().err
    assert "fair info line" in err
    assert "zuruf info line" not in err
    assert "pipecat debug line" not in err
