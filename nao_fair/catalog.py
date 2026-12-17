"""Sensors, motions, and timing ranges the console is allowed to use."""

from __future__ import annotations

SENSORS: tuple[tuple[str, str, str], ...] = (
    ("front_head", "FrontTactilTouched", "Vorderkopf"),
    ("middle_head", "MiddleTactilTouched", "Kopfmitte"),
    ("rear_head", "RearTactilTouched", "Hinterkopf"),
    ("left_hand", "HandLeftBackTouched", "Linke Hand"),
    ("right_hand", "HandRightBackTouched", "Rechte Hand"),
    ("left_bumper", "LeftBumperPressed", "Linker Bumper"),
    ("right_bumper", "RightBumperPressed", "Rechter Bumper"),
)

SENSOR_IDS: tuple[str, ...] = tuple(item[0] for item in SENSORS)

# ``stop`` stops motion. It is not a pose stored on a trigger binding.
MOTIONS: tuple[str, ...] = (
    "wave_left",
    "wave_right",
    "nod",
    "shake",
    "sit",
    "stand",
    "stop",
)
BINDING_MOTIONS: tuple[str, ...] = (
    "wave_left",
    "wave_right",
    "nod",
    "shake",
    "sit",
    "stand",
)

# The one range table for server validation, the Studio and Apply. The keys are Zuruf's
# names (4ce121b5), which accepts these seconds: `[session] listen_seconds` >0..60,
# `follow_up_delay_seconds` 0..2, `history_reset_seconds` 0..86400,
# `response_timeout_seconds` >0..300, and in `[services.stt.options]` (Gladia)
# `endpointing_seconds` 0.01..10 and `max_utterance_seconds` as an integer 5..60.
# Every range here lies inside those; a lower bound of 0.1 stands for ">0" with a 0.1 step.
TIMING_RANGES: dict[str, dict[str, float | bool]] = {
    "listen_seconds": {"min": 0.1, "max": 60.0, "step": 0.1},
    "history_reset_seconds": {"min": 1.0, "max": 3600.0, "step": 0.5},
    "response_timeout_seconds": {"min": 1.0, "max": 180.0, "step": 0.5},
    "follow_up_delay_seconds": {"min": 0.0, "max": 2.0, "step": 0.1},
    "endpointing_seconds": {"min": 0.01, "max": 10.0, "step": 0.01},
    "max_utterance_seconds": {"min": 5, "max": 60, "step": 1, "integer": True},
    # Optional settings (empty: Zuruf's default), vschroeter/Zuruf#632. Zuruf accepts
    # `[session.holding_phrases] late_seconds` >0..10, `[session.feedback]
    # cooldown_seconds` 0..3600, `[answer] timeout_seconds` >0 and `history_turns` >=0.
    "holding_late_seconds": {"min": 0.1, "max": 10.0, "step": 0.1},
    "feedback_cooldown_seconds": {"min": 0.0, "max": 3600.0, "step": 1},
    "answer_timeout_seconds": {"min": 1.0, "max": 300.0, "step": 1},
    "history_turns": {"min": 0, "max": 1000, "step": 1, "integer": True},
}

REASONING_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high")
"""Zuruf's `[services.llm] reasoning_effort` values; unset uses the model's default."""

FEEDBACK_CLASSES: tuple[str, ...] = (
    "listen_failed",
    "not_understood",
    "timeout",
    "no_speech",
    "service_unavailable",
    "connection_lost",
)
"""Zuruf's `[session.feedback]` error classes; each has a switch and a phrase of the
same name in `[phrases.<lang>]`. A new class is one more entry here (and in the
frontend's table)."""

VOICE_COMMANDS: tuple[str, ...] = ("repeat", "start_over")
"""Zuruf's voice commands an operator may add; `stop` is always on (the robot's stop)."""

LIST_PHRASES: tuple[str, ...] = ("holding_phrases", "stop", "repeat", "start_over")
"""German phrases that are lists: holding phrases and the voice commands' phrases."""

PHRASE_KEYS: tuple[str, ...] = (*LIST_PHRASES, *FEEDBACK_CLASSES)
"""The `[phrases.de]` keys the robot screen edits; unset keeps Zuruf's built-in phrase."""

# NAO's ALTextToSpeech accepts the "speed" parameter from 50 to 400 percent; the robot,
# Apply, the audio slider and the browser test (rate 0.5..4) all use this one range.
SPEECH_SPEED_RANGE: dict[str, int] = {"min": 50, "max": 400, "step": 1}

GLADIA_REGIONS: tuple[str, ...] = ("eu-west", "us-west")
"""Gladia regions Zuruf accepts for `[services.stt.options] region` (applied `region`)."""

LANGUAGE_PATTERN = r"^[a-z]{2}$"
"""An ISO 639-1 code in lowercase, as Zuruf's `language`."""


def capabilities() -> dict:
    return {
        "sensors": [
            {"id": sensor_id, "subscriber": subscriber, "label_de": label}
            for sensor_id, subscriber, label in SENSORS
        ],
        "motions": list(MOTIONS),
        "voices": [],
        "battery": False,
        "timing_ranges": TIMING_RANGES,
        "speech_speed_range": SPEECH_SPEED_RANGE,
        "gladia_regions": list(GLADIA_REGIONS),
        "language_pattern": LANGUAGE_PATTERN,
        "reasoning_efforts": list(REASONING_EFFORTS),
        "feedback_classes": list(FEEDBACK_CLASSES),
        "voice_commands": list(VOICE_COMMANDS),
    }
