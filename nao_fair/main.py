"""Production entrypoint. There is no simulator flag."""

from __future__ import annotations

import logging

import uvicorn
from zuruf import LogSetup

from nao_fair.app import create_app
from nao_fair.settings import Settings


def configure_logging() -> LogSetup:
    """Fair at info, everything else (Zuruf and Pipecat included) at warning.

    Zuruf's ``LogSetup`` puts one terminal handler with ``LogFilter`` on the root logger
    (every key the session loaded becomes ``***``, records carry their turn) and switches
    Pipecat's loguru output off; ``ZURUF_LOG`` raises levels for a diagnosis. Fair logs a
    per-turn timing summary (``conversation.turn_timings``) without visitor content;
    Zuruf's own info and debug records may carry transcripts and stay off. Zuruf's engine
    still writes some debug lines through loguru until vschroeter/Zuruf#518.
    """
    logs = LogSetup()
    logs.install()
    logs.show("nao_fair", logging.INFO)
    return logs


def main() -> None:
    settings = Settings.from_env()
    configure_logging()
    uvicorn.run(
        create_app(),
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
