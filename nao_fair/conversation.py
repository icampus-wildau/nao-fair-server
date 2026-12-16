"""The fair's one embedded Zuruf session: open, forward its events, close.

``Runtime`` owns at most one ``Conversation`` per robot connection (vschroeter/Zuruf#486).
The connection outlives it: a session that fails to open, or closes, leaves the robot
connected, and local actions (phrases, gestures, dialogs, Armed) keep working. Every event
the session publishes goes to ``on_event`` together with the conversation it came from, so
the runtime can drop events of a conversation it no longer holds.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from zuruf import (
    ConfigurationChanges,
    Credentials,
    DisplayState,
    SessionEvent,
    State,
    TurnSpan,
    ZurufDevice,
    ZurufProject,
    ZurufSession,
)

from nao_fair.models import Applied

logger = logging.getLogger(__name__)

MICROPHONE_OFF = "Mikrofon aus"
STT_OFF = "Spracherkennung aus"


def input_pause(applied: Applied) -> str | None:
    """Why the robot's input is paused, or ``None`` when it listens (vschroeter/Zuruf#487).

    Microphone off and speech recognition off both pause the device's input: no audio
    reaches the activation gate, voice turns are refused, typed messages and the robot's
    own speech keep working. They differ only in the reason. The model switch
    (``llm_enabled``) is separate: provider ``none`` transcribes voice turns and never
    answers them.
    """
    if not applied.microphone_enabled:
        return MICROPHONE_OFF
    if not applied.stt_enabled:
        return STT_OFF
    return None

SessionOpener = Callable[[ZurufProject, Credentials, ZurufDevice], Awaitable[ZurufSession]]
"""Opens the session; tests pass one that swaps the cloud services for Zuruf's fakes."""

EVENT_KINDS = (
    "state",
    "phase",
    "transcript",
    "transcribed",
    "interrupted",
    "error",
    "no_speech",
    "delivery_completed",
    "history_cleared",
    "audio_source",
    "follow_up_opened",
    "follow_up_closed",
    "external_speech_started",
    "external_speech_ended",
    "command",
    "configuration_applied",
    "turn_finished",
)
"""The kinds Fair follows; audio and level meters stay out of the queue."""

CLOSE_TIMEOUT_SECS = 10.0


def turn_timings(spans: Iterable[TurnSpan] | None) -> dict[str, float]:
    """Milliseconds per component of one turn (``stt``, ``llm``, ``playback`` ...).

    Summed from the spans of Zuruf's ``turn_finished`` event; instants count nothing. Only
    names and durations: a span's ``attrs`` hold the transcript and sentences, which stay
    out of Fair's log.
    """
    totals: dict[str, float] = {}
    for span in spans or ():
        duration = span.duration_ms
        if duration is not None:
            totals[span.component] = totals.get(span.component, 0.0) + duration
    return totals


def _log_timings(event: SessionEvent) -> None:
    totals = turn_timings(event.spans)
    if totals:
        summary = " ".join(f"{name}={round(ms)}" for name, ms in sorted(totals.items()))
        logger.info("Turn %s timings in ms: %s", event.turn_id, summary)


async def open_zuruf_session(
    project: ZurufProject, credentials: Credentials, device: ZurufDevice
) -> ZurufSession:
    return await ZurufSession.open(project, credentials=credentials, device=device)


class Conversation:
    """One open ``ZurufSession`` and the task that forwards its events."""

    def __init__(
        self,
        session: ZurufSession,
        on_event: Callable[[Conversation, SessionEvent], None],
        device: ZurufDevice | None = None,
        input_pause: str | None = None,
    ) -> None:
        self.session = session
        self.device = device
        self.input_pause = input_pause
        """Why the device's input is paused (``MICROPHONE_OFF``, ``STT_OFF``), or ``None``."""
        self._on_event = on_event
        self._pump: asyncio.Task | None = None
        self._closed = False

    @classmethod
    async def open(
        cls,
        opener: SessionOpener,
        project: ZurufProject,
        credentials: Credentials,
        device: ZurufDevice,
        on_event: Callable[[Conversation, SessionEvent], None],
        *,
        input_pause: str | None = None,
    ) -> Conversation:
        if input_pause is not None:
            # Paused before the session reads it: the bridge is never dialed.
            await device.pause_input(input_pause)
        session = await opener(project, credentials, device)
        conversation = cls(session, on_event, device, input_pause)
        # Subscribe before returning, so no event between open and the first read is lost.
        subscription = session.subscribe(*EVENT_KINDS)
        queue = subscription.__enter__()
        conversation._pump = asyncio.create_task(
            conversation._forward(subscription, queue), name="conversation-events"
        )
        return conversation

    @property
    def closed(self) -> bool:
        return self._closed

    async def _forward(self, subscription: Any, queue: asyncio.Queue) -> None:
        try:
            while True:
                event = await queue.get()
                try:
                    if event.kind == "turn_finished":
                        _log_timings(event)
                    self._on_event(self, event)
                except Exception:
                    logger.exception("Could not handle the session event %s", event.kind)
        except asyncio.CancelledError:
            return
        finally:
            subscription.__exit__(None, None, None)

    # -- the public session operations Fair uses

    async def activate(self) -> bool:
        """Open the activation gate for one turn; ``False`` when no turn listens."""
        if self._closed:
            return False
        return await self.session.activate()

    async def stop(self, *, clear: bool) -> None:
        """End the running turn and the follow-up window; ``clear`` also forgets.

        The follow-up window closes before and after the interrupt: one still waiting for
        ``follow_up_delay_seconds`` never opens, and the stopped answer cannot open one.
        """
        if self._closed:
            return
        self.session.close_follow_up()
        await self.session.interrupt(reason="manual")
        self.session.close_follow_up()
        if clear:
            self.session.clear_history()

    async def apply(self, project: ZurufProject, input_pause: str | None) -> ConfigurationChanges:
        """A robot or language Apply: switch now, forget the conversation, set the input.

        ``session.apply(when="now")`` validates and opens the new services first and
        interrupts a running turn (reason ``reconfigured``); if it raises, the old
        configuration, history and input keep running and nothing here changed. After the
        switch the follow-up window closes and the history is forgotten even when no
        setting changed. Live context and open scopes stay (Zuruf keeps them on
        ``apply`` and ``clear_history``); Fair sets none yet.
        """
        if self._closed:
            raise RuntimeError("The conversation is closed.")
        changes = await self.session.apply(project, when="now")
        self.session.close_follow_up()
        self.session.clear_history()
        await self.set_input(input_pause)
        return changes

    async def set_input(self, input_pause: str | None) -> None:
        """Pause the device's input with a reason, or resume it with ``None``."""
        if self._closed or self.device is None or input_pause == self.input_pause:
            return
        if input_pause is None:
            await self.device.resume_input()
        elif self.input_pause is None:
            await self.device.pause_input(input_pause)
        # Another reason while paused stays paused: no dial in between.
        self.input_pause = input_pause

    async def stop_answer(self) -> bool:
        """Stop a running answer (``stop_speech``); a listening turn goes on (#490).

        Interrupting ends the turn and cancels the device's ``speak()``, which stops the
        robot's playback; an interrupted answer opens no follow-up window. ``False``
        when no answer was running.
        """
        if self._closed or self.session.state not in (State.THINKING, State.SPEAKING):
            return False
        await self.session.interrupt(reason="manual")
        return True

    async def end_answer(self) -> bool:
        """End a reply in thinking or speaking before a dialog line or reset speaks (#492).

        Like ``stop_answer``, also while the turn is still transcribed or a typed turn
        starts (display ``thinking``): the pending answer is dropped and nothing of it is
        spoken. The interrupt waits until ``speak()`` returned, so the robot's speaker is
        free. ``False`` when no reply was running.
        """
        if self._closed:
            return False
        session = self.session
        if session.state != State.SPEAKING and session.display_state != DisplayState.THINKING:
            return False
        await session.interrupt(reason="manual")
        return True

    async def submit_text(self, text: str) -> bool:
        """A typed visitor message as a turn the robot answers aloud."""
        if self._closed:
            return False
        return await self.session.submit_text(text, source="operator") is not None

    def history(self) -> list[dict]:
        return [dict(message) for message in self.session.history]

    async def close(self) -> None:
        """Stop forwarding first, then close the session (which stops the device)."""
        if self._closed:
            return
        self._closed = True
        pump, self._pump = self._pump, None
        if pump is not None:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
        try:
            await asyncio.wait_for(self.session.close(), CLOSE_TIMEOUT_SECS)
        except Exception:
            logger.exception("Could not close the conversation session")
