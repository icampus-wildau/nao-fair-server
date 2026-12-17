"""HTTP and WebSocket routes for the operator console."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request, WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketDisconnected
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError
from zuruf import ZurufProject

from nao_fair.catalog import capabilities
from nao_fair.compose import zuruf_defaults
from nao_fair.conversation import SessionOpener
from nao_fair.operator_gateway import CONTROL_PATH, WATCH_PATH, OperatorGateway, is_loopback
from nao_fair.runtime import ApiError, Runtime, _validation_message
from nao_fair.secrets import SLOTS, SecretStore
from nao_fair.seed import seed_if_needed
from nao_fair.settings import Settings
from nao_fair.store import Store
from nao_fair.test_driver import TestDriver
from nao_fair.models import (
    AdvancedDraft,
    AudioUpdate,
    ApplyRequest,
    ConfirmDelete,
    ConnectRequest,
    ContentUpdate,
    ContentWrite,
    DialogTestRequest,
    MotionRequest,
    ScenarioWrite,
    SecretWrite,
    SpeakRequest,
)


def create_app(
    *,
    driver: TestDriver | None = None,
    serve_frontend: bool = True,
    db_path=None,
    secrets_path=None,
    bridge_port: int | None = None,
    nao_ports: list[int] | None = None,
    bridge_token: str | None = None,
    open_session: SessionOpener | None = None,
    prepare_project: Callable[[ZurufProject], ZurufProject] | None = None,
) -> FastAPI:
    """Build the fair server. Production calls this with no driver, no session opener
    and no project hook (tests swap the cloud services with the last two)."""
    settings = Settings.from_env()
    store = Store(db_path or settings.db_path)
    store.open()
    seed_if_needed(store)
    runtime = Runtime(
        store,
        SecretStore(secrets_path or settings.secrets_path),
        driver=driver,
        bridge_port=bridge_port if bridge_port is not None else settings.bridge_port,
        nao_ports=nao_ports if nao_ports is not None else list(settings.nao_ports),
        bridge_token=settings.bridge_token if bridge_token is None else bridge_token,
        open_session=open_session,
        prepare_project=prepare_project,
    )
    database = db_path or settings.db_path
    from nao_fair.programs import ProgramService
    programs = ProgramService(runtime, Path(database).parent / "known_hosts")
    operator = OperatorGateway(local_only=is_loopback(settings.host))
    runtime.session_listeners.append(operator.session_changed)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import asyncio

        runtime.attach_loop(asyncio.get_running_loop())
        yield
        await operator.shutdown()
        await runtime.shutdown()

    app = FastAPI(title="NAO Fair", lifespan=lifespan)
    app.state.runtime = runtime
    app.state.programs = programs
    app.state.operator = operator
    app.include_router(router)
    # The operator channel: Zuruf's control/watch protocol on the robot's session (#493).
    app.add_api_websocket_route(CONTROL_PATH, operator.control)
    app.add_api_websocket_route(WATCH_PATH, operator.watch)
    frontend_dir = settings.frontend_dir.resolve()
    frontend_index = (frontend_dir / "index.html").resolve()
    if serve_frontend and frontend_index.is_relative_to(frontend_dir) and frontend_index.is_file():
        @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
        async def frontend(path: str, request: Request):
            if path == "api" or path.startswith("api/") or request.method not in ("GET", "HEAD"):
                raise HTTPException(status_code=404)
            target = (frontend_dir / path).resolve()
            if not target.is_relative_to(frontend_dir):
                raise HTTPException(status_code=404)
            if target.is_file():
                return FileResponse(target)
            if path.startswith("assets/") or target.suffix:
                raise HTTPException(status_code=404)
            return FileResponse(frontend_index)
    app.add_exception_handler(ApiError, _api_error)
    return app


def _api_error(_request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse({"error": exc.message}, status_code=exc.status)


router = APIRouter(prefix="/api")


@router.websocket("/browser-test")
async def browser_test(websocket: WebSocket) -> None:
    from nao_fair.browser_test import browser_test_socket

    await browser_test_socket(websocket)


@router.post("/browser-test/calls")
async def browser_test_call(request: Request):
    from nao_fair.browser_test import browser_test_call

    return await browser_test_call(request)


def _runtime(request: Request) -> Runtime:
    return request.app.state.runtime


async def _body(request: Request, model):
    try:
        payload = await request.json()
    except Exception as exc:
        raise ApiError(400, "invalid JSON") from exc
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise ApiError(422, _validation_message(exc)) from exc


def _client_closed(task: asyncio.Task) -> bool:
    """True when the browser closed the event socket, including a close that arrived during a send."""
    if not task.done() or task.cancelled():
        return False
    error = task.exception()
    if isinstance(error, (WebSocketDisconnect, WebSocketDisconnected)):
        return True
    if error is not None:
        raise error
    return task.result()["type"] == "websocket.disconnect"


@router.websocket("/events")
async def events(websocket: WebSocket) -> None:
    runtime: Runtime = websocket.app.state.runtime
    await websocket.accept()
    queue, picture = runtime.open_stream()
    try:
        await websocket.send_json(picture)
        while True:
            event_task = asyncio.create_task(queue.get())
            receive_task = asyncio.create_task(websocket.receive())
            try:
                await asyncio.wait(
                    (event_task, receive_task), return_when=asyncio.FIRST_COMPLETED
                )
                if _client_closed(receive_task):
                    break
                if event_task.done() and not event_task.cancelled():
                    await websocket.send_json(event_task.result())
                    if _client_closed(receive_task):
                        break
            finally:
                for task in (event_task, receive_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(event_task, receive_task, return_exceptions=True)
    except (WebSocketDisconnect, WebSocketDisconnected, asyncio.CancelledError):
        # Starlette's test client cancels this task as soon as it sends the
        # disconnect. A cancellation that escapes the handler marks the portal
        # future cancelled, so the close looks like a test failure.
        return
    finally:
        runtime.hub.unsubscribe(queue)


@router.post("/robot/connect")
async def connect_robot(request: Request) -> dict:
    body = await _body(request, ConnectRequest)
    return await _runtime(request).connect(body.address)


@router.post("/robot/disconnect")
async def disconnect_robot(request: Request) -> dict:
    return await _runtime(request).disconnect()


@router.post("/robot/known-robots/remove")
async def remove_known_robot(request: Request) -> dict:
    body = await _body(request, ConnectRequest)
    return {"known_robots": _runtime(request).forget_known_robot(body.address)}


@router.get("/robot/status")
def robot_status(request: Request) -> dict:
    return _runtime(request).status()


@router.patch("/robot/audio")
async def update_audio(request: Request) -> dict:
    body = await _body(request, AudioUpdate)
    return await _runtime(request).update_audio(body.model_dump(exclude_none=True))


@router.get("/robot/capabilities")
def robot_capabilities() -> dict:
    return capabilities()


@router.get("/config/applied")
def get_applied(request: Request) -> dict:
    return _runtime(request).applied_view()


@router.get("/config/applied-content")
def get_applied_content(request: Request) -> dict:
    return _runtime(request).content_view()


@router.post("/config/apply")
async def apply_config(request: Request) -> dict:
    body = await _body(request, ApplyRequest)
    return await _runtime(request).apply(body.screen, body.draft, body.expected_revision)


@router.get("/config/zuruf-defaults")
async def get_zuruf_defaults() -> dict:
    """Zuruf's values for the empty curated fields (vschroeter/Zuruf#632)."""
    return await asyncio.to_thread(zuruf_defaults)


@router.get("/config/advanced")
async def get_advanced(request: Request) -> dict:
    return await asyncio.to_thread(_runtime(request).advanced_view)


@router.post("/config/advanced/check")
async def check_advanced(request: Request) -> dict:
    body = await _body(request, AdvancedDraft)
    return await asyncio.to_thread(_runtime(request).check_advanced, body.zuruf_settings)


@router.post("/conversation/start")
async def conversation_start(request: Request) -> dict:
    return await _runtime(request).start_conversation()


@router.post("/conversation/message")
async def conversation_message(request: Request) -> dict:
    body = await _body(request, SpeakRequest)
    return await _runtime(request).send_message(body.text)


@router.post("/conversation/stop")
async def conversation_stop(request: Request) -> dict:
    return await _runtime(request).stop_conversation()


@router.post("/conversation/stop-and-clear")
async def conversation_stop_and_clear(request: Request) -> dict:
    return await _runtime(request).stop_and_clear()


@router.post("/interactions/dialog-test")
async def dialog_test(request: Request) -> dict:
    body = await _body(request, DialogTestRequest)
    return await _runtime(request).test_dialog(body.action, yield_next=body.yield_next, phrase=body.phrase)


@router.post("/speech/speak")
async def speech_speak(request: Request) -> dict:
    body = await _body(request, SpeakRequest)
    return await _runtime(request).speak(body.text, action_key=body.action_key, delivery=body.delivery, motion=body.motion)


@router.post("/speech/stop")
async def speech_stop(request: Request) -> dict:
    return await _runtime(request).stop_speech()


@router.post("/motions/execute")
async def motions_execute(request: Request) -> dict:
    body = await _body(request, MotionRequest)
    return await _runtime(request).execute_motion(body.motion)


@router.post("/motions/stop")
async def motions_stop(request: Request) -> dict:
    return await _runtime(request).stop_motion()


@router.get("/content")
def list_content(request: Request, kind: str | None = None) -> list:
    return _runtime(request).store.list_content(kind)


@router.post("/content")
async def create_content(request: Request) -> dict:
    body = await _body(request, ContentWrite)
    return _runtime(request).store.create_content(body.kind, body.name, body.markdown)


@router.get("/content/{item_id}")
def get_content(item_id: str, request: Request) -> dict:
    item = _runtime(request).store.get_content(item_id)
    if item is None:
        raise ApiError(404, "content not found")
    return item


@router.put("/content/{item_id}")
async def update_content(item_id: str, request: Request) -> dict:
    body = await _body(request, ContentUpdate)
    item = _runtime(request).store.update_content(item_id, body.name, body.markdown)
    if item is None:
        raise ApiError(404, "content not found")
    return item


@router.get("/content/{item_id}/references")
def content_references(item_id: str, request: Request) -> dict:
    from nao_fair.operator_state import references
    return references(_runtime(request), 'content', item_id)


@router.delete("/content/{item_id}")
def delete_content(item_id: str, request: Request, replacement_id: str | None = None) -> dict:
    return _delete_library(request, 'content', item_id, replacement_id)


def _delete_library(request: Request, category: str, item_id: str, replacement_id: str | None) -> dict:
    from nao_fair.operator_state import references
    runtime = _runtime(request)
    with runtime.lock:
        if references(runtime, category, item_id)['applied']:
            raise ApiError(409, 'Der Baustein ist aktuell übernommen. Zuerst einen anderen Baustein übernehmen.')
        try:
            deleted = runtime.store.remove_with_replacement(category, item_id, replacement_id)
        except ValueError as exc:
            raise ApiError(409, str(exc)) from exc
    if not deleted: raise ApiError(404, 'Element wurde nicht gefunden. Bitte die Liste neu laden.')
    return {'deleted': item_id}


@router.get("/scenarios")
def list_scenarios(request: Request) -> list:
    return _runtime(request).store.list_scenarios()


@router.post("/scenarios")
async def create_scenario(request: Request) -> dict:
    body = await _body(request, ScenarioWrite)
    document = _runtime(request).validate_scenario(body)
    return _runtime(request).store.create_scenario(body.name.strip(), body.description.strip(), document)


@router.get("/scenarios/{scenario_id}")
def get_scenario(scenario_id: str, request: Request) -> dict:
    item = _runtime(request).store.get_scenario(scenario_id)
    if item is None:
        raise ApiError(404, "scenario not found")
    return item


@router.put("/scenarios/{scenario_id}")
async def update_scenario(scenario_id: str, request: Request) -> dict:
    body = await _body(request, ScenarioWrite)
    if _runtime(request).store.get_scenario(scenario_id) is None:
        raise ApiError(404, "scenario not found")
    document = _runtime(request).validate_scenario(body)
    item = _runtime(request).store.update_scenario(scenario_id, body.name.strip(), body.description.strip(), document)
    if item is None:
        raise ApiError(404, "scenario not found")
    return item


@router.delete("/scenarios/{scenario_id}")
async def delete_scenario(scenario_id: str, request: Request) -> JSONResponse:
    body = await _body(request, ConfirmDelete)
    if not body.confirm:
        raise ApiError(400, "confirmation required")
    if not _runtime(request).store.delete_scenario(scenario_id):
        raise ApiError(404, "scenario not found")
    return JSONResponse({"deleted": scenario_id})


@router.get("/secrets")
def get_secrets(request: Request) -> dict:
    return _runtime(request).secrets.snapshot()


@router.put("/secrets/{slot}")
async def put_secret(slot: str, request: Request) -> dict:
    if slot not in SLOTS:
        raise ApiError(404, "unknown secret slot")
    body = await _body(request, SecretWrite)
    try:
        status = _runtime(request).secrets.put(slot, body.value)
    except ValueError as exc:
        raise ApiError(400, "secret value is empty") from exc
    return {"slot": slot, "status": status}


@router.delete("/secrets/{slot}")
def delete_secret(slot: str, request: Request) -> dict:
    if slot not in SLOTS:
        raise ApiError(404, "unknown secret slot")
    status = _runtime(request).secrets.delete(slot)
    return {"slot": slot, "status": status}


@router.get('/system')
async def system_status(request: Request, probe: bool = False) -> dict:
    from nao_fair.operator_state import system_report
    return await system_report(_runtime(request), probe)


@router.get("/programs")
async def programs(request: Request) -> dict:
    return await request.app.state.programs.snapshot()


@router.post("/programs/{program_id}/install")
async def install_program(program_id: str, request: Request) -> dict:
    from nao_fair.programs import InstallRequest
    body = await _body(request, InstallRequest)
    if not body.confirm:
        raise ApiError(400, "Die Installation muss bestätigt werden.")
    return await request.app.state.programs.begin(program_id, body.password)


@router.post("/programs/install/hostkey")
async def program_hostkey(request: Request) -> dict:
    from nao_fair.programs import HostKeyRequest
    body = await _body(request, HostKeyRequest)
    return request.app.state.programs.decide_hostkey(body.accept)


@router.post("/programs/install/password")
async def program_password(request: Request) -> dict:
    from nao_fair.programs import PasswordRequest
    body = await _body(request, PasswordRequest)
    return request.app.state.programs.retry_password(body.password)
