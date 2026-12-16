"""The robot's microphone bridge as a Zuruf audio source.

``NaoBridgeMicrophone`` is a ``zuruf.WebSocketAudioSource`` for one robot address.
Each ``stream()`` dials the bridge once and checks the bridge contract
(``nao-websocket-bridge-protocol``): the ``audio_format`` announcement comes before
any audio and must be the front microphone's 16 kHz mono PCM16; every audio block
holds whole samples. A refused, failed, silent or closed connection, a broken
contract and a bridge that released its microphone raise ``AudioSourceLost``. The
Zuruf session that reads the source then reports it unavailable, ends a listening
turn and dials again with its own backoff; this module has no redial loop.

Capture that the operator switched off is not a loss: the stream holds no socket
and waits, without reports. ``close()`` (robot disconnect) shuts the laptop's socket
at once and ends every stream; a dial that succeeds afterwards is closed unread. The
bridge process on the robot keeps running.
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

BridgeState = Literal["disabled", "connecting", "ready", "lost", "closed"]
"""``disabled``: capture is off, no socket. ``connecting``: dialing or waiting for
the format. ``ready``: the format arrived, audio flows. ``lost``: the last connection
failed; the reader dials again. ``closed``: the robot was disconnected."""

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
        capture_enabled: bool = True,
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
        self.state: BridgeState = "connecting" if capture_enabled else "disabled"
        self.detail = ""
        self.bridge_version: str | None = None
        self.dropped_chunks: int | None = None
        self.subscribed: bool | None = None
        self._on_change = on_change
        self._capture = capture_enabled
        self._closed = False
        self._wake = asyncio.Event()

    def __repr__(self) -> str:
        # The URL may carry the bridge token.
        return f"NaoBridgeMicrophone({self.host}:{self.port}, {self.state})"

    @property
    def capture_enabled(self) -> bool:
        return self._capture

    @property
    def closed(self) -> bool:
        return self._closed

    def set_capture(self, enabled: bool) -> None:
        """Switch capture on or off. Off drops the socket without reporting a loss."""
        if self._closed or enabled == self._capture:
            return
        self._capture = enabled
        self._set_state("connecting" if enabled else "disabled", "")
        self._wake.set()

    def close(self) -> None:
        """Robot disconnect: drop the laptop socket now and end every stream."""
        if self._closed:
            return
        self._closed = True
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
        while not self._closed:
            if not self._capture:
                self._wake.clear()
                await self._wake.wait()
                continue
            # Capture switched off mid-connection ends the connection, not the stream:
            # the socket is closed and the next connection starts without leftovers.
            async for block in self._one_connection():
                yield block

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
                    return  # closed or capture off; the finally closes the socket
                try:
                    block = step.result()
                except StopAsyncIteration:
                    return
                except AudioSourceLost as error:
                    if self._closed or not self._capture:
                        return
                    self._set_state("lost", error.detail)
                    raise
                if self._closed or not self._capture:
                    return
                if len(block) % BRIDGE_FORMAT.frame_bytes:
                    # Never pass half a sample on: it would shift every later sample.
                    detail = "The bridge sent a PCM16 block with an odd byte count."
                    self._set_state("lost", detail)
                    raise AudioSourceLost(detail)
                yield block
        finally:
            stop.cancel()
            if step is not None and not step.done():
                # Cancelling the pending read closes the socket inside Zuruf's stream.
                step.cancel()
                await asyncio.gather(step, return_exceptions=True)
            await inner.aclose()

    def _set_state(self, state: BridgeState, detail: str) -> None:
        if self._closed and state != "closed":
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
