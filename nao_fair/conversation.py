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
from collections.abc import Awaitable, Callable
from typing import Any

from zuruf import Credentials, SessionEvent, ZurufDevice, ZurufProject, ZurufSession

logger = logging.getLogger(__name__)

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
    "external_speech_ended",
    "command",
    "configuration_applied",
)
"""The kinds Fair follows; audio and level meters stay out of the queue."""

CLOSE_TIMEOUT_SECS = 10.0


async def open_zuruf_session(
    project: ZurufProject, credentials: Credentials, device: ZurufDevice
) -> ZurufSession:
    return await ZurufSession.open(project, credentials=credentials, device=device)


class Conversation:
    """One open ``ZurufSession`` and the task that forwards its events."""

    def __init__(
        self, session: ZurufSession, on_event: Callable[[Conversation, SessionEvent], None]
    ) -> None:
        self.session = session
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
    ) -> Conversation:
        session = await opener(project, credentials, device)
        conversation = cls(session, on_event)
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
        """End the running turn and the follow-up window; ``clear`` also forgets."""
        if self._closed:
            return
        await self.session.interrupt(reason="manual")
        self.session.close_follow_up()
        if clear:
            self.session.clear_history()

    async def interrupt_reply(self) -> None:
        """Stop the answer and listen again (a dialog reset during a reply)."""
        if self._closed:
            return
        await self.session.interrupt(reason="manual")
        await self.session.activate()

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
