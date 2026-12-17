"""JSON shapes shared by the picture, apply, and stored configuration."""

from __future__ import annotations

import re
from functools import partial
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from nao_fair.catalog import (
    BINDING_MOTIONS,
    FEEDBACK_CLASSES,
    GLADIA_REGIONS,
    LANGUAGE_PATTERN,
    LIST_PHRASES,
    PHRASE_KEYS,
    SENSOR_IDS,
    SPEECH_SPEED_RANGE,
    TIMING_RANGES,
    VOICE_COMMANDS,
)


def _number(name: str, value: object) -> object:
    """Reject a value outside the catalog range; the message names the range, never clamps."""
    spec = TIMING_RANGES[name]
    low, high = spec["min"], spec["max"]
    unit = f"{low:g} to {high:g}" + (" seconds" if name.endswith("_seconds") else "")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"must be a number from {unit}")
    if spec.get("integer") and not isinstance(value, int):
        raise ValueError(f"must be a whole number from {unit}")
    if not low <= value <= high:
        raise ValueError(f"must be from {unit}")
    return value


def _region(value: str) -> str:
    if value not in GLADIA_REGIONS:
        raise ValueError(f"must be one of {', '.join(GLADIA_REGIONS)}")
    return value


def _language(value: str) -> str:
    if not re.fullmatch(LANGUAGE_PATTERN, value):
        raise ValueError("must be a two-letter lowercase language code such as de")
    return value


def _ranged(name: str, kind: type) -> object:
    return Annotated[kind, BeforeValidator(partial(_number, name))]


def _optional_number(name: str, value: object) -> object:
    return None if value is None else _number(name, value)


def _optional(name: str, kind: type) -> object:
    """An optional catalog setting: ``None`` (empty) is Zuruf's default."""
    return Annotated[kind | None, BeforeValidator(partial(_optional_number, name))]


def _feedback(value: dict[str, bool]) -> dict[str, bool]:
    if unknown := sorted(set(value) - set(FEEDBACK_CLASSES)):
        raise ValueError(f"unknown feedback class {', '.join(unknown)}")
    return {key: value[key] for key in FEEDBACK_CLASSES if key in value}


def _voice_commands(value: list[str]) -> list[str]:
    return [name for name in VOICE_COMMANDS if name in value]


def _phrases(value: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
    """The set German phrases in catalog order; an empty text or list is unset."""
    if unknown := sorted(set(value) - set(PHRASE_KEYS)):
        raise ValueError(f"unknown phrase {', '.join(unknown)}")
    result: dict[str, str | list[str]] = {}
    for key in PHRASE_KEYS:
        if key not in value:
            continue
        item = value[key]
        if key in LIST_PHRASES:
            if not isinstance(item, list):
                raise ValueError(f"phrase {key} must be a list of texts")
            texts = [text.strip() for text in item if text.strip()]
            if texts:
                result[key] = texts
        else:
            if not isinstance(item, str):
                raise ValueError(f"phrase {key} must be a text")
            if item.strip():
                result[key] = item.strip()
    return result


ListenSeconds = _ranged("listen_seconds", float)
HistoryResetSeconds = _ranged("history_reset_seconds", float)
ResponseTimeoutSeconds = _ranged("response_timeout_seconds", float)
FollowUpDelaySeconds = _ranged("follow_up_delay_seconds", float)
EndpointingSeconds = _ranged("endpointing_seconds", float)
MaxUtteranceSeconds = _ranged("max_utterance_seconds", int)
HoldingLateSeconds = _optional("holding_late_seconds", float)
FeedbackCooldownSeconds = _optional("feedback_cooldown_seconds", float)
AnswerTimeoutSeconds = _optional("answer_timeout_seconds", float)
HistoryTurns = _optional("history_turns", int)
ReasoningEffort = Literal["none", "low", "medium", "high"]
VoiceCommand = Literal["repeat", "start_over"]
FeedbackSwitches = Annotated[dict[str, bool], AfterValidator(_feedback)]
VoiceCommands = Annotated[list[VoiceCommand], AfterValidator(_voice_commands)]
Phrases = Annotated[dict[str, str | list[str]], AfterValidator(_phrases)]
SpeechSpeed = Annotated[
    int, Field(ge=SPEECH_SPEED_RANGE["min"], le=SPEECH_SPEED_RANGE["max"])
]
GladiaRegion = Annotated[str, AfterValidator(_region)]
LanguageCode = Annotated[str, AfterValidator(_language)]

ActionName = Literal[
    "speak",
    "start_conversation",
    "stop_conversation",
    "stop_speech",
    "toggle_conversation",
    "stop_and_clear",
    "motion",
    "stop_motion",
    "dialog_next",
    "dialog_repeat",
    "dialog_previous",
    "dialog_reset",
]
GestureName = Literal["tap", "double_tap", "long_press"]
DeliveryName = Literal["plain", "motion", "animated"]
LineMotion = Literal["wave_left", "wave_right", "nod", "shake"]
GESTURE_NAMES = ("tap", "double_tap", "long_press")
LINE_MOTIONS = ("wave_left", "wave_right", "nod", "shake")
PostureName = Literal["Sit", "Stand"]
ConnectionState = Literal["disconnected", "connecting", "connected"]
ConversationState = Literal["idle", "listening", "thinking", "speaking"]
SpeakerName = Literal["visitor", "nao"]
ContentKind = Literal["system_prompt", "knowledge", "local_context", "personality"]
ScreenName = Literal["robot", "llm", "interactions", "advanced"]
ZurufSettings = dict[str, JsonValue]
"""Advanced Zuruf settings: a mapping in the shape of Zuruf's ``ProjectOverlay`` (``advanced.py``)."""


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Replacement(ApiModel):
    source: str
    replacement: str
    enabled: bool


class VocabularyTerm(ApiModel):
    term: str
    enabled: bool


class GestureBinding(ApiModel):
    action: ActionName | None = None
    phrase: str = ""
    voice: str | None = None
    motion: str | None = None
    enabled: bool = True
    delivery: DeliveryName = "plain"
    yield_next: bool = True

    @field_validator("voice")
    @classmethod
    def voice_stays_null(cls, value: str | None) -> None:
        if value is not None:
            raise ValueError("voice is not supported")
        return None

    @field_validator("motion")
    @classmethod
    def motion_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in BINDING_MOTIONS:
            raise ValueError("unsupported motion")
        return value

    @model_validator(mode="after")
    def action_matches_payload(self) -> GestureBinding:
        if self.action is None:
            if self.motion is not None:
                raise ValueError("empty trigger cannot store a motion")
            return self
        if self.action == "motion":
            if self.motion is None:
                raise ValueError("motion action requires a motion")
            return self
        if self.action == "speak":
            if self.enabled and not self.phrase.strip():
                raise ValueError("speak action requires a phrase")
            if self.delivery == "motion":
                if self.motion not in LINE_MOTIONS:
                    raise ValueError("motion delivery requires an accompanying motion")
            elif self.motion is not None:
                raise ValueError("motion is only set for a motion delivery")
            return self
        if self.motion is not None:
            raise ValueError("motion is only set for a motion action")
        return self


def empty_gesture(enabled: bool = True) -> dict:
    return {
        "action": None,
        "phrase": "",
        "voice": None,
        "motion": None,
        "enabled": enabled,
        "delivery": "plain",
        "yield_next": True,
    }


def trigger_from_flat(value: dict) -> dict:
    """A saved trigger with one action becomes the tap. The other gestures copy its switch."""
    enabled = value.get("enabled", True)
    tap = {
        "action": value.get("action"),
        "phrase": value.get("phrase", ""),
        "voice": value.get("voice"),
        "motion": value.get("motion"),
        "enabled": enabled,
        "delivery": value.get("delivery", "plain"),
        "yield_next": value.get("yield_next", True),
    }
    return {
        "tap": tap,
        "double_tap": empty_gesture(enabled),
        "long_press": empty_gesture(enabled),
    }


class TriggerBinding(ApiModel):
    tap: GestureBinding
    double_tap: GestureBinding
    long_press: GestureBinding

    @model_validator(mode="before")
    @classmethod
    def upgrade_flat_trigger(cls, value: object) -> object:
        if isinstance(value, dict) and "tap" not in value and "action" in value:
            return trigger_from_flat(value)
        return value

    def gesture(self, name: str) -> GestureBinding:
        return getattr(self, name)


class DialogLine(ApiModel):
    speaker: Literal["nao", "human"] = "nao"
    id: str = Field(min_length=1)
    text: str
    delivery: DeliveryName = "plain"
    motion: LineMotion | None = None

    @model_validator(mode="after")
    def delivery_matches_motion(self) -> DialogLine:
        if not self.text.strip():
            raise ValueError("line text is empty")
        if self.delivery == "motion":
            if self.motion is None:
                raise ValueError("motion delivery requires a motion")
        elif self.motion is not None:
            raise ValueError("motion is only set for a motion delivery")
        return self


class Dialog(ApiModel):
    id: str = Field(min_length=1)
    name: str
    wrap: bool = False
    idle_reset_secs: float | None = 300
    lines: list[DialogLine] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def trimmed_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("dialog name is empty")
        return name

    @field_validator("idle_reset_secs")
    @classmethod
    def idle_reset_range(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if value <= 0 or value > 86400:
            raise ValueError("idle reset is outside 0..86400")
        return value


def check_dialogs(dialogs: list[Dialog], active_dialog_id: str | None) -> None:
    ids = [item.id for item in dialogs]
    if len(ids) != len(set(ids)):
        raise ValueError("dialog id is duplicated")
    names = [item.name for item in dialogs]
    if len(names) != len(set(names)):
        raise ValueError("dialog name is duplicated")
    if active_dialog_id is not None and active_dialog_id not in set(ids):
        raise ValueError("active dialog is missing")
    for dialog in dialogs:
        line_ids = [line.id for line in dialog.lines]
        if len(line_ids) != len(set(line_ids)):
            raise ValueError("line id is duplicated")


def empty_binding() -> dict:
    return trigger_from_flat(empty_gesture())


def default_triggers() -> dict[str, dict]:
    return {sensor_id: empty_binding() for sensor_id in SENSOR_IDS}


class Applied(ApiModel):
    revision: int = Field(ge=1)
    volume: int = Field(ge=0, le=100)
    speech_speed: SpeechSpeed
    tts_language: LanguageCode
    posture: PostureName
    microphone_enabled: bool
    stt_enabled: bool
    llm_enabled: bool
    listen_seconds: ListenSeconds
    history_reset_seconds: HistoryResetSeconds
    response_timeout_seconds: ResponseTimeoutSeconds
    follow_up_delay_seconds: FollowUpDelaySeconds
    llm_model: str = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    max_tokens: int | None = Field(default=None, ge=1, le=128000)
    region: GladiaRegion
    endpointing_seconds: EndpointingSeconds
    max_utterance_seconds: MaxUtteranceSeconds
    audio_enhancer: bool
    language: LanguageCode
    system_prompt_id: str = Field(min_length=1)
    knowledge_ids: list[str]
    local_context_id: str | None = Field(default=None, min_length=1)
    personality_id: str = Field(min_length=1)
    tts_replacements: list[Replacement]
    stt_vocabulary: list[VocabularyTerm]
    triggers: dict[str, TriggerBinding]
    dialogs: list[Dialog] = Field(default_factory=list)
    active_dialog_id: str | None = None
    autostart_enabled: bool = True
    zuruf_settings: ZurufSettings = Field(default_factory=dict)
    # Latency and announcements (vschroeter/Zuruf#632). The defaults keep the behaviour
    # of a database from before: None or empty is Zuruf's default.
    reasoning_effort: ReasoningEffort | None = None
    prompt_warmup: bool = False
    history_turns: HistoryTurns = None
    answer_timeout_seconds: AnswerTimeoutSeconds = None
    follow_up: bool = True
    holding_phrases_enabled: bool = False
    holding_late_seconds: HoldingLateSeconds = None
    feedback: FeedbackSwitches = Field(default_factory=dict)
    feedback_cooldown_seconds: FeedbackCooldownSeconds = None
    voice_commands: VoiceCommands = Field(default_factory=list)
    phrases: Phrases = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_ranges(self) -> Applied:
        if set(self.triggers) != set(SENSOR_IDS):
            raise ValueError("triggers must contain the seven sensors")
        check_dialogs(self.dialogs, self.active_dialog_id)
        sources = [item.source for item in self.tts_replacements]
        if any(not item.source.strip() for item in self.tts_replacements):
            raise ValueError("tts replacement source is empty")
        if len(sources) != len(set(sources)):
            raise ValueError("tts replacement source is duplicated")
        terms = [item.term for item in self.stt_vocabulary]
        if any(not item.term.strip() for item in self.stt_vocabulary):
            raise ValueError("stt vocabulary term is empty")
        if len(terms) != len(set(terms)):
            raise ValueError("stt vocabulary term is duplicated")
        return self


class Connection(ApiModel):
    state: ConnectionState
    address: str | None
    name: str | None
    failure: str | None


class AudioUpdate(ApiModel):
    volume: int | None = Field(default=None, ge=0, le=100)
    speech_speed: SpeechSpeed | None = None

    @model_validator(mode="after")
    def has_update(self) -> AudioUpdate:
        if self.volume is None and self.speech_speed is None:
            raise ValueError("an audio value is required")
        return self


class RobotDraft(ApiModel):
    volume: int = Field(ge=0, le=100)
    speech_speed: SpeechSpeed
    tts_language: LanguageCode
    posture: PostureName
    microphone_enabled: bool
    stt_enabled: bool
    llm_enabled: bool
    listen_seconds: ListenSeconds
    history_reset_seconds: HistoryResetSeconds
    response_timeout_seconds: ResponseTimeoutSeconds
    follow_up_delay_seconds: FollowUpDelaySeconds
    follow_up: bool = True
    holding_phrases_enabled: bool = False
    holding_late_seconds: HoldingLateSeconds = None
    feedback: FeedbackSwitches = Field(default_factory=dict)
    feedback_cooldown_seconds: FeedbackCooldownSeconds = None
    voice_commands: VoiceCommands = Field(default_factory=list)
    phrases: Phrases = Field(default_factory=dict)


class LlmDraft(ApiModel):
    llm_model: str = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    max_tokens: int | None = Field(default=None, ge=1, le=128000)
    region: GladiaRegion
    endpointing_seconds: EndpointingSeconds
    max_utterance_seconds: MaxUtteranceSeconds
    audio_enhancer: bool
    language: LanguageCode
    system_prompt_id: str = Field(min_length=1)
    knowledge_ids: list[str]
    local_context_id: str | None = Field(default=None, min_length=1)
    personality_id: str = Field(min_length=1)
    tts_replacements: list[Replacement]
    stt_vocabulary: list[VocabularyTerm]
    reasoning_effort: ReasoningEffort | None = None
    prompt_warmup: bool = False
    history_turns: HistoryTurns = None
    answer_timeout_seconds: AnswerTimeoutSeconds = None


class InteractionsDraft(ApiModel):
    triggers: dict[str, TriggerBinding]
    dialogs: list[Dialog] = Field(default_factory=list)
    active_dialog_id: str | None = None
    autostart_enabled: bool = True

    @model_validator(mode="after")
    def dialogs_belong(self) -> InteractionsDraft:
        check_dialogs(self.dialogs, self.active_dialog_id)
        return self


class AdvancedDraft(ApiModel):
    zuruf_settings: ZurufSettings


class ApplyRequest(ApiModel):
    screen: ScreenName
    draft: dict
    expected_revision: int = Field(ge=1)


class ConnectRequest(ApiModel):
    address: str


class SpeakRequest(ApiModel):
    text: str = Field(min_length=1)
    action_key: str | None = Field(default=None, max_length=120)
    delivery: DeliveryName = "plain"
    motion: LineMotion | None = None

    @model_validator(mode="after")
    def delivery_matches_motion(self) -> SpeakRequest:
        if self.delivery == "motion":
            if self.motion is None:
                raise ValueError("motion delivery requires an accompanying motion")
        elif self.motion is not None:
            raise ValueError("motion is only set for a motion delivery")
        return self


class MotionRequest(ApiModel):
    motion: Literal["wave_left", "wave_right", "nod", "shake", "sit", "stand"]


class DialogTestRequest(ApiModel):
    action: Literal["dialog_next", "dialog_repeat", "dialog_previous", "dialog_reset"]
    yield_next: bool = True
    phrase: str = ""


class SecretWrite(ApiModel):
    value: str


class ConfirmDelete(ApiModel):
    confirm: bool


class ContentWrite(ApiModel):
    kind: ContentKind
    name: str = Field(min_length=1)
    markdown: str


class ContentUpdate(ApiModel):
    name: str = Field(min_length=1)
    markdown: str


class ScenarioWrite(LlmDraft):
    name: str = Field(min_length=1)
    description: str = ""
    triggers: dict[str, TriggerBinding]
    dialogs: list[Dialog] = Field(default_factory=list)
    active_dialog_id: str | None = None
    autostart_enabled: bool = True

    @model_validator(mode="after")
    def dialogs_belong(self) -> ScenarioWrite:
        check_dialogs(self.dialogs, self.active_dialog_id)
        return self
