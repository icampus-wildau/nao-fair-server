"""The text the NAO's own TTS says: plain typography and the operator's pronunciation rules.

The rules are per robot link, not module-global (vschroeter/Zuruf#490). They stay with
Fair, out of the Zuruf project (owner decision on #490: no ``[services.tts]
replacements``); ``compose.pronunciation(applied)`` gives them and the link applies them
to every line the robot speaks: answer sentences, spoken feedback, fixed phrases and
dialog lines.

Only the spoken copy changes. Transcripts, the session's history and the lines the
operator sees keep the text as generated or typed; ``apply`` returns a new string.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

TYPOGRAPHY = {
    "–": "-",
    "—": "-",
    "“": '"',
    "”": '"',
    "„": '"',
    "‘": "'",
    "’": "'",
    "…": "...",
}
"""Characters ALTextToSpeech reads badly or aloud, and their plain form."""

_TYPOGRAPHY = re.compile("|".join(map(re.escape, TYPOGRAPHY)))


class NaoSpeechText:
    """Pronunciation rules for the NAO: whole words, case-sensitive, applied exactly once.

    All rules are matched in one pass, the longest source first, so a replacement is never
    replaced again ("NAO" -> "Nau" and "Nau" -> "Nauu" give "Nau" for "NAO"), and a rule's
    replacement is literal text (no regex escapes). A source matches only as a whole word:
    not inside a longer word, also for sources that start or end with punctuation.
    """

    def __init__(self, rules: Mapping[str, str] | None = None) -> None:
        self.rules = {source: target for source, target in (rules or {}).items() if source}
        sources = sorted(self.rules, key=len, reverse=True)
        self._pattern = (
            re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sources)) + r")(?!\w)")
            if sources
            else None
        )

    def apply(self, text: str) -> str:
        """``text`` as the robot should say it; ``text`` itself is never changed."""
        text = _TYPOGRAPHY.sub(lambda match: TYPOGRAPHY[match.group()], text)
        if self._pattern is None:
            return text
        return self._pattern.sub(lambda match: self.rules[match.group()], text)
