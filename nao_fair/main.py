"""Production entrypoint. There is no simulator flag."""

from __future__ import annotations

import logging

import uvicorn
from zuruf import LogFilter

from nao_fair.app import create_app
from nao_fair.settings import Settings


def configure_logging() -> None:
    """Fair at info, everything else (Zuruf included) at warning, with Zuruf's mask.

    ``LogFilter`` replaces every key the session loaded with ``***`` and adds the turn a
    record belongs to. Fair logs a per-turn timing summary (``conversation.turn_timings``)
    without visitor content; Zuruf's own info and debug records may carry transcripts and
    stay off.
    """
    handler = logging.StreamHandler()
    handler.addFilter(LogFilter())
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
    logging.getLogger("nao_fair").setLevel(logging.INFO)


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
