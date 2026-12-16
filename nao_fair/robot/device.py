"""The NAO as the Zuruf session's device: the bridge microphone, NAOqi speech and eyes.

The device of vschroeter/Zuruf#486 and #489: it hears through the link's microphone
bridge, speaks each answer sentence with the robot's own TTS and shows the session's
four display states on the face LEDs. The head buttons are bound by ``LiveLink`` and
mapped to actions by ``Runtime`` (they call the session's public operations).
``speak`` delivers sentence by sentence through ``LiveLink.say_answer`` with bounded
cancellation (#490); the four gestures are ``@action`` methods from ``Gestures`` (#491).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from zuruf import (
    AnswerStream,
    AudioSource,
    ConversationPhase,
    DisplayState,
    SessionEvent,
    ZurufDevice,
)

from nao_fair.robot.gestures import Gestures

if TYPE_CHECKING:
    from nao_fair.robot.live import LiveLink

logger = logging.getLogger(__name__)

EYE_EFFECTS = {
    DisplayState.IDLE: "idle",
    DisplayState.LISTENING: "listening",
    DisplayState.THINKING: "thinking",
    DisplayState.SPEAKING: "speaking",
}
"""The display state to the ``Eyes`` method: white, blue, yellow, green. The follow-up
window already counts as listening, so the eyes stay blue between answer and next turn."""

PAUSED_COLOR = 0x555555
"""Idle with the input switched off (microphone or speech recognition): dim grey."""

LOST_COLOR = 0xFF3300
"""Idle while the microphone bridge is lost and redialing: red. Speech still works."""

_EYE_TIMEOUT_SECS = 2.0


class Nao(Gestures, ZurufDevice):
    """One connected robot; opened in at most one session at a time."""

    def __init__(self, link: LiveLink) -> None:
        self.link = link
        self.display = DisplayState.IDLE
        self.capturing = False
        self._painted: tuple[str, int | None] | None = None
        self._paint_lock = asyncio.Lock()
        self._paint_tasks: set[asyncio.Task] = set()
        self._stopped = False

    def microphone(self) -> AudioSource:
        return self.link.microphone

    async def speak(self, answer: AnswerStream) -> None:
        """Speak an answer, a ``say`` line or spoken feedback sentence by sentence (#490).

        Fetching a sentence reports that it starts to sound, fetching the next one that
        the robot finished it, so ``say_answer`` returns only once ALTextToSpeech ended
        the sentence. After a cut the history keeps the finished sentences and the one
        in progress, marked as cut off. Sentences, not ``chunks()``: a chunk may hold 5
        sentences or 400 characters and would count as heard as a whole.
        ``answer.spoken`` is not used: NAOqi's word events are not known to follow the
        loudspeaker (docs/behavior.md, "Answer speech").

        ``sentence.text`` is the sentence as generated; ``say_answer`` applies the NAO's
        pronunciation once, to the spoken copy only. Volume, speed and TTS language are
        the robot's own applied settings (``LiveLink._prepare_audio``). A cancellation
        stops the native playback in ``say_answer``; a failure raises, so the session
        ends the turn with ``device_error``.

        While it runs, the link's fixed phrases wait (one speaker, vschroeter/Zuruf#492).
        """
        with self.link.answer_delivery():
            async for sentence in answer.sentences():
                await self.link.say_answer(sentence.text)

    # -- eyes

    async def show_display_state(self, state: DisplayState) -> None:
        self.display = DisplayState(state)
        await self.paint_eyes()

    async def show(self, phase: ConversationPhase) -> None:
        self.capturing = phase == ConversationPhase.CAPTURING
        await self.paint_eyes()

    async def on_event(self, event: SessionEvent) -> None:
        # The input becomes lost or comes back with an audio_source event.
        if event.kind == "audio_source":
            await self.paint_eyes()

    def eye_effect(self) -> tuple[str, int | None]:
        """What the eyes show now: an ``Eyes`` method name and, for ``fade``, a color."""
        if not self.available:
            return "off", None
        if self.display == DisplayState.IDLE:
            state = self.input_state
            if state == "paused":
                return "fade", PAUSED_COLOR
            if state == "lost":
                return "fade", LOST_COLOR
        if self.capturing and self.display == DisplayState.LISTENING:
            return "listening_to_user_speaking", None
        return EYE_EFFECTS[self.display], None

    async def paint_eyes(self) -> None:
        """Paint the current effect once; a failing LED call never breaks the session."""
        if self._stopped:
            return
        async with self._paint_lock:
            effect = self.eye_effect()
            if effect == self._painted or self._stopped:
                return
            method, color = effect
            nao = self.link.nao
            eyes = getattr(nao, "eyes", None)
            if eyes is None:
                return
            call = getattr(eyes, method)
            try:
                if color is None:
                    await nao.call_qi(call, timeout=_eye_timeout())
                else:
                    await nao.call_qi(lambda: call(color), timeout=_eye_timeout())
            except Exception:
                logger.warning("Could not paint the eyes", exc_info=True)
                return
            self._painted = effect

    def refresh_eyes(self) -> None:
        """Repaint from a synchronous caller (the link's bridge callbacks)."""
        if self._stopped:
            return
        try:
            task = asyncio.get_running_loop().create_task(self.paint_eyes(), name="nao-eyes")
        except RuntimeError:
            return
        self._paint_tasks.add(task)
        task.add_done_callback(self._paint_tasks.discard)

    async def set_available(self, available: bool, reason: str = "") -> None:
        await super().set_available(available, reason)
        await self.paint_eyes()

    # -- life cycle

    async def start(self) -> None:
        self._stopped = False
        await self.link.attach_device(self)

    async def stop(self) -> None:
        self._stopped = True
        for task in list(self._paint_tasks):
            task.cancel()
        self.link.detach_device(self)

    async def pause_input(self, reason: str = "") -> None:
        """Microphone or speech recognition switched off (vschroeter/Zuruf#487).

        Zuruf stops reading the bridge (its socket closes, no loss); the robot still
        speaks answers, phrases and spoken feedback.
        """
        await super().pause_input(reason)
        self.link.note_input_paused(True)
        await self.paint_eyes()

    async def resume_input(self) -> None:
        await super().resume_input()
        self.link.note_input_paused(False)
        await self.paint_eyes()


def _eye_timeout() -> float:
    try:
        from naoqi_control import QI_EYE_TIMEOUT_SECS

        return float(QI_EYE_TIMEOUT_SECS)
    except Exception:
        return _EYE_TIMEOUT_SECS
