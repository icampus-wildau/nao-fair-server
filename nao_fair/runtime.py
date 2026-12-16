"""One long-running fair: connection, applied configuration, and the event picture."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from zuruf import ERROR_MESSAGES, Credentials, SessionEvent, ZurufProject, ZurufSession

from nao_fair.catalog import SENSOR_IDS
from nao_fair.compose import (
    compose_project,
    enabled_replacements,
    project_credentials,
    prompt_sections,
)
from nao_fair.conversation import (
    MICROPHONE_OFF,
    Conversation,
    SessionOpener,
    input_pause,
    open_zuruf_session,
)
from nao_fair.dialog import active_dialog, dialog_dict, line_ids, position_for, reconcile, step
from nao_fair.events import EventHub
from nao_fair.models import (
    Applied,
    Connection,
    InteractionsDraft,
    LlmDraft,
    RobotDraft,
    GestureBinding,
    ScenarioWrite,
)
from nao_fair.secrets import SecretStore
from nao_fair.store import Store
from nao_fair.test_driver import TestDriver
from nao_fair.touch import DOUBLE_SECS, LONG_SECS, TouchClassifier

logger = logging.getLogger(__name__)


_OPEN_WAIT_SECS = 20.0
"""How long an action waits for a session that is still opening, and teardown for its end."""

_NO_CONVERSATION = "Das Gespräch ist nicht verfügbar."


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err["loc"])
        message = err["msg"].removeprefix("Value error, ")
        parts.append(f"{loc}: {message}" if loc else message)
    return "; ".join(parts)


class Runtime:
    def __init__(
        self,
        store: Store,
        secrets: SecretStore,
        *,
        driver: TestDriver | None = None,
        bridge_port: int = 8765,
        nao_ports: list[int] | None = None,
        bridge_token: str = "",
        open_session: SessionOpener | None = None,
        prepare_project: Callable[[ZurufProject], ZurufProject] | None = None,
    ) -> None:
        applied, active = store.load_runtime()
        if applied is None:
            raise RuntimeError("applied configuration is missing")
        self.store = store
        self.started_at = _iso()
        self.secrets = secrets
        self.driver = driver
        self.bridge_port = bridge_port
        self.nao_ports = list(nao_ports or [9559, 9561])
        self.bridge_token = bridge_token
        self.hub = EventHub()
        self.lock = threading.Lock()
        self.connection = Connection(
            state="disconnected", address=None, name=None, failure=None
        )
        self.known_robots = store.load_known_robots()
        self.conversation_state = "idle"
        self.transcript: list[dict[str, str]] = []
        self.applied = applied
        self.active_setup_id = active
        raw_snapshot = store.meta_get("prompt_snapshot")
        raw_content = store.meta_get("applied_content")
        self.applied_content = (json.loads(raw_content) if raw_content is not None
                                else self._content_snapshot(applied))
        if raw_snapshot is None:
            self.prompt_snapshot = prompt_sections(store, applied, "{robot_name}")
        else:
            self.prompt_snapshot = json.loads(raw_snapshot)
        if raw_snapshot is None or raw_content is None:
            store.save_runtime(applied, active, self.prompt_snapshot, self.applied_content)
        self._generation = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._link: Any = None
        # The robot's conversation: at most one open session, or one being opened.
        # Connection and session lifetimes are separate (vschroeter/Zuruf#486).
        self._open_session: SessionOpener = open_session or open_zuruf_session
        # Test seam: tests swap the cloud services in every project the session gets,
        # when it opens and on Apply. Production passes the composed project unchanged.
        self._prepare_project = prepare_project or (lambda project: project)
        self._conversation: Conversation | None = None
        self._conversation_task: asyncio.Task | None = None
        self._mirrored: list[tuple[str, str]] = []
        # The operator channel follows the open session (vschroeter/Zuruf#493): listeners get
        # the session or None; windows see only an opaque id (`zuruf.session`, picture).
        self.session_listeners: list[Callable[[ZurufSession | None], None]] = []
        self.zuruf_session: dict[str, str] | None = None
        # One Apply at a time: the revision check, the session switch and the commit.
        self._apply_lock = asyncio.Lock()
        self.browser_test: Any = None
        self._operator_disconnect = False
        self._autostart_synced: bool | None = None
        self._bridge_ready: bool | None = None
        self._autostart_answering: bool | None = None
        self._touch = TouchClassifier()
        self._bumper_down: dict[str, float] = {}
        self._bumper_pair = False
        self._dialog_position: dict | None = None
        self._dialog_line_speaking = False
        self._dialog_epoch = 0
        self._listen_after_reset = False
        """A reset ended a reply: the newest reset still current listens again at its end."""
        self._pending_line_ids: list[str] | None = None
        if driver is not None:
            driver.attach(self)

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.hub.loop = loop

    async def shutdown(self) -> None:
        await self.stop_browser_test("Server wird beendet.")
        link = None
        with self.lock:
            self._generation += 1
            link = self._link
            self._link = None
        await self._end_conversation()
        if link is not None:
            await link.close()
        self.store.close()

    def open_stream(self) -> tuple[asyncio.Queue, dict]:
        with self.lock:
            queue = self.hub.subscribe()
            picture = self.hub.make("picture", **self._picture_fields())
        return queue, picture

    def _picture_fields(self) -> dict:
        return {
            "connection": self.connection.model_dump(mode="json"),
            "conversation_state": self.conversation_state,
            "transcript": list(self.transcript),
            "zuruf_session": None if self.zuruf_session is None else dict(self.zuruf_session),
            "applied": self.applied.model_dump(mode="json"),
            "active_setup_id": self.active_setup_id,
            "autostart_synced": self._autostart_synced,
            "known_robots": [dict(item) for item in self.known_robots],
            "bridge_ready": self._bridge_ready,
            "autostart_answering": self._autostart_answering,
        }

    def status(self) -> dict:
        with self.lock:
            body = self.connection.model_dump(mode="json")
            body["conversation_state"] = self.conversation_state
            return body

    def applied_view(self) -> dict:
        with self.lock:
            return {
                "applied": self.applied.model_dump(mode="json"),
                "active_setup_id": self.active_setup_id,
            }

    async def connect(self, address: str) -> dict:
        address = address.strip()
        if not address or any(char.isspace() for char in address):
            raise ApiError(400, "address is required")
        with self.lock:
            if self.browser_test is not None:
                raise ApiError(409, "Zuerst den Browser-Mikrofontest beenden.")
            same = (
                self.connection.state == "connected"
                and self.connection.address == address
            )
            switching = self.connection.state == "connected" and not same
        if same:
            return self.connection.model_dump(mode="json")
        if switching:
            await self.disconnect()
        with self.lock:
            self._generation += 1
            generation = self._generation
            self.connection = Connection(
                state="disconnected", address=address, name=None, failure=None
            )
            self.conversation_state = "idle"
            self.hub.emit(
                "connection.changed",
                connection=self.connection.model_dump(mode="json"),
            )
        try:
            name, link = await self._open_link(address, generation)
        except _Aborted:
            with self.lock:
                return self.connection.model_dump(mode="json")
        except ConnectionError as exc:
            with self.lock:
                if generation != self._generation:
                    return self.connection.model_dump(mode="json")
                self.connection = Connection(
                    state="disconnected",
                    address=address,
                    name=None,
                    failure=str(exc),
                )
                self.conversation_state = "idle"
                self._clear_transcript_locked()
                self.hub.emit(
                    "connection.changed",
                    connection=self.connection.model_dump(mode="json"),
                )
                return self.connection.model_dump(mode="json")
        late = False
        with self.lock:
            if generation != self._generation:
                late = True
            else:
                self._link = link
                self.connection = Connection(
                    state="connected", address=address, name=name, failure=None
                )
                self.conversation_state = "idle"
                self._autostart_synced = True if link is None else bool(getattr(link, "autostart_synced", False))
                self.hub.emit(
                    "connection.changed",
                    connection=self.connection.model_dump(mode="json"),
                )
                self.known_robots = self.store.remember_known_robot(address, name)
                self.hub.emit("known_robots.changed", known_robots=[dict(item) for item in self.known_robots])
                self.hub.emit("autostart.changed", synced=self._autostart_synced)
                if link is None:
                    self._bridge_ready = True
                    self._autostart_answering = None
                else:
                    readiness = getattr(link, "bridge_readiness", None)
                    answering = getattr(link, "autostart_answering", None)
                    self._bridge_ready = readiness() if readiness else False
                    self._autostart_answering = bool(answering()) if answering else False
                self.hub.emit("bridge.changed", ready=self._bridge_ready)
                self.hub.emit("autostart.answering", answering=self._autostart_answering)
                result = self.connection.model_dump(mode="json")
                result["known_robots"] = [dict(item) for item in self.known_robots]
                if link is not None:
                    # The session opens beside the connection; connect does not wait for it.
                    self._begin_conversation_locked(link)
        if late:
            if link is not None:
                await link.close()
            with self.lock:
                return self.connection.model_dump(mode="json")
        await self._reconcile_connected_position()
        return result

    def forget_known_robot(self, address: str) -> list[dict[str, str]]:
        address = address.strip()
        if not address or any(char.isspace() for char in address):
            raise ApiError(400, "address is required")
        with self.lock:
            previous = list(self.known_robots)
            self.known_robots = self.store.forget_known_robot(address)
            if self.known_robots != previous:
                self.hub.emit("known_robots.changed", known_robots=[dict(item) for item in self.known_robots])
            return [dict(item) for item in self.known_robots]

    async def _open_link(self, address: str, generation: int) -> tuple[str, Any]:
        if self.driver is not None:
            name = await self.driver.open(address)
            if not self._current(generation):
                raise _Aborted()
            return name, None
        from nao_fair.robot.probe import tcp_accepts

        reachable = False
        for port in self.nao_ports:
            if await tcp_accepts(address, port):
                reachable = True
                break
            if not self._current(generation):
                raise _Aborted()
        if not reachable:
            raise ConnectionError(f"NAO unter {address} ist nicht erreichbar. IP-Adresse, Netzwerk und Stromversorgung prüfen.")
        if not self._current(generation):
            raise _Aborted()
        from nao_fair.robot.live import LiveLink

        link = await LiveLink.open(
            runtime=self,
            address=address,
            ports=self.nao_ports,
            bridge_port=self.bridge_port,
            bridge_token=self.bridge_token,
            applied=self.applied,
        )
        if not self._current(generation):
            await link.close()
            raise _Aborted()
        return link.robot_name, link

    def _current(self, generation: int) -> bool:
        with self.lock:
            return generation == self._generation

    async def disconnect(self) -> dict:
        with self.lock:
            # Invalidate in-flight opens even while the public picture is disconnected.
            self._generation += 1
            if self.connection.state != "connected" and self._link is None:
                return self.connection.model_dump(mode="json")
            link = self._link
            self._link = None
            self._bumper_down.clear()
            self._bumper_pair = False
            self._touch = TouchClassifier()
            self._operator_disconnect = True
            address = self.connection.address
            previous = self.conversation_state
            self.connection = Connection(
                state="disconnected", address=address, name=None, failure=None
            )
            self.conversation_state = "idle"
            self._clear_transcript_locked()
            if previous != "idle":
                self.hub.emit("conversation.state_changed", state="idle")
            self._autostart_synced = None
            self._bridge_ready = None
            self._autostart_answering = None
            self.hub.emit(
                "connection.changed",
                connection=self.connection.model_dump(mode="json"),
            )
            self.hub.emit("autostart.changed", synced=None)
            self.hub.emit("bridge.changed", ready=None)
            self.hub.emit("autostart.answering", answering=None)
            result = self.connection.model_dump(mode="json")
        try:
            # The session ends first: it stops the device and its bridge reader.
            await self._end_conversation()
            if link is not None:
                await link.close()
        finally:
            with self.lock:
                self._operator_disconnect = False
        return result

    def driver_end_connection(self) -> None:
        self._run_on_loop(self.disconnect())

    def fail_disconnect(self, message: str) -> None:
        async def go() -> None:
            link = None
            with self.lock:
                if self._operator_disconnect or self.connection.state != "connected":
                    return
                self._generation += 1
                link = self._link
                self._link = None
                self._bumper_down.clear()
                self._bumper_pair = False
                self._touch = TouchClassifier()
                address = self.connection.address
                self.connection = Connection(
                    state="disconnected", address=address, name=None, failure=message
                )
                self.conversation_state = "idle"
                self._clear_transcript_locked()
                self.hub.emit("conversation.state_changed", state="idle")
                self._autostart_synced = None
                self._bridge_ready = None
                self._autostart_answering = None
                self.hub.emit(
                    "connection.changed",
                    connection=self.connection.model_dump(mode="json"),
                )
                self.hub.emit("autostart.changed", synced=None)
                self.hub.emit("bridge.changed", ready=None)
                self.hub.emit("autostart.answering", answering=None)
            await self._end_conversation()
            if link is not None:
                await link.close()

        loop = self._loop
        if loop is None:
            return
        loop.create_task(go())

    def driver_set_state(self, state: str) -> None:
        if state not in ("idle", "listening", "thinking", "speaking"):
            raise ValueError("unknown conversation state")
        with self.lock:
            self._require_connected_locked()
            self._set_state_locked(state)

    def driver_append_transcript(self, speaker: str, text: str) -> None:
        if speaker not in ("visitor", "nao"):
            raise ValueError("unknown speaker")
        with self.lock:
            self._require_connected_locked()
            self._append_transcript_locked(speaker, text)

    def driver_press(self, sensor_id: str) -> None:
        if sensor_id not in SENSOR_IDS:
            raise ValueError("unknown sensor")
        with self.lock:
            self._require_connected_locked()
            self.hub.emit(
                "sensor.pressed", sensor_id=sensor_id, timestamp=_iso()
            )

    def note_nao_line(self, text: str) -> None:
        """A line the robot spoke outside the conversation (phrase, dialog line)."""
        with self.lock:
            if self.connection.state != "connected":
                return
            self._append_transcript_locked("nao", text)

    def note_state(self, state: str) -> None:
        """The robot speaks a scripted line while no session is open (no session events).

        With a session open the link wraps the line in ``session.external_speech``
        instead, so the session's own display state says ``speaking`` and no session
        event can overwrite a state set here (vschroeter/Zuruf#492).
        """
        with self.lock:
            if self.connection.state != "connected" or self.conversation_state == state:
                return
            self._set_state_locked(state)

    def adopt_robot_armed(self, armed: bool) -> None:
        with self.lock:
            if self.applied.autostart_enabled == armed:
                return
            updated = self.applied.model_copy(update={
                "autostart_enabled": armed, "revision": self.applied.revision + 1,
            })
            self.store.save_runtime(updated, self.active_setup_id, self.prompt_snapshot, self.applied_content)
            self.applied = updated
            self.hub.emit("config.applied", applied=updated.model_dump(mode="json"),
                          active_setup_id=self.active_setup_id)

    def note_sensor_down(self, sensor_id: str) -> None:
        now = time.monotonic()
        gesture = None
        with self.lock:
            if self.connection.state != "connected":
                return
            self.hub.emit("sensor.pressed", sensor_id=sensor_id, timestamp=_iso())
            if sensor_id in ("left_bumper", "right_bumper"):
                self._bumper_down.setdefault(sensor_id, now)
                if len(self._bumper_down) == 2 and now - min(self._bumper_down.values()) < LONG_SECS:
                    self._bumper_pair = True
                    self._touch.discard("left_bumper")
                    self._touch.discard("right_bumper")
                if self._bumper_pair:
                    return
            gesture = self._touch.down(sensor_id, now)
        if gesture:
            self._schedule(self._run_gesture(sensor_id, gesture))
        else:
            self._arm_touch(LONG_SECS)

    def note_sensor_up(self, sensor_id: str) -> None:
        now = time.monotonic()
        gesture = None
        with self.lock:
            if self.connection.state != "connected":
                return
            if sensor_id in ("left_bumper", "right_bumper"):
                self._bumper_down.pop(sensor_id, None)
                if self._bumper_pair:
                    self._touch.discard(sensor_id)
                    if not self._bumper_down:
                        self._bumper_pair = False
                    return
            gesture = self._touch.up(sensor_id, now, self._double_tap_armed_locked(sensor_id))
        if gesture:
            self._schedule(self._run_gesture(sensor_id, gesture))
        else:
            self._arm_touch(DOUBLE_SECS)

    def _arm_touch(self, delay: float) -> None:
        loop = self._loop
        if loop is None:
            return
        loop.call_later(delay, self._touch_due)

    def _touch_due(self) -> None:
        now = time.monotonic()
        with self.lock:
            if self.connection.state != "connected":
                return
            found = self._touch.tick(now)
        for sensor_id, gesture in found:
            self._schedule(self._run_gesture(sensor_id, gesture))

    def _require_connected_locked(self) -> None:
        if self.connection.state != "connected":
            raise RuntimeError("not connected")

    def _set_state_locked(self, state: str) -> None:
        self.conversation_state = state
        self.hub.emit("conversation.state_changed", state=state)

    def _append_transcript_locked(self, speaker: str, text: str) -> None:
        from uuid import uuid4

        line = {
            "id": str(uuid4()),
            "speaker": speaker,
            "text": text,
            "timestamp": _iso(),
        }
        self.transcript.append(line)
        self.hub.emit("transcript.message", **line)

    def _clear_transcript_locked(self) -> None:
        self._mirrored = []
        if not self.transcript:
            return
        self.transcript.clear()
        self.hub.emit("transcript.replaced", lines=[])

    # -- the robot's conversation session (vschroeter/Zuruf#486)
    #
    # One Zuruf session per robot connection, opened after the link is up and closed
    # before the link closes. Its events are the only source of the conversation
    # state, the visible lines, idle reset and conversation errors; Zuruf runs the
    # follow-up window and the history reset itself (`[session] history_reset_seconds`).

    def _begin_conversation_locked(self, link: Any) -> asyncio.Task | None:
        """Start opening the session for ``link`` unless one is open or opening."""
        task = self._conversation_task
        if self._conversation is not None or (task is not None and not task.done()):
            return task
        loop = self._loop
        if loop is None or not loop.is_running():
            return None
        task = loop.create_task(self._open_conversation(link), name="conversation-open")
        self._conversation_task = task
        return task

    async def _open_conversation(self, link: Any) -> Conversation | None:
        from nao_fair.robot.device import Nao

        task = asyncio.current_task()
        try:
            project = self._prepare_project(self.project(getattr(link, "robot_name", None) or None))
            with self.lock:
                paused = input_pause(self.applied)
            conversation = await Conversation.open(
                self._open_session, project, self.credentials(), Nao(link), self._on_session_event,
                input_pause=paused,
            )
        except Exception as exc:
            # The robot stays connected: phrases, gestures and dialogs keep working.
            logger.warning("The conversation could not start: %s", exc)
            with self.lock:
                if self._conversation_task is task and self._link is link:
                    self.hub.emit("action.failed", action="conversation",
                                  error=f"Das Gespräch ist nicht verfügbar: {exc}")
            return None
        with self.lock:
            current = self._conversation_task is task and self._link is link and not getattr(link, "_closing", False)
            if current:
                self._conversation = conversation
                self._mirrored = []
                self._publish_session_locked(conversation.session)
        if not current:
            # Teardown came while the session opened: close it, nothing saw it.
            await conversation.close()
            return None
        return conversation

    async def _end_conversation(self) -> None:
        """Close the session, or the one still opening; later events are dropped."""
        with self.lock:
            conversation, self._conversation = self._conversation, None
            opening, self._conversation_task = self._conversation_task, None
            self._mirrored = []
            if conversation is not None:
                self._publish_session_locked(None)
        if opening is not None and not opening.done() and opening is not asyncio.current_task():
            try:
                # A session that is half open closes itself once it sees it is stale.
                await asyncio.wait_for(asyncio.shield(opening), _OPEN_WAIT_SECS)
            except TimeoutError:
                opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)
            except Exception:
                pass
        if conversation is not None:
            await conversation.close()

    def _publish_session_locked(self, session: ZurufSession | None) -> None:
        """Hand the open session (or its end) to the operator channel and name it to the windows."""
        self.zuruf_session = None if session is None else {"id": uuid.uuid4().hex[:12]}
        for listener in self.session_listeners:
            try:
                listener(session)
            except Exception:
                logger.exception("The operator channel could not follow the session")
        self.hub.emit("zuruf.session", session=self.zuruf_session and dict(self.zuruf_session))

    async def _restart_conversation(self) -> None:
        """Close a session still opening (or none) and open one with the applied project.

        Apply uses it only when no session is open: an open one gets
        ``Conversation.apply`` instead (vschroeter/Zuruf#487).
        """
        with self.lock:
            link = self._link
        await self._end_conversation()
        with self.lock:
            self._clear_transcript_locked()
            if link is not None and self._link is link:
                self._begin_conversation_locked(link)

    async def _current_conversation(self) -> Conversation | None:
        """The open session; waits for one that is opening and retries a failed one."""
        with self.lock:
            conversation = self._conversation
            link = self._link
            task = None
            if conversation is None and link is not None:
                task = self._begin_conversation_locked(link)
        if conversation is not None or task is None:
            return conversation
        try:
            return await asyncio.wait_for(asyncio.shield(task), _OPEN_WAIT_SECS)
        except Exception:
            return None

    def _on_session_event(self, conversation: Conversation, event: SessionEvent) -> None:
        with self.lock:
            if conversation is not self._conversation or self.connection.state != "connected":
                return  # a closed or replaced session's late event
            kind = event.kind
            if kind == "history_cleared":
                # Idle reset, stop phrase, clear: Zuruf forgot, so the lines go once.
                self._clear_transcript_locked()
            elif kind == "transcribed" and event.text.strip():
                self._append_transcript_locked("visitor", event.text.strip())
            else:
                self._mirror_history_locked(conversation)
            if kind == "error":
                code = event.text
                message = ERROR_MESSAGES.get(code, code)
                if code == "input_paused" and conversation.input_pause:
                    message = conversation.input_pause  # the operator's own switch
                self.hub.emit("action.failed", action="conversation", error=f"Gespräch: {message}")
            state = str(event.display_state)
            if state != self.conversation_state:
                self._set_state_locked(state)

    def _mirror_history_locked(self, conversation: Conversation) -> None:
        """Show the user and assistant lines that entered Zuruf's history since last time."""
        history = [
            (str(message["role"]), str(message.get("content") or ""))
            for message in conversation.history()
            if message.get("role") in ("user", "assistant")
        ]
        seen = self._mirrored
        overlap = min(len(history), len(seen))
        # Zuruf drops the oldest turns at its ceiling: match our tail to its head.
        while overlap and history[:overlap] != seen[len(seen) - overlap:]:
            overlap -= 1
        self._mirrored = history
        for role, content in history[overlap:]:
            if content.strip():
                self._append_transcript_locked("visitor" if role == "user" else "nao", content.strip())

    async def update_audio(self, patch: dict) -> dict:
        # Merge only the direct controls; keep conversation, history, context and other
        # settings. Waits for a running Apply, so neither overwrites the other.
        async with self._apply_lock:
            with self.lock:
                data = self.applied.model_dump()
                data.update(patch)
                data["revision"] += 1
                candidate = Applied.model_validate(data)
                self._commit_applied_locked(candidate)
                link = self._link
                result = self.applied_view_locked()
        if link is not None:
            await link.on_audio_changed(candidate)
            await self._push_autostart(link, notice=False)
        return result

    async def apply(self, screen: str, draft: dict, expected_revision: int) -> dict:
        try:
            candidate = self._merge_draft(screen, draft)
            self._validate_references(candidate)
            snapshot = (prompt_sections(self.store, candidate, "{robot_name}")
                        if screen == "llm" else None)
            content = self._content_snapshot(candidate) if screen == "llm" else None
        except ValidationError as exc:
            raise ApiError(422, _validation_message(exc)) from exc
        except ValueError as exc:
            raise ApiError(422, str(exc)) from exc
        async with self._apply_lock:
            with self.lock:
                # The revision is checked before anything changes (vschroeter/Zuruf#487).
                if expected_revision != self.applied.revision:
                    raise ApiError(409, "revision mismatch")
                candidate.revision = self.applied.revision + 1
            if screen == "interactions":
                return await self._apply_interactions(candidate)
            return await self._apply_conversation(screen, candidate, snapshot, content)

    async def _apply_interactions(self, candidate: Applied) -> dict:
        """Mappings, dialogs and Armed: the conversation, its history and state stay."""
        with self.lock:
            previous_applied = self.applied
            self._commit_applied_locked(candidate)
            released = self._touch.flush(time.monotonic(), self._double_tap_armed_locked)
            link = self._link
            view = self.applied_view_locked()
        for sensor_id, gesture in released:
            self._schedule(self._run_gesture(sensor_id, gesture))
        await self._reconcile_applied_position(previous_applied, candidate)
        if link is not None:
            await self._push_autostart(link, notice=True)
        return view

    async def _apply_conversation(
        self, screen: str, candidate: Applied, snapshot: list[str] | None, content: dict[str, str] | None
    ) -> dict:
        """A robot or language Apply (vschroeter/Zuruf#487, decision #478).

        The open session switches first with ``session.apply(when="now")``: it interrupts
        a running turn, and its failure leaves everything as it was (HTTP 502, nothing
        stored, no ``config.applied``). Then the history is forgotten even when no setting
        changed, the input follows the microphone and speech recognition switches, and the
        applied state is stored and published. Without an open session (still opening, or
        failed) the next one opens with the new project. A browser test stops.
        """
        with self.lock:
            link = self._link
            conversation = self._conversation
            captured = dict(content) if content is not None else dict(self.applied_content)
        try:
            project = self._prepare_project(
                compose_project(candidate, captured, getattr(link, "robot_name", None) or None)
            )
        except Exception as exc:
            raise ApiError(422, f"Die Konfiguration ist ungültig: {exc}") from exc
        if conversation is not None and not conversation.closed:
            try:
                await conversation.apply(project, input_pause(candidate))
            except Exception as exc:
                logger.warning("The conversation kept its configuration: %s", exc)
                message = f"Die Konfiguration wurde nicht übernommen: {exc}"
                with self.lock:
                    self.hub.emit("action.failed", action="apply", error=message)
                raise ApiError(502, message) from exc
        else:
            conversation = None
        with self.lock:
            self._commit_applied_locked(candidate, snapshot, content)
            if self.conversation_state != "idle":
                self._set_state_locked("idle")
            # Robot or language Apply forgets the conversation and its visible lines.
            self._clear_transcript_locked()
            view = self.applied_view_locked()
        if link is not None:
            await link.on_applied(candidate, screen)
            if conversation is None:
                await self._restart_conversation()
            await self._push_autostart(link, notice=True)
        await self.stop_browser_test("Konfiguration übernommen. Den Mikrofontest erneut starten.")
        return view

    def _commit_applied_locked(
        self, candidate: Applied, snapshot: list[str] | None = None, content: dict[str, str] | None = None
    ) -> None:
        self.applied = candidate
        if snapshot is not None:
            self.prompt_snapshot = snapshot
            self.applied_content = content
        self.store.save_runtime(candidate, self.active_setup_id, self.prompt_snapshot, self.applied_content)
        self.hub.emit(
            "config.applied",
            applied=candidate.model_dump(mode="json"),
            active_setup_id=self.active_setup_id,
        )

    async def _push_autostart(self, link: Any, *, notice: bool) -> None:
        if link is None or not hasattr(link, "sync_autostart"):
            return
        try:
            ok = await link.sync_autostart(self.applied)
        except Exception:
            logger.exception("Could not push autostart")
            ok = False
        with self.lock:
            self._autostart_synced = ok
            self.hub.emit("autostart.changed", synced=ok)
            if notice and not ok:
                self.hub.emit("autostart.kept")

    # The browser microphone test (vschroeter/Zuruf#496, ``browser_test.py``): at most one,
    # only while no robot is connected; ``connect`` refuses while one is claimed.

    def claim_browser_test(self, test: Any) -> Any:
        """Make ``test`` the one browser test, or raise ``ApiError`` (409)."""
        with self.lock:
            if self.connection.state == "connected" or self._link is not None:
                raise ApiError(409, "Für den Browser-Test zuerst den Roboter trennen.")
            if self.browser_test is not None:
                raise ApiError(409, "Ein Browser-Mikrofontest läuft bereits in einem anderen Fenster.")
            applied = self.applied
            if not applied.microphone_enabled or not applied.stt_enabled:
                raise ApiError(409, "Für den Mikrofontest Mikrofon und Spracherkennung in den Robotereinstellungen aktivieren und übernehmen.")
            if not self.secrets.value("gladia") or (applied.llm_enabled and not self.secrets.value("openai")):
                raise ApiError(409, "Für den Mikrofontest die benötigten Gladia- und OpenAI-Schlüssel unter System → Schlüssel hinterlegen.")
            self._generation += 1  # Invalidates a robot dial still in flight.
            self.browser_test = test
        return test

    def release_browser_test(self, test: Any) -> None:
        """Forget ``test`` if it is still the one; a later test stays."""
        with self.lock:
            if self.browser_test is test:
                self.browser_test = None

    async def stop_browser_test(self, reason: str) -> None:
        with self.lock:
            test = self.browser_test
        if test is not None:
            await test.close(reason)

    def applied_view_locked(self) -> dict:
        return {
            "applied": self.applied.model_dump(mode="json"),
            "active_setup_id": self.active_setup_id,
        }

    def _merge_draft(self, screen: str, draft: dict) -> Applied:
        data = self.applied.model_dump()
        if screen == "robot":
            parsed = RobotDraft.model_validate(draft)
            data.update(parsed.model_dump())
        elif screen == "llm":
            parsed = LlmDraft.model_validate(draft)
            data.update(parsed.model_dump())
        elif screen == "interactions":
            parsed = InteractionsDraft.model_validate(draft)
            data["triggers"] = {
                key: value.model_dump() for key, value in parsed.triggers.items()
            }
            data["dialogs"] = [item.model_dump(mode="json") for item in parsed.dialogs]
            data["active_dialog_id"] = parsed.active_dialog_id
            data["autostart_enabled"] = parsed.autostart_enabled
        else:
            raise ValueError("unknown screen")
        return Applied.model_validate(data)

    def validate_scenario(self, body: ScenarioWrite) -> dict:
        from nao_fair.scenarios import combination

        try:
            document = combination(body.model_dump())
            data = self.applied.model_dump()
            data.update(document)
            self._validate_references(Applied.model_validate(data))
        except ValidationError as exc:
            raise ApiError(422, _validation_message(exc)) from exc
        except (ValueError, KeyError) as exc:
            raise ApiError(422, str(exc)) from exc
        return document

    def _validate_references(self, applied: Applied) -> None:
        self._require_content(applied.system_prompt_id, "system_prompt")
        if applied.local_context_id is not None:
            self._require_content(applied.local_context_id, "local_context")
        self._require_content(applied.personality_id, "personality")
        for knowledge_id in applied.knowledge_ids:
            self._require_content(knowledge_id, "knowledge")

    def _content_snapshot(self, applied: Applied) -> dict[str, str]:
        ids = [applied.system_prompt_id, applied.local_context_id, applied.personality_id, *applied.knowledge_ids]
        return {item_id: self.store.get_content(item_id)["markdown"] for item_id in ids if item_id is not None}

    def content_view(self) -> dict:
        with self.lock:
            return {"items": dict(self.applied_content)}

    def _require_content(self, item_id: str, kind: str) -> None:
        item = self.store.get_content(item_id)
        if item is None or item["kind"] != kind:
            raise ValueError(f"missing {kind}")

    def require_robot(self) -> None:
        with self.lock:
            if self.connection.state != "connected":
                raise ApiError(409, "no robot connected")

    async def command(self, action: str, runner) -> dict:
        self.require_robot()
        try:
            await runner()
        except ApiError:
            raise
        except Exception as exc:
            with self.lock:
                self.hub.emit("action.failed", action=action, error=str(exc))
            raise ApiError(502, str(exc)) from exc
        with self.lock:
            self.hub.emit("action.completed", action=action)
        return {"action": action}

    async def start_conversation(self) -> dict:
        async def run() -> None:
            await self._start_conversation()

        return await self.command("start_conversation", run)

    async def send_message(self, text: str) -> dict:
        text = text.strip()
        if not text:
            raise ApiError(400, "Die Nachricht ist leer.")

        async def run() -> None:
            if self._link_or_none() is None:
                raise ApiError(409, "Die Gesprächspipeline ist nicht verfügbar.")
            conversation = await self._current_conversation()
            if conversation is None:
                raise ApiError(409, _NO_CONVERSATION)
            with self.lock:
                if self.conversation_state in ("thinking", "speaking"):
                    raise ApiError(409, "Bitte die laufende Antwort abwarten.")
            if not await conversation.submit_text(text):
                raise ApiError(409, "Die Nachricht wurde nicht angenommen.")

        return await self.command("send_message", run)

    async def stop_conversation(self) -> dict:
        async def run() -> None:
            await self._stop_conversation(clear=False)

        return await self.command("stop_conversation", run)

    async def stop_and_clear(self) -> dict:
        async def run() -> None:
            await self._stop_conversation(clear=True)

        return await self.command("stop_and_clear", run)

    async def speak(
        self,
        text: str,
        *,
        action_key: str | None = None,
        delivery: str = "plain",
        motion: str | None = None,
    ) -> dict:
        async def run() -> None:
            link = self._link_or_none()
            if link is not None:
                await link.speak(text, action_key, delivery=delivery, motion=motion)

        return await self.command("speak", run)

    async def stop_speech(self) -> dict:
        return await self.command("stop_speech", self._stop_speech)

    async def _stop_speech(self) -> None:
        """Stop the answer through the session, then the robot's other speech (#490).

        Only the session's interrupt keeps a stopped answer from going on with its next
        sentence; the link's stop then ends phrases and dialog lines.
        """
        with self.lock:
            conversation = self._conversation
        if conversation is not None:
            await conversation.stop_answer()
        link = self._link_or_none()
        if link is not None:
            await link.stop_speech()

    async def execute_motion(self, motion: str) -> dict:
        async def run() -> None:
            link = self._link_or_none()
            if link is not None:
                await link.execute_motion(motion)

        return await self.command(motion, run)

    async def stop_motion(self) -> dict:
        async def run() -> None:
            link = self._link_or_none()
            if link is not None:
                await link.stop_motion()

        return await self.command("stop", run)

    def _link_or_none(self):
        with self.lock:
            return self._link

    def _double_tap_armed_locked(self, sensor_id: str) -> bool:
        binding = self.applied.triggers[sensor_id].double_tap
        return bool(binding.enabled and binding.action is not None)

    async def _run_gesture(self, sensor_id: str, gesture: str) -> None:
        with self.lock:
            binding = self.applied.triggers[sensor_id].gesture(gesture)
        if binding.enabled and binding.action is not None:
            await self._run_binding(binding, action_key=f"trigger:{sensor_id}:{gesture}")

    async def _run_binding(self, binding: GestureBinding, action_key: str | None = None) -> None:
        action = binding.action
        try:
            if action in ("dialog_next", "dialog_repeat", "dialog_previous"):
                await self._run_dialog(action, yield_next=binding.yield_next)
                return
            if action == "dialog_reset":
                await self._reset_dialog(binding.phrase)
                return
            if action == "speak":
                await self.speak(
                    binding.phrase,
                    action_key=action_key,
                    delivery=binding.delivery,
                    motion=binding.motion,
                )
                return
            if action == "start_conversation":
                await self._start_conversation()
            elif action == "stop_conversation":
                await self._stop_conversation(clear=False)
            elif action == "stop_speech":
                await self._stop_speech()
            elif action == "toggle_conversation":
                with self.lock:
                    idle = self.conversation_state == "idle"
                if idle:
                    await self._start_conversation()
                else:
                    await self._stop_conversation(clear=False)
            elif action == "stop_and_clear":
                await self._stop_conversation(clear=True)
            elif action == "motion" and binding.motion:
                link = self._link_or_none()
                if link is not None:
                    await link.execute_motion(binding.motion)
                action = binding.motion
            elif action == "stop_motion":
                link = self._link_or_none()
                if link is not None:
                    await link.stop_motion()
                action = "stop"
            else:
                return
        except ApiError:
            return
        except Exception as exc:
            with self.lock:
                self.hub.emit("action.failed", action=action or "action", error=str(exc))
            return
        if action not in ("speak",):
            with self.lock:
                self.hub.emit("action.completed", action=action or "action")

    async def test_dialog(self, action: str, *, yield_next: bool = True, phrase: str = "") -> dict:
        self.require_robot()
        if action == "dialog_reset":
            await self._reset_dialog(phrase)
        else:
            await self._run_dialog(action, yield_next=yield_next)
        return {"action": action}

    async def _run_dialog(self, action: str, *, yield_next: bool = True) -> None:
        with self.lock:
            if action == "dialog_next" and yield_next and self._dialog_line_speaking:
                return
            dialog = active_dialog(
                [dialog_dict(item) for item in self.applied.dialogs],
                self.applied.active_dialog_id,
            )
        position = await self._read_position()
        line = step(dialog, position, action)
        if line is None or dialog is None:
            return
        with self.lock:
            if action == "dialog_next" and yield_next and self._dialog_line_speaking:
                return
            self._dialog_epoch += 1
            epoch = self._dialog_epoch
            self._listen_after_reset = False  # a line replaced the reset's announcement
            conversation = self._conversation
        text = str(line.get("text") or "")
        delivery = str(line.get("delivery") or "plain")
        motion = line.get("motion")
        link = self._link_or_none()
        spoke = False

        def current() -> bool:
            with self.lock:
                return epoch == self._dialog_epoch

        async def started() -> None:
            nonlocal spoke
            with self.lock:
                if epoch != self._dialog_epoch:
                    return
                self._dialog_line_speaking = True
            await self._write_position(position_for(str(dialog["id"]), str(line["id"]), position))
            spoke = True

        try:
            if link is None:
                await started()
            else:
                if conversation is not None:
                    # One speaker (#492): the session ends its reply first (an interrupt,
                    # not a device_error), so the line never sounds over an answer.
                    await conversation.end_answer()
                await link.speak_dialog_line(text, delivery, motion, started, current=current)
        except Exception as exc:
            if not spoke and current():
                with self.lock:
                    self.hub.emit("action.failed", action=action, error=str(exc))
                return
        finally:
            with self.lock:
                if epoch == self._dialog_epoch:
                    self._dialog_line_speaking = False
        if not spoke:
            return
        self.note_nao_line(text)
        with self.lock:
            self.hub.emit("action.completed", action=action)

    async def _reset_dialog(self, phrase: str) -> None:
        with self.lock:
            dialog = active_dialog(
                [dialog_dict(item) for item in self.applied.dialogs],
                self.applied.active_dialog_id,
            )
            if dialog is None:
                return
            self._dialog_epoch += 1
            epoch = self._dialog_epoch
            self._dialog_line_speaking = False
            conversation = self._conversation
        if conversation is not None and await conversation.end_answer():
            # A reply (also one not spoken yet) stops; the robot listens again once the
            # announcement ended, never while its own words sound (#492).
            with self.lock:
                self._listen_after_reset = True
        link = self._link_or_none()
        if link is not None and hasattr(link, "hush_for_reset"):
            await link.hush_for_reset()
        await self._write_position(None)
        text = phrase.strip()
        if text:
            if link is not None and hasattr(link, "speak_announcement"):
                await link.speak_announcement(text)
            self.note_nao_line(text)
        with self.lock:
            listen = self._listen_after_reset and epoch == self._dialog_epoch
            if listen:
                self._listen_after_reset = False
            current = conversation is not None and conversation is self._conversation
        if listen and current:
            try:
                await conversation.activate()
            except Exception:
                logger.exception("Could not listen again after the dialog reset")
        with self.lock:
            self.hub.emit("action.completed", action="dialog_reset")

    async def _read_position(self) -> dict | None:
        link = self._link_or_none()
        if link is not None and hasattr(link, "read_dialog_position"):
            try:
                found = await link.read_dialog_position()
            except Exception:
                logger.exception("Could not read the dialog position")
                return self._dialog_position
            self._dialog_position = found
            return found
        return self._dialog_position

    async def _write_position(self, position: dict | None) -> None:
        self._dialog_position = position
        link = self._link_or_none()
        if link is None or not hasattr(link, "write_dialog_position"):
            return
        try:
            await link.write_dialog_position(position)
        except Exception:
            logger.exception("Could not write the dialog position")

    async def _reconcile_applied_position(self, previous: Applied, candidate: Applied) -> None:
        old = active_dialog([dialog_dict(item) for item in previous.dialogs], previous.active_dialog_id)
        if self.connection.state != "connected":
            self._pending_line_ids = line_ids(old)
            return
        await self._write_reconciled(line_ids(old), candidate)

    async def _reconcile_connected_position(self) -> None:
        with self.lock:
            if self.connection.state != "connected":
                return
            candidate = self.applied
            old_ids = self._pending_line_ids
        await self._write_reconciled(old_ids, candidate)
        self._pending_line_ids = None

    async def _write_reconciled(self, old_ids: list[str] | None, candidate: Applied) -> None:
        position = await self._read_position()
        dialog = active_dialog([dialog_dict(item) for item in candidate.dialogs], candidate.active_dialog_id)
        updated = reconcile(old_ids, line_ids(dialog), position, candidate.active_dialog_id)
        if updated != position:
            await self._write_position(updated)

    def note_services(self, *, bridge_ready: bool | None = None, autostart_answering: bool | None = None, bridge: bool = False, answering: bool = False) -> None:
        """Publish a service change. Pass ``bridge`` or ``answering`` for the field that changed."""
        with self.lock:
            if self.connection.state != "connected":
                return
            # None is a state of its own (bridge: capture switched off), so a change to it is sent too.
            bridge_changed = bridge and bridge_ready != self._bridge_ready
            answering_changed = answering and autostart_answering != self._autostart_answering
            if bridge_changed:
                self._bridge_ready = bridge_ready
            if answering_changed:
                self._autostart_answering = autostart_answering
        if bridge_changed:
            self.hub.emit("bridge.changed", ready=bridge_ready)
        if answering_changed:
            self.hub.emit("autostart.answering", answering=autostart_answering)

    async def _start_conversation(self) -> None:
        """Open the activation gate for one turn; raises ``ApiError`` when none listens."""
        link = self._link_or_none()
        if link is None:
            # The test driver's robot has no session; the picture just listens.
            with self.lock:
                self._set_state_locked("listening")
            return
        conversation = await self._current_conversation()
        if conversation is None:
            raise ApiError(409, _NO_CONVERSATION)
        if await conversation.activate():
            return
        if conversation.input_pause is not None:
            raise ApiError(409, "Das Mikrofon ist ausgeschaltet." if conversation.input_pause == MICROPHONE_OFF
                           else "Die Spracherkennung ist ausgeschaltet.")
        socket_open = getattr(link, "bridge_socket_open", None)
        if socket_open is not None and not socket_open():
            raise ApiError(409, "Die Mikrofonbrücke ist nicht bereit.")
        raise ApiError(409, "Das Gespräch läuft bereits.")

    async def _stop_conversation(self, *, clear: bool) -> None:
        with self.lock:
            conversation = self._conversation
        if conversation is not None:
            await conversation.stop(clear=clear)
        with self.lock:
            if clear:
                self._clear_transcript_locked()
            if conversation is None and self.conversation_state != "idle":
                self._set_state_locked("idle")

    def _schedule(self, coro) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            loop.create_task(coro)
            return
        asyncio.run_coroutine_threadsafe(coro, loop)

    def _run_on_loop(self, coro) -> None:
        loop = self._loop
        if loop is None:
            raise RuntimeError("server loop is not running")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            loop.create_task(coro)
            return
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        future.result(timeout=10)

    def sections_for(self, applied: Applied, robot_name: str) -> list[str]:
        del applied
        name = robot_name.strip() or "NAO"
        with self.lock:
            return [section.replace("{robot_name}", name) for section in self.prompt_snapshot]

    def replacement_pairs(self, applied: Applied) -> list[tuple[str, str]]:
        return enabled_replacements(applied)

    def project(self, robot_name: str | None = None) -> ZurufProject:
        """The conversation's Zuruf project from the applied snapshot, for robot and browser.

        ``robot_name`` is the connected robot's; the browser test passes none (NAO).
        """
        with self.lock:
            applied, content = self.applied, dict(self.applied_content)
        return compose_project(applied, content, robot_name)

    def credentials(self) -> Credentials:
        """The session's cloud keys; operator secrets win over the environment."""
        return project_credentials(self.secrets)


class _Aborted(Exception):
    pass

