"""Live NAOqi connection: health, autostart lease, speech, gestures and the microphone bridge.

The link owns NAOqi health, the attempted address, connection cancellation and the
autostart lease. It runs no conversation: ``Runtime`` opens the Zuruf session with a
``robot.device.Nao`` bound to this link (vschroeter/Zuruf#486). The microphone bridge is
``self.microphone``, a Zuruf audio source (``bridge_audio.NaoBridgeMicrophone``) that the
session reads and redials once the device is attached with ``attach_device``. The bridge
gives its microphone to one laptop socket only, so only that session reads it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from typing import TYPE_CHECKING, Any

from nao_fair.catalog import BINDING_MOTIONS
from nao_fair.compose import pronunciation
from nao_fair.models import Applied
from nao_fair.speech_text import NaoSpeechText

if TYPE_CHECKING:
    from nao_fair.runtime import Runtime

logger = logging.getLogger(__name__)

_SERVICE_WATCH_SECS = 2.0

_POST_GRACE_SECS = 1.0
"""How long a cut answer sentence waits for a post still on the qi worker."""

_STOP_GRACE_SECS = 1.5
"""How long a cut answer sentence waits for ``stopAll``. With the post grace this stays
below Zuruf's 3 s for ``speak()`` to return after its cancellation."""


class SpeechFailed(RuntimeError):
    """The robot did not speak an answer sentence to its end; the session's ``device_error``."""

_BUTTON_ATTR = {
    "front_head": "front_head",
    "middle_head": "middle_head",
    "rear_head": "back_head",
    "left_hand": "left_hand",
    "right_hand": "right_hand",
    "left_bumper": "left_bumper",
    "right_bumper": "right_bumper",
}

_TTS_LANGUAGES = {
    "de": "German",
    "en": "English",
    "fr": "French",
    "es": "Spanish",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
}


def nao_language(code: str) -> str:
    return _TTS_LANGUAGES.get(code, code)


async def _connect_with_retry(connect, *, timeout: float, retry_delay: float = 0.4):
    """Retry a transient NAOqi handshake disconnect within the connection deadline."""
    deadline = time.monotonic() + timeout
    for attempt in range(5):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("NAOqi-Verbindung hat zu lange gedauert.")
        try:
            return await asyncio.wait_for(asyncio.to_thread(connect), timeout=remaining)
        except RuntimeError as exc:
            if str(exc).strip().lower() != "disconnected" or attempt == 4:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("NAOqi-Verbindung hat zu lange gedauert.") from exc
            logger.warning("NAOqi disconnected during connection; retrying (%d/4)", attempt + 1)
            await asyncio.sleep(min(retry_delay * (attempt + 1), remaining))


class LiveLink:
    """One robot connection. It outlives the conversation session that uses it."""

    def __init__(self, runtime: Runtime, nao: Any, robot_name: str) -> None:
        self.runtime = runtime
        self.nao = nao
        self.robot_name = robot_name
        self._closing = False
        self._health: asyncio.Task | None = None
        self._service_watch: asyncio.Task | None = None
        self._bridge_port = 0
        self._bridge_token = ""
        self._address = ""
        self._lease_task: asyncio.Task | None = None
        self._lease_seq = 0
        self._assignment_seq = 0
        self._arm_change = None
        self.last_autostart_ack = None
        self.autostart_synced = False
        self._speech_lock = asyncio.Lock()
        self._speech_items: list[_QueuedSpeech] = []
        self._speech_current: str | None = None
        self._speech_epoch = 0
        self._speech_worker: asyncio.Task | None = None
        self._speech_cancel = asyncio.Event()
        """Set when queued speech is discarded: wakes a phrase that waits for an answer."""
        self._answer_deliveries = 0
        self._answer_quiet = asyncio.Event()
        """Set while no answer delivery (``Nao.speak``) runs; fixed phrases wait for it."""
        self._answer_quiet.set()
        self._scripted_owner: object | None = None
        self._scripted_quiet = asyncio.Event()
        """Set while no scripted line sounds; an answer sentence waits for it."""
        self._scripted_quiet.set()
        self._accompanying = False
        self._accompanying_token: object | None = None
        self.speech_text = NaoSpeechText()
        self._speech_speed = 100
        self._answer_owner: _AnswerSentence | None = None
        self._answer_stops = 0
        self._answer_cuts: set[asyncio.Future] = set()
        self._motion_epoch = 0
        self.microphone: Any = None
        self._device: Any = None
        self._bridge_ever_ready = False
        self._bound: list[tuple[Any, Any, Any]] = []
        self._button_epoch = 0

    @classmethod
    async def open(
        cls,
        *,
        runtime: Runtime,
        address: str,
        ports: list[int],
        bridge_port: int,
        bridge_token: str,
        applied: Applied,
    ) -> LiveLink:
        try:
            from naoqi_control import QI_CONNECT_TIMEOUT_SECS, NaoController
            from nao_fair.booth.nao.eyes import attach_eyes
        except Exception as exc:
            raise ConnectionError("NAOqi control is not available") from exc

        loop = asyncio.get_running_loop()

        def _connect() -> Any:
            nao = NaoController(address, ports, loop)
            attach_eyes(nao)
            return nao

        try:
            nao = await _connect_with_retry(_connect, timeout=QI_CONNECT_TIMEOUT_SECS)
        except Exception as exc:
            raise ConnectionError(f"NAOqi connection failed: {exc}") from exc

        link = cls(runtime, nao, nao.robot_name or "NAO")
        try:
            await link.begin_autostart(applied)
            await link._prepare(applied)
            link._bind_buttons()
            link._bridge_port = bridge_port
            link._bridge_token = bridge_token
            link._address = address
            link.open_microphone(applied)
            link._health = asyncio.create_task(link._watch_naoqi(), name="naoqi-health")
            link._service_watch = asyncio.create_task(link._watch_services(), name="service-watch")
        except Exception as exc:
            await link.close()
            if isinstance(exc, ConnectionError):
                raise
            raise ConnectionError(str(exc)) from exc
        return link

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._unbind_buttons()
        async with self._speech_lock:
            self._discard_queued_locked()
        # Nothing waits for the speaker any more: a waiting sentence finds the link closing.
        self._answer_quiet.set()
        self._scripted_quiet.set()
        health = self._health
        self._health = None
        if health is not None:
            health.cancel()
            await _quiet(health)
        watch = self._service_watch
        self._service_watch = None
        if watch is not None:
            watch.cancel()
            await _quiet(watch)
        await self._release_microphone()
        nao = self.nao
        if nao is None:
            return
        try:
            await nao.tts.stop_async()
        except Exception:
            logger.exception("Could not stop speech")
        try:
            await nao.motion.cancel()
        except Exception:
            logger.exception("Could not cancel gesture")
        try:
            await self.release_autostart()
        except Exception:
            logger.exception("Could not release autostart")
        try:
            await nao.close()
        except Exception:
            logger.exception("Could not close NAOqi")

    async def begin_autostart(self, applied: Applied) -> None:
        """Store the assignment, take the lease, then quiet the robot."""
        await self.hold_autostart(start_renewal=False)
        from nao_fair.robot.autostart import wait_lease_ack, write_lease
        held = await wait_lease_ack(self.nao, self._lease_seq)
        if held:
            await self._read_robot_armed(force=True)
        if self.runtime is not None:
            applied = self.runtime.applied
        try:
            self.autostart_synced = await self.sync_autostart(applied)
        except Exception:
            logger.exception("Could not push autostart")
            self.autostart_synced = False
        if self.autostart_synced and not held:
            self._lease_seq += 1
            await write_lease(self.nao, "hold", self._lease_seq)
            if not await wait_lease_ack(self.nao, self._lease_seq, timeout=10.0):
                raise RuntimeError("Der Autostart-Prozess hat die Steuerung nicht freigegeben.")
        self._lease_task = asyncio.create_task(self._renew_autostart(), name="autostart-lease")
        if self.nao is None:
            return
        try:
            await self.nao.tts.stop_async()
        except Exception:
            logger.exception("Could not stop speech before the session")
        try:
            await self.nao.motion.cancel()
        except Exception:
            logger.exception("Could not cancel a gesture before the session")

    async def sync_autostart(self, applied: Applied) -> bool:
        from nao_fair.robot.autostart import assignment_document, push_assignment

        self._assignment_seq += 1
        document = assignment_document(applied)
        if self._arm_change is not None:
            document["_expected_arm_change_id"] = self._arm_change
        self.autostart_synced = await push_assignment(self.nao, document, self._assignment_seq)
        return self.autostart_synced

    async def _read_robot_armed(self, *, force: bool = False) -> None:
        from nao_fair.robot.autostart import read_armed_state
        state = await read_armed_state(self.nao)
        if state is None:
            return
        if force or state["change"] != self._arm_change:
            if self.runtime is not None:
                self.runtime.adopt_robot_armed(state["armed"])
            self._arm_change = state["change"]

    async def hold_autostart(self, *, start_renewal: bool = True) -> None:
        if self._lease_task is not None:
            return
        self._lease_seq += 1
        from nao_fair.robot.autostart import wait_lease_ack, write_lease

        await write_lease(self.nao, "hold", self._lease_seq)
        if self.autostart_synced:
            if not await wait_lease_ack(self.nao, self._lease_seq, timeout=10.0):
                raise RuntimeError("Der Autostart-Prozess hat die Steuerung nicht freigegeben.")
            self.last_autostart_ack = time.monotonic()
        if start_renewal:
            self._lease_task = asyncio.create_task(self._renew_autostart(), name="autostart-lease")

    async def release_autostart(self) -> None:
        task = self._lease_task
        self._lease_task = None
        if task is not None:
            task.cancel()
            await _quiet(task)
        if self.nao is None:
            return
        from nao_fair.robot.autostart import write_lease

        self._lease_seq += 1
        await write_lease(self.nao, "release", self._lease_seq)

    async def _renew_autostart(self) -> None:
        from nao_fair.robot.autostart import LEASE_PERIOD_SECS, wait_lease_ack, write_lease

        try:
            while not self._closing:
                await asyncio.sleep(LEASE_PERIOD_SECS)
                if self._closing or self.nao is None:
                    return
                self._lease_seq += 1
                try:
                    await write_lease(self.nao, "hold", self._lease_seq)
                    if await wait_lease_ack(self.nao, self._lease_seq):
                        self.last_autostart_ack = time.monotonic()
                        await self._read_robot_armed()
                        if self.runtime is not None:
                            self.runtime.note_services(autostart_answering=True, answering=True)
                        if not self.autostart_synced and self.runtime is not None:
                            await self.runtime._push_autostart(self, notice=False)
                            self.autostart_synced = bool(self.runtime._autostart_synced)
                except Exception:
                    logger.exception("Could not renew the autostart lease; retrying")
        except asyncio.CancelledError:
            return

    async def on_applied(self, applied: Applied, screen: str) -> None:
        del screen
        self.use_pronunciation(applied)
        await self._prepare_audio(applied)
        # Microphone and speech recognition switches reach the session's device
        # (``Nao.pause_input``), not the bridge (vschroeter/Zuruf#487).

    def use_pronunciation(self, applied: Applied) -> None:
        """This robot's pronunciation rules from the applied snapshot (vschroeter/Zuruf#490)."""
        self.speech_text = NaoSpeechText(pronunciation(applied))

    async def on_audio_changed(self, applied: Applied) -> None:
        self._speech_speed = int(applied.speech_speed)

        def update() -> None:
            self.nao.audio.service.setOutputVolume(int(applied.volume))
            self.nao.tts.set_speed(int(applied.speech_speed))

        await self.nao.call_qi(update)

    def bridge_socket_open(self) -> bool:
        return self.microphone is not None and self.microphone.state == "ready"

    def bridge_readiness(self) -> bool | None:
        """True once the socket is up; False while the session redials a lost bridge.

        ``None`` while the first dial is still open, while the device's input is paused
        (microphone or speech recognition switched off; no loss), and while no session
        reads the bridge.
        """
        microphone = self.microphone
        state = None if microphone is None else microphone.state
        device = self._device
        if device is not None and getattr(device, "input_state", None) == "paused":
            return None
        if state == "ready":
            return True
        if device is None:
            return None
        if state in ("idle", "closed") or (state == "connecting" and not self._bridge_ever_ready):
            return None
        return False

    def autostart_answering(self) -> bool:
        last = self.last_autostart_ack
        return last is not None and time.monotonic() - last < 6.0

    # -- the microphone bridge as a Zuruf audio source

    def open_microphone(self, applied: Applied) -> Any:
        """The bridge source for this link's address. It dials only when it is read."""
        from nao_fair.robot.bridge_audio import NaoBridgeMicrophone

        if self.microphone is None:
            self.microphone = NaoBridgeMicrophone(
                self._address,
                self._bridge_port,
                self._bridge_token,
                on_change=self._bridge_changed,
            )
        return self.microphone

    def note_input_paused(self, paused: bool) -> None:
        """The device paused or resumed its input; resuming dials as a first dial again."""
        if paused:
            self._bridge_ever_ready = False
        if self._device is not None:
            self._publish_bridge()

    async def attach_device(self, device: Any) -> None:
        """Hand the bridge to a Zuruf device whose ``microphone()`` is ``self.microphone``.

        ``robot.device.Nao.start()`` calls it. Zuruf then redials a lost bridge; meanwhile
        only the device's input is lost (activation is refused with ``input_lost``) and
        the robot keeps speaking. Gestures, Armed and the lease stay with this link.
        ``close()`` sets the device unavailable, which ends a listening turn and the
        reading.
        """
        if self._closing:
            raise RuntimeError("The robot link is closed.")
        self._device = device
        self._bind_buttons()  # a new attachment: one fresh subscription per sensor
        self._publish_bridge()

    def detach_device(self, device: Any) -> None:
        if self._device is device:
            self._device = None
            if not self._closing:
                self._bind_buttons()  # phrases, gestures and dialogs keep their buttons
            self._publish_bridge()

    def _bridge_changed(self, state: str, detail: str) -> None:
        if state == "ready":
            self._bridge_ever_ready = True
        elif state == "lost":
            # The detail never holds the URL, so the token stays out of the log.
            logger.warning("Microphone bridge lost: %s", detail)
        if self._device is not None:
            self._publish_bridge()
            refresh = getattr(self._device, "refresh_eyes", None)
            if refresh is not None:
                refresh()

    def _publish_bridge(self) -> None:
        if self._closing or self.runtime is None:
            return
        note = getattr(self.runtime, "note_services", None)
        if note is not None:
            note(bridge_ready=self.bridge_readiness(), bridge=True)

    def bridge_status(self) -> dict:
        """What the bridge last reported: state, reason, version and dropped chunks."""
        microphone = self.microphone
        if microphone is None:
            return {"state": None, "detail": "", "version": None, "dropped_chunks": None}
        return {
            "state": microphone.state,
            "detail": microphone.detail,
            "version": microphone.bridge_version,
            "dropped_chunks": microphone.dropped_chunks,
        }

    async def _release_microphone(self) -> None:
        """Disconnect: the device goes unavailable, then the laptop socket closes.

        The robot's bridge process keeps running. A dial to this address that
        succeeds later is closed unread.
        """
        device, self._device = self._device, None
        if device is not None:
            try:
                await asyncio.wait_for(
                    device.set_available(False, "Der Roboter wurde getrennt."), timeout=3.0
                )
            except Exception:
                logger.exception("Could not mark the robot device unavailable")
        microphone = self.microphone
        if microphone is not None:
            await microphone.close()

    async def _watch_services(self) -> None:
        """Publish bridge readiness and whether the autostart process answers."""
        try:
            while not self._closing:
                await asyncio.sleep(_SERVICE_WATCH_SECS)
                if self._closing or self.runtime is None:
                    return
                self.runtime.note_services(
                    bridge_ready=self.bridge_readiness(),
                    autostart_answering=self.autostart_answering(),
                    bridge=True,
                    answering=True,
                )
        except asyncio.CancelledError:
            return

    async def say_answer(self, text: str) -> None:
        """Speak one answer sentence with ALTextToSpeech; return once the robot finished it.

        ``robot.device.Nao.speak`` calls it once per sentence (vschroeter/Zuruf#490), and
        returning is what tells Zuruf that the sentence sounded. So it waits for the
        ``say`` future to finish, not only for the post. ``text`` is the sentence as
        generated; the robot's pronunciation is applied here, once, to a copy.

        One speaker (vschroeter/Zuruf#492): a sentence waits until a scripted line that
        already sounds (fixed phrase, dialog line, announcement) has ended, and while it
        plays the answer owns the speaker. A dialog line or reset ends the answer through
        the session before it speaks (``Runtime``); fixed phrases wait for the whole
        answer (``answer_delivery``). A cancellation (interrupt, delivery
        timeout, session close) first waits, bounded, for a post still on its way, so no
        sentence starts after the stop, then stops the native playback if the answer
        still owns it, releases it and re-raises. The cut sentence's late completion is
        ignored. A failure raises ``SpeechFailed``, so the session ends the turn with
        ``device_error`` instead of confirming a sentence nobody heard: no post, an
        error future, the per-sentence limit, a ``stop_speech`` or the link closing.
        """
        from naoqi_control.qi import QiCall

        normalized = self.speech_text.apply(text)
        if not normalized.strip():
            return
        sentence = _AnswerSentence()
        stops = self._answer_stops
        post = asyncio.ensure_future(self._post_answer(normalized, sentence))
        try:
            future = await asyncio.shield(post)
            if future is None:
                raise SpeechFailed("Der Roboter konnte den Satz nicht beginnen.")
            await asyncio.wait_for(
                QiCall.wait(future, self.nao.call_qi, lambda: self._closing),
                self.sentence_seconds(normalized),
            )
            if self._closing:
                raise SpeechFailed("Die Verbindung zum Roboter wurde geschlossen.")
            if stops != self._answer_stops:
                raise SpeechFailed("Die Antwort wurde am Roboter gestoppt.")
            if await self._future_failed(future):
                raise SpeechFailed("Der Roboter konnte den Satz nicht sprechen.")
        except BaseException as exc:
            cut = asyncio.ensure_future(self._cut_answer(post, sentence))
            try:
                await asyncio.shield(cut)
            except asyncio.CancelledError:
                # Cancelled again (close after interrupt): the bounded cut still runs.
                self._answer_cuts.add(cut)
                cut.add_done_callback(self._answer_cuts.discard)
            if isinstance(exc, TimeoutError):
                raise SpeechFailed("Der Roboter hat den Satz nicht rechtzeitig beendet.") from exc
            raise
        if self._answer_owner is sentence:
            self._answer_owner = None

    def sentence_seconds(self, normalized: str) -> float:
        """The limit for one sentence: NAOqi's length estimate, stretched for slow speech."""
        from naoqi_control import say_timeout_secs

        return say_timeout_secs(normalized) * max(1.0, 100 / max(self._speech_speed, 1))

    async def _post_answer(self, normalized: str, sentence: _AnswerSentence):
        while True:
            await self._scripted_quiet.wait()  # a scripted line that sounds goes first
            async with self._speech_lock:
                if self._closing or sentence.cut:
                    return None
                if not self._scripted_quiet.is_set():
                    continue
                future = await self._post_say_locked(normalized, "plain")
                if future is not None:
                    self._answer_owner = sentence
                break
        if sentence.cut and self._answer_owner is sentence:
            # Cut while the post was on the qi worker: stop it now that it started.
            self._answer_owner = None
            await self._stop_answer_tts()
        return future

    async def _cut_answer(self, post: asyncio.Future, sentence: _AnswerSentence) -> None:
        """Stop a cut sentence at most once, within ``ANSWER_CUT_SECS`` in all."""
        sentence.cut = True
        try:
            await asyncio.wait_for(asyncio.shield(post), _POST_GRACE_SECS)
        except Exception:
            pass  # still posting (its own tail stops it) or failed: nothing plays
        if self._answer_owner is not sentence:
            return  # never started, already stopped, or another line has the speaker
        self._answer_owner = None
        await self._stop_answer_tts()

    async def _stop_answer_tts(self) -> None:
        try:
            await asyncio.wait_for(self._stop_tts(), _STOP_GRACE_SECS)
        except Exception:
            logger.exception("Could not stop the answer speech")

    async def _future_failed(self, future: object) -> bool:
        has_error = getattr(future, "hasError", None)
        if not callable(has_error):
            return False
        try:
            return bool(await self.nao.call_qi(has_error))
        except Exception:
            return False

    async def read_dialog_position(self) -> dict | None:
        from nao_fair.robot.autostart import POSITION

        def read() -> dict | None:
            try:
                raw = self.nao.session.service("ALMemory").getData(POSITION)
            except Exception:
                return None
            if not isinstance(raw, str) or not raw.strip():
                return None
            try:
                data = json.loads(raw)
            except ValueError:
                return None
            if not isinstance(data, dict) or not data.get("line_id"):
                return None
            return data

        try:
            return await self.nao.call_qi(read)
        except Exception:
            logger.exception("Could not read the dialog position")
            return None

    async def write_dialog_position(self, position: dict | None) -> None:
        from nao_fair.robot.autostart import POSITION, POSITION_SEQ

        payload = "" if not position else json.dumps(position)
        seq = 0 if not position else int(position.get("seq") or 0)

        def write() -> None:
            memory = self.nao.session.service("ALMemory")
            memory.insertData(POSITION, payload)
            memory.raiseEvent(POSITION_SEQ, seq)

        await self.nao.call_qi(write)

    async def speak_dialog_line(
        self, text: str, delivery: str, motion: str | None, on_started, current=None
    ) -> bool:
        """Cut queued and sounding phrases, then speak one dialog line; ``False`` if not.

        ``Runtime`` has already ended a running answer through the session. ``current()``
        is asked under the speech lock right before the post: a line that a newer press or
        a reset replaced meanwhile says nothing and calls no ``on_started``, so it can
        never move the dialog position. Returns once the words ended (an accompanying
        motion may go on), which is where next-line yield ends.
        """
        from naoqi_control import say_timeout_secs
        from naoqi_control.qi import QiCall

        normalized = await self._normalized(text)
        if self._closing or (current is not None and not current()):
            return False
        async with self._scripted_line("dialog") as heard:
            token = self._begin_accompanying(delivery, motion)
            if delivery == "motion" and motion:
                await self.stop_motion()
                self._start_line_motion(motion)
            async with self._speech_lock:
                if self._closing or (current is not None and not current()):
                    self._end_accompanying(token)
                    return False
                self._discard_queued_locked()
                await self._stop_tts()
                claim = self._claim_speaker_locked()
                future = await self._post_say_locked(normalized, delivery)
            if future is None:
                self._release_speaker(claim)
                self._end_accompanying(token)
                raise RuntimeError("could not start the line")
            heard.text = text
            try:
                await on_started()
                await asyncio.wait_for(
                    QiCall.wait(future, self.nao.call_qi, lambda: self._closing),
                    say_timeout_secs(normalized),
                )
            except TimeoutError:
                await self.stop_speech()
            finally:
                self._release_speaker(claim)
                self._end_accompanying(token)
        return True

    async def hush_for_reset(self) -> None:
        """Stop a dialog line and a fixed phrase; ``Runtime`` interrupts a conversation reply.

        A Bewegung gesture is left running. The conversation stays up.
        """
        if self._accompanying:
            self._accompanying = False
            self._accompanying_token = None
            # stopMove ends the keyframes. Cancelling the gesture would skip
            # the return to the start pose and leave the chain stiff.
            await self.nao.motion.stop()
        await self.stop_speech()

    async def speak_announcement(self, text: str) -> None:
        """Say reset words immediately, then let fixed phrases wait behind them."""
        key = f"announcement:{time.monotonic_ns()}"
        async with self._speech_lock:
            if self._closing:
                return
            item = _QueuedSpeech(key, text, "plain", None, source="announcement")
            self._speech_items.append(item)
            self._ensure_speech_worker_locked()
        await item.done.wait()
        if item.error is not None:
            raise item.error

    # -- one speaker: answers, scripted lines and the session (vschroeter/Zuruf#492)

    @contextlib.contextmanager
    def answer_delivery(self) -> Iterator[None]:
        """``Nao.speak`` runs: fixed phrases and announcements wait until it returns."""
        self._answer_deliveries += 1
        self._answer_quiet.clear()
        try:
            yield
        finally:
            self._answer_deliveries -= 1
            if not self._answer_deliveries:
                self._answer_quiet.set()

    def _claim_speaker_locked(self) -> object:
        """A scripted line posts now: answer sentences wait until it is released."""
        claim = object()
        self._scripted_owner = claim
        self._scripted_quiet.clear()
        return claim

    def _release_speaker(self, claim: object) -> None:
        """The line's words ended; a line that cut it holds the speaker on."""
        if self._scripted_owner is claim:
            self._scripted_owner = None
            self._scripted_quiet.set()

    @contextlib.asynccontextmanager
    async def _scripted_line(self, source: str) -> AsyncIterator[_HeardLine]:
        """Tell the session the robot speaks a line of its own; what sounded enters its history.

        With a session open, ``session.external_speech`` blocks audio turns (activation,
        follow-up) while the line sounds and makes the display state ``speaking``. The
        caller sets ``heard.text`` to the line as written once its words started (the
        post); when the block ends that text enters Zuruf's history as an assistant line
        with ``source`` (owner decision on vschroeter/Zuruf#492). NAOqi reports no word
        progress, so a line cut after its post counts whole, like an answer's sentence in
        progress; one cut or replaced before its post leaves nothing. Without a session
        the runtime's state shows ``speaking`` itself while it was idle, and no history
        takes the line.
        """
        heard = _HeardLine()
        line = await self._enter_external_speech(source)
        held = False
        if line is None:
            held = self._hold_speaking_state()
        try:
            yield heard
        finally:
            if line is not None:
                line.text = heard.text
                await line.__aexit__(None, None, None)
            elif held:
                self._release_speaking_state()

    async def _enter_external_speech(self, source: str) -> Any:
        device = self._device
        if device is None or self._closing:
            return None
        try:
            # No text until the words start: a line replaced before its post leaves none.
            line = device.session.external_speech(source=source, text=None)
            await line.__aenter__()
        except RuntimeError:  # not open in a session, or the session closes
            return None
        return line

    def _hold_speaking_state(self) -> bool:
        runtime = self.runtime
        if runtime is None or not hasattr(runtime, "note_state"):
            return False
        with runtime.lock:
            idle = runtime.conversation_state == "idle"
        if idle:
            runtime.note_state("speaking")
        return idle

    def _release_speaking_state(self) -> None:
        with self.runtime.lock:
            speaking = self.runtime.conversation_state == "speaking"
        if speaking:
            self.runtime.note_state("idle")

    async def _wait_for_answer(self, epoch: int) -> bool:
        """Wait until no answer is delivered; ``False`` once the phrase was discarded."""
        while not self._answer_quiet.is_set():
            if epoch != self._speech_epoch or self._closing:
                return False
            waiters = [
                asyncio.ensure_future(self._answer_quiet.wait()),
                asyncio.ensure_future(self._speech_cancel.wait()),
            ]
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    waiter.cancel()
        return epoch == self._speech_epoch and not self._closing

    def _begin_accompanying(self, delivery: str, motion: str | None) -> object | None:
        if delivery != "motion" or not motion:
            return None
        token = object()
        self._accompanying = True
        self._accompanying_token = token
        return token

    def _end_accompanying(self, token: object | None) -> None:
        if token is not None and self._accompanying_token is token:
            self._accompanying = False
            self._accompanying_token = None

    async def _normalized(self, text: str) -> str:
        return self.speech_text.apply(text)

    async def _post_say_locked(self, normalized: str, delivery: str):
        from naoqi_control.qi import QiCall

        self._answer_owner = None  # every post takes the speaker; say_answer claims it after

        if delivery == "animated":
            return await self.nao.call_qi(
                lambda: QiCall.start(self.nao.session.service("ALAnimatedSpeech"), "say", normalized)
            )
        return await self.nao.call_qi(self.nao.tts._post_say, normalized)

    def _start_line_motion(self, motion: str) -> None:
        body = self.nao.motion
        if motion == "wave_left":
            body.wave(["left"])
        elif motion == "wave_right":
            body.wave(["right"])
        elif motion == "nod":
            body.nod()
        elif motion == "shake":
            body.shake()

    async def speak(
        self,
        text: str,
        action_key: str | None = None,
        *,
        delivery: str = "plain",
        motion: str | None = None,
    ) -> None:
        """Speak ``text`` after earlier text-speak actions.

        A repeated ``action_key`` is dropped while that action is playing or
        already waiting. Different keys stay in order. Omitting the key treats
        the phrase itself as the action. Delivery waits its turn with the words.
        """
        key = action_key or f"phrase:{text}"
        async with self._speech_lock:
            if self._closing:
                return
            if key == self._speech_current or any(item.key == key for item in self._speech_items):
                return
            item = _QueuedSpeech(key, text, delivery, motion)
            self._speech_items.append(item)
            self._ensure_speech_worker_locked()
        await item.done.wait()
        if item.error is not None:
            raise item.error

    def _ensure_speech_worker_locked(self) -> None:
        worker = self._speech_worker
        if worker is None or worker.done():
            self._speech_worker = asyncio.create_task(self._drain_speech(), name="speak-queue")

    async def _drain_speech(self) -> None:
        while not self._closing:
            async with self._speech_lock:
                if self._closing or not self._speech_items:
                    self._speech_current = None
                    self._speech_worker = None
                    return
                item = self._speech_items.pop(0)
                self._speech_current = item.key
                epoch = self._speech_epoch
            try:
                await self._speak_queued(item.text, epoch, item.delivery, item.motion, source=item.source)
            except Exception as exc:
                item.error = exc
            finally:
                async with self._speech_lock:
                    if self._speech_current == item.key:
                        self._speech_current = None
                item.done.set()

    async def _speak_queued(
        self,
        text: str,
        epoch: int,
        delivery: str = "plain",
        motion: str | None = None,
        *,
        source: str = "phrase",
    ) -> None:
        """Speak one queued phrase or announcement once no answer is delivered.

        It waits for the session's answer (``answer_delivery``) without holding the
        queue's lock, so a stop or a dialog line still discards it; then it speaks inside
        ``_scripted_line``. An answer that starts meanwhile waits for its words.
        """
        from naoqi_control import say_timeout_secs
        from naoqi_control.qi import QiCall

        normalized = await self._normalized(text)
        async with self._speech_lock:
            if epoch != self._speech_epoch or self._closing:
                return
        if not await self._wait_for_answer(epoch):
            return
        async with self._scripted_line(source) as heard:
            token = self._begin_accompanying(delivery, motion)
            if delivery == "motion" and motion:
                self._start_line_motion(motion)
            async with self._speech_lock:
                if epoch != self._speech_epoch or self._closing:
                    self._end_accompanying(token)
                    return
                claim = self._claim_speaker_locked()
                future = await self._post_say_locked(normalized, delivery)
            if future is None:
                self._release_speaker(claim)
                self._end_accompanying(token)
                return
            heard.text = text
            try:
                await asyncio.wait_for(
                    QiCall.wait(future, self.nao.call_qi, lambda: self._closing),
                    say_timeout_secs(normalized),
                )
            except TimeoutError:
                await self.stop_speech()
            finally:
                self._release_speaker(claim)
                self._end_accompanying(token)

    def _discard_queued_locked(self) -> None:
        self._speech_epoch += 1
        cancel, self._speech_cancel = self._speech_cancel, asyncio.Event()
        cancel.set()
        pending = self._speech_items
        self._speech_items = []
        self._speech_current = None
        for item in pending:
            item.done.set()

    async def stop_speech(self) -> None:
        """Stop everything the robot says now: queued phrases and the native playback.

        ``Runtime`` interrupts a running answer through the session first; an answer
        sentence that still finds itself stopped here fails instead of going on with the
        next sentence.
        """
        async with self._speech_lock:
            self._discard_queued_locked()
            self._answer_stops += 1
            self._answer_owner = None
            await self._stop_tts()

    async def _stop_tts(self) -> None:
        await self.nao.tts.stop_async()

    async def execute_motion(self, motion: str) -> None:
        if motion not in BINDING_MOTIONS:
            raise ValueError("unsupported motion")
        body = self.nao.motion
        if motion == "wave_left":
            await body.wave_and_wait(["left"])
        elif motion == "wave_right":
            await body.wave_and_wait(["right"])
        elif motion == "nod":
            await body.nod_and_wait()
        elif motion == "shake":
            await body.shake_and_wait()
        elif motion == "sit":
            await self._sit_and_relax()
        elif motion == "stand":
            await body.go_to_posture("Stand")

    async def _sit_and_relax(self) -> None:
        """Post the sit without blocking NAOqi health checks, then relax."""
        from naoqi_control.qi import QiCall

        epoch = self._motion_epoch
        body = self.nao.motion
        await body.set_stiffness("Body", 1.0)
        if self._closing or epoch != self._motion_epoch:
            return

        def start():
            posture = self.nao.session.service("ALRobotPosture")
            return QiCall.start(posture, "goToPosture", "Sit", 0.5)

        future = await self.nao.call_qi(start, timeout=5.0)
        if future is not None:
            await asyncio.wait_for(
                QiCall.wait(future, self.nao.call_qi, lambda: self._closing or epoch != self._motion_epoch),
                timeout=45.0,
            )
            if self._closing or epoch != self._motion_epoch:
                return
            value = getattr(future, "value", None)
            if callable(value) and await self.nao.call_qi(value, timeout=5.0) is False:
                raise RuntimeError("Der Roboter konnte sich nicht hinsetzen.")
        if self._closing or epoch != self._motion_epoch:
            return
        posture = await self.nao.call_qi(
            lambda: self.nao.session.service("ALRobotPosture").getPosture(), timeout=5.0,
        )
        if self._closing or epoch != self._motion_epoch:
            return
        if posture not in ("Sit", "SitRelax"):
            raise RuntimeError("Der Roboter hat die Sitzposition nicht erreicht.")
        await body.set_stiffness("Body", 0.0)

    async def stop_motion(self) -> None:
        self._motion_epoch += 1
        await self.nao.motion.stop()
        await self.nao.motion.cancel()

    async def _prepare(self, applied: Applied) -> None:
        await self.nao.prepare(
            volume=int(applied.volume),
            speech_speed=int(applied.speech_speed),
            posture=applied.posture,
        )
        await self._prepare_audio(applied)
        self.use_pronunciation(applied)

    async def _prepare_audio(self, applied: Applied) -> None:
        volume = int(applied.volume)
        speed = int(applied.speech_speed)
        language = nao_language(applied.tts_language)
        self._speech_speed = speed

        def _apply() -> None:
            self.nao.audio.service.setOutputVolume(volume)
            self.nao.tts.set_speed(speed)
            self.nao.tts.set_language(language)

        await self.nao.call_qi(_apply)

    def _bind_buttons(self) -> None:
        """Subscribe every sensor once; an earlier subscription of this link is removed first.

        Called when the link opens and again whenever the attached device changes, so a
        reconnect or a reopened session never leaves a second callback behind. The
        callbacks only report raw down/up; ``Runtime`` classifies and maps them.
        """
        self._unbind_buttons()
        if getattr(self.nao, "buttons", None) is None:
            return
        self._button_epoch += 1
        epoch = self._button_epoch
        for sensor_id, attr in _BUTTON_ATTR.items():
            button = getattr(self.nao.buttons, attr)
            down, up = self._on_down(sensor_id, epoch), self._on_up(sensor_id, epoch)
            button.on_pressed(down)
            button.on_released(up)
            self._bound.append((button, down, up))

    def _unbind_buttons(self) -> None:
        bound, self._bound = self._bound, []
        for button, down, up in bound:
            for name, callback in (("_on_pressed_callbacks", down), ("_on_released_callbacks", up)):
                callbacks = getattr(button, name, None)
                if callbacks is not None and callback in callbacks:
                    callbacks.remove(callback)
        # A callback that was already scheduled finds a newer epoch and does nothing.
        self._button_epoch += 1

    def _on_down(self, sensor_id: str, epoch: int):
        async def callback() -> None:
            if self._closing or epoch != self._button_epoch:
                return
            self.runtime.note_sensor_down(sensor_id)

        return callback

    def _on_up(self, sensor_id: str, epoch: int):
        async def callback() -> None:
            if self._closing or epoch != self._button_epoch:
                return
            self.runtime.note_sensor_up(sensor_id)

        return callback

    async def _watch_naoqi(self) -> None:
        # One timed-out probe is the worker being busy (a posture move), not a
        # dead link. Several in a row means robotName() is not coming back.
        misses = 0
        try:
            while not self._closing:
                await asyncio.sleep(2)
                if self._closing:
                    return
                try:
                    await self.nao.call_qi(
                        lambda: self.nao.session.service("ALSystem").robotName(),
                        timeout=3,
                    )
                except TimeoutError:
                    misses += 1
                    if misses < 3 or self._closing:
                        continue
                    self.runtime.fail_disconnect("NAOqi link dropped: health check timed out")
                    return
                except Exception as exc:
                    if not self._closing:
                        self.runtime.fail_disconnect(f"NAOqi link dropped: {exc}")
                    return
                else:
                    misses = 0
        except asyncio.CancelledError:
            return


class _AnswerSentence:
    """One answer sentence's claim on the speaker; ``cut`` once its answer was cut."""

    __slots__ = ("cut",)

    def __init__(self) -> None:
        self.cut = False


class _HeardLine:
    """What of a scripted line sounded: its text as written once posted, else ``None``."""

    def __init__(self) -> None:
        self.text: str | None = None


class _QueuedSpeech:
    def __init__(
        self,
        key: str,
        text: str,
        delivery: str = "plain",
        motion: str | None = None,
        *,
        source: str = "phrase",
    ) -> None:
        self.key = key
        self.text = text
        self.delivery = delivery
        self.motion = motion
        self.source = source
        """``phrase`` (a fixed phrase or test speech) or ``announcement`` (a dialog reset)."""
        self.done = asyncio.Event()
        self.error: BaseException | None = None


async def _quiet(task: asyncio.Task) -> None:
    try:
        await task
    except (asyncio.CancelledError, Exception):
        return
