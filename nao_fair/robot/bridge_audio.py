"""The robot's microphone bridge as a Zuruf audio source.

``NaoBridgeMicrophone`` is a ``zuruf.WebSocketAudioSource`` for one robot address.
Each ``stream()`` dials the bridge once and checks the bridge contract
(``nao-websocket-bridge-protocol``): the ``audio_format`` announcement comes before
any audio and must be the front microphone's 16 kHz mono PCM16; every audio block
holds whole samples. A refused, failed, silent or closed connection, a broken
contract and a bridge that released its microphone raise ``AudioSourceLost``. The
Zuruf session that reads the source then reports the device's input lost (the device
keeps speaking), ends a listening turn and dials again with its own backoff; this
module has no redial loop.

A microphone the operator switched off is not this module's business: the device
pauses its input (``ZurufDevice.pause_input``), Zuruf stops reading, and the stream's
end closes the socket without a loss (state ``idle``) (vschroeter/Zuruf#487).
``close()`` (robot disconnect) shuts the laptop's socket at once and ends every
stream; a dial that succeeds afterwards is closed unread. The bridge process on the
robot keeps running.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from typing import Literal

from nao_websocket_bridge_protocol import (
    CHANNELS,
    SAMPLE_RATE,
    validate_audio_format,
    websocket_url,
)
from zuruf import AudioFormat, AudioSourceLost, WebSocketAudioSource

logger = logging.getLogger(__name__)

BridgeState = Literal["idle", "connecting", "ready", "lost", "closed"]
"""``idle``: the reader stopped (paused input, closed session), no socket.
``connecting``: not read yet, dialing or waiting for the format. ``ready``: the format arrived, audio
flows. ``lost``: the last connection failed; the reader dials again. ``closed``: the
robot was disconnected."""

BRIDGE_FORMAT = AudioFormat(SAMPLE_RATE, CHANNELS, "int16")


class NaoBridgeMicrophone(WebSocketAudioSource):
    """The microphone bridge of the robot at ``host``, for one robot connection.

    ``on_change(state, detail)`` hears every state change; ``detail`` is a short
    reason without the token. ``bridge_version``, ``dropped_chunks`` and
    ``subscribed`` come from the bridge's ``status`` messages.
    """

    def __init__(
        self,
        host: str,
        port: int,
        token: str = "",
        *,
        on_change: Callable[[BridgeState, str], None] | None = None,
        connect_timeout_seconds: float = 5.0,
        receive_timeout_seconds: float = 5.0,
    ) -> None:
        super().__init__(
            websocket_url(host, port, token),
            connect_timeout_seconds=connect_timeout_seconds,
            receive_timeout_seconds=receive_timeout_seconds,
        )
        self.host = host
        self.port = port
        self.state: BridgeState = "connecting"
        self.detail = ""
        self.bridge_version: str | None = None
        self.dropped_chunks: int | None = None
        self.subscribed: bool | None = None
        self._on_change = on_change
        self._wake = asyncio.Event()

    def __repr__(self) -> str:
        # The URL may carry the bridge token.
        return f"NaoBridgeMicrophone({self.host}:{self.port}, {self.state})"

    async def close(self) -> None:
        """Robot disconnect: drop the laptop socket now and end every stream."""
        was_closed = self.closed
        await super().close()
        if was_closed:
            return
        self._set_state("closed", "")
        self._wake.set()

    # -- the bridge contract

    def read_format(self, message: dict) -> AudioFormat | None:
        if message.get("type") != "audio_format":
            if "sample_rate" in message:
                raise ValueError("a format without type audio_format")
            return None
        validate_audio_format(message)
        self._set_state("ready", "")
        return BRIDGE_FORMAT

    def on_message(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "audio_format":
            # A second announcement may repeat the format, never change it.
            try:
                validate_audio_format(message)
            except ValueError as error:
                raise AudioSourceLost(f"The bridge changed its format: {error}") from error
        elif kind == "status":
            self._note_status(message)
        else:
            logger.debug("NAO bridge message of type %r ignored", kind)

    def _note_status(self, message: dict) -> None:
        version = message.get("version")
        if isinstance(version, str) and version.strip():
            self.bridge_version = version.strip()
        dropped = message.get("dropped_chunks")
        if isinstance(dropped, int) and not isinstance(dropped, bool):
            previous = self.dropped_chunks
            self.dropped_chunks = dropped
            if previous is not None and dropped > previous:
                logger.warning("NAO bridge dropped %d chunks (%d in all)", dropped - previous, dropped)
        subscribed = message.get("subscribed")
        if isinstance(subscribed, bool):
            self.subscribed = subscribed
            if not subscribed:
                raise AudioSourceLost("The bridge released the robot's microphone.")

    # -- streaming

    async def stream(self) -> AsyncIterator[bytes]:
        """Blocks of whole PCM16 samples from one connection; see the module."""
        try:
            while not self.closed:
                async for block in self._one_connection():
                    yield block
        finally:
            # The reader stopped (paused input, session closed): no socket, no loss.
            if self.state != "lost":
                self._set_state("idle", "")

    async def _one_connection(self) -> AsyncIterator[bytes]:
        self._set_state("connecting", "")
        self._wake.clear()
        inner = super().stream()
        stop = asyncio.ensure_future(self._wake.wait())
        step: asyncio.Future | None = None
        try:
            while True:
                step = asyncio.ensure_future(anext(inner))
                await asyncio.wait({step, stop}, return_when=asyncio.FIRST_COMPLETED)
                if not step.done():
                    return  # closed; the finally closes the socket
                try:
                    block = step.result()
                except StopAsyncIteration:
                    return
                except AudioSourceLost as error:
                    if self.closed:
                        return
                    self._set_state("lost", error.detail)
                    raise
                if self.closed:
                    return
                yield block
        finally:
            stop.cancel()
            if step is not None and not step.done():
                # Cancelling the pending read closes the socket inside Zuruf's stream.
                step.cancel()
                await asyncio.gather(step, return_exceptions=True)
            await inner.aclose()

    def _set_state(self, state: BridgeState, detail: str) -> None:
        if self.closed and state != "closed":
            return
        if state == self.state and detail == self.detail:
            return
        self.state, self.detail = state, detail
        if self._on_change is not None:
            try:
                self._on_change(state, detail)
            except Exception:
                logger.exception("NAO bridge state handler failed")


__all__ = ["BRIDGE_FORMAT", "BridgeState", "NaoBridgeMicrophone"]
