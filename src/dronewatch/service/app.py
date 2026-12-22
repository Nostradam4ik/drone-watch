"""HTTP/WebSocket-сервіс поверх Engine. Запуск: python -m uvicorn dronewatch.service.app:app --port 8000

Увесь робочий стан сервісу (рушій, MQTT, WebSocket-клієнти, задача скану) лежить в одному об'єкті Runtime в `app.state.runtime`,
а не в глобальних змінних модуля. Його створює lifespan, обробники отримують через залежність `get_runtime`, а тест підставляє
власний. Тож два застосунки в одному процесі не ділять стан, а «рушій ще не створено» це явна помилка 503, а не `None`."""
import asyncio
import contextlib
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from dronewatch.service import (
    assistant_routes,
    audit_routes,
    config,
    dashboard_assets,
    dashboard_web,
    event_routes,
    ha,
    incident_routes,
    layout_routes,
    status_routes,
)
from dronewatch.service.ai.rag import IncidentIndex
from dronewatch.service.app_bootstrap import build_ai as build_ai
from dronewatch.service.app_bootstrap import build_dashboard_access as build_dashboard_access
from dronewatch.service.app_bootstrap import build_engine as build_engine
from dronewatch.service.app_bootstrap import build_ha as build_ha
from dronewatch.service.app_bootstrap import build_runtime as build_runtime
from dronewatch.service.app_bootstrap import check_audit_chain as check_audit_chain
from dronewatch.service.app_runtime import AdminDep as AdminDep
from dronewatch.service.app_runtime import AiRuntime as AiRuntime
from dronewatch.service.app_runtime import OperatorDep as OperatorDep
from dronewatch.service.app_runtime import Runtime as Runtime
from dronewatch.service.app_runtime import RuntimeDep as RuntimeDep
from dronewatch.service.app_runtime import ScanHealth as ScanHealth
from dronewatch.service.app_runtime import default_db_path as default_db_path
from dronewatch.service.app_runtime import get_runtime as get_runtime
from dronewatch.service.assistant_routes import AskRequest as AskRequest
from dronewatch.service.assistant_routes import AskResponse as AskResponse
from dronewatch.service.audit import AuditEntry as AuditEntry
from dronewatch.service.dashboard_assets import APP_FILES as APP_FILES
from dronewatch.service.dashboard_assets import VENDOR_FILES as VENDOR_FILES
from dronewatch.service.dashboard_auth import (
    SessionStoreError,
    has_role,
)
from dronewatch.service.dashboard_web import DashboardAccess
from dronewatch.service.engine import Alert
from dronewatch.service.engine import Engine as Engine
from dronewatch.service.event_routes import MAX_HTTP_BATCH as MAX_HTTP_BATCH
from dronewatch.service.event_routes import Detection as Detection
from dronewatch.service.incident_routes import ReviewRequest as ReviewRequest
from dronewatch.service.incident_routes import read_incidents as read_incidents
from dronewatch.service.status_routes import health as health
from dronewatch.service.store import StoreError

log = logging.getLogger("dronewatch")
BASE = Path(__file__).resolve().parent
SCAN_ERRORS_BEFORE_RESET = 5   # стільки збоїв скану поспіль, і трекер скидається (стан міг зіпсуватися)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Без цього Python показує лише WARNING і вище, а журнал входів оператора (INFO) не було б видно.
    # Лише при старті сервісу: при імпорті модуля це засмічувало б вивід тестів.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load(os.environ.get("CONFIG", BASE / "config.yaml"))
    runtime = build_runtime(cfg)
    runtime.audit_status = check_audit_chain(runtime)
    if runtime.ha:
        runtime.ha.start()
    if runtime.mqtt:
        runtime.mqtt.start()
    app.state.runtime = runtime
    app.state.access = build_dashboard_access(cfg)
    runtime.scan_task = asyncio.create_task(scan_loop(app, runtime))
    runtime.scan_task.add_done_callback(_scan_task_done)
    yield
    runtime.scan_task.cancel()
    if runtime.mqtt:
        runtime.mqtt.stop()
    if runtime.ha:
        runtime.ha.shutdown()
    runtime.engine.close()


app = FastAPI(title="Drone Watch", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)   # схема API не публічна
app.include_router(dashboard_web.router)
HA_OPEN_PATHS = frozenset({"/readyz", "/api/health"})   # лише вони відповідають і резерву: балансувальнику й моніторингу
HA_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@app.middleware("http")
async def ha_gate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Резерв нічого не віддає людям (його треки мають інші номери, ніж у лідера); лідер без оренди (DEGRADED) віддає перегляд і
    приймає події датчиків, але змін не робить. Без HA ворота нічого не змінюють. Це другий рубіж: перший `/readyz` у балансувальника."""
    rt: Runtime | None = getattr(request.app.state, "runtime", None)
    if rt is not None and rt.ha is not None and request.url.path not in HA_OPEN_PATHS:
        role = rt.ha.elector.role
        if role is ha.Role.STANDBY or (role is ha.Role.DEGRADED and request.method in HA_CHANGING_METHODS
                                        and request.url.path != "/api/events"):
            return JSONResponse({"detail": "Ця копія зараз резерв чи без оренди лідера"}, status_code=503, headers={"Retry-After": "3"})
    return await call_next(request)


app.middleware("http")(dashboard_web.add_security_headers)
app.add_middleware(dashboard_web.BodyLimitMiddleware)   # зовнішній шар: завелике тіло відсікається до будь-якого розбору


@app.exception_handler(SessionStoreError)
async def session_store_error(request: Request, exc: SessionStoreError) -> JSONResponse:
    """Спільне сховище сесій недоступне: 503 (fail-closed), без подробиць."""
    return JSONResponse({"detail": "Сховище сесій недоступне"}, status_code=503, headers={"Retry-After": "5"})


@app.exception_handler(ha.NotActiveError)
@app.exception_handler(ha.FencedError)
async def ha_not_leader(request: Request, exc: Exception) -> JSONResponse:
    """Немає чинної оренди (чи її перехопив інший): змін не робимо, 503 без подробиць."""
    return JSONResponse({"detail": "Немає чинної оренди лідера"}, status_code=503, headers={"Retry-After": "3"})


@app.exception_handler(StoreError)
async def store_error(request: Request, exc: StoreError) -> JSONResponse:
    """Сховище (PostgreSQL) недоступне: 503 без подробиць (у тексті драйвера може бути адреса сервера)."""
    return JSONResponse({"detail": "Сховище недоступне"}, status_code=503, headers={"Retry-After": "5"})


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 без значень, що не пройшли перевірку. Стандартна відповідь їх відлунює (`input`), а NaN/Infinity Starlette
    не вміє серіалізувати в JSON: клієнт отримував 500 замість 422. Заодно не повертаємо відправнику його ж дані."""
    return JSONResponse({"detail": [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]}, status_code=422)


def _scan_task_done(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        log.critical("цикл сканів завершився: %r. Трекінг не працює, /api/health повертає 503", task.exception())


async def _index_alert_in_background(index: IncidentIndex, alert: Alert) -> None:
    """Qdrant/ембединги — мережевий виклик; asyncio.to_thread не дає йому заблокувати event loop (WebSocket, HTTP)
    на час запиту. Ловимо геть усе (не лише AiUnavailable): непередбачена помилка самого клієнта Qdrant не має
    права дійти до scan_step і порахуватись помилкою скану чи спричинити скидання трекера."""
    row = {**alert, "sensors": ",".join(alert["sensors"])}
    try:
        await asyncio.to_thread(index.index, str(uuid.uuid4()), row)
    except Exception as e:
        log.warning("AI: не вдалося проіндексувати інцидент у Qdrant: %s", e)


def _schedule_ai_indexing(rt: Runtime, alert: Alert) -> None:
    assert rt.ai is not None
    task = asyncio.create_task(_index_alert_in_background(rt.ai.index, alert))
    rt.ai_tasks.add(task)
    task.add_done_callback(rt.ai_tasks.discard)


SEND_TIMEOUT_S = 1.0   # клієнт, що не прийняв кадр за цей час, відстає надто: відключаємо, а не гальмуємо скани решти


async def _send(rt: Runtime, ws: WebSocket, payload: dict[str, Any]) -> None:
    try:
        await asyncio.wait_for(ws.send_json(payload), SEND_TIMEOUT_S)
    except Exception:   # обрив, помилка або таймаут (TimeoutError): прибираємо клієнта з розсилки
        rt.clients.pop(ws, None)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(code=1013), SEND_TIMEOUT_S)


async def broadcast(rt: Runtime, access: DashboardAccess, payload: dict[str, Any]) -> None:
    """Шле стан усім WebSocket-клієнтам паралельно й з таймаутом: повільний клієнт не гальмує інших і скани.
    Сесії, що скінчилися (або вийшли), закриває замість розсилки."""
    sends = []
    clients = list(rt.clients.items())
    try:   # у потоці: спільне сховище сесій (Redis) блокує, а цикл подій не має чекати
        valid = await asyncio.to_thread(lambda: [access.session_valid(token) for _, token in clients])
    except SessionStoreError:
        log.error("сховище сесій недоступне: розсилку пропущено (fail-closed)")
        return
    for (ws, _token), ok in zip(clients, valid, strict=True):
        if not ok:   # сесія скінчилась або користувач вийшов: клієнту більше нічого не шлемо
            rt.clients.pop(ws, None)
            with contextlib.suppress(Exception):
                await ws.close(code=1008)
            continue
        sends.append(_send(rt, ws, payload))
    if sends:
        await asyncio.gather(*sends)


async def scan_step(app: FastAPI, rt: Runtime) -> None:
    """Один скан. Будь-який збій тут не має зупиняти трекінг: ловимо, рахуємо, логуємо й живемо далі."""
    sh = rt.scan
    try:
        truth = None
        if rt.demo_src is not None:
            events, truth, done = rt.demo_src.poll()
            rt.engine.ingest(events)
            if done:
                rt.engine.reset()
                rt.demo_src.restart()
        new_alerts = rt.engine.tick()
        payload = {"type": "state", **rt.engine.state(truth), "alerts": rt.engine.alerts[:30],
                   "mqtt": rt.mqtt.status() if rt.mqtt else None}
        await broadcast(rt, getattr(app.state, "access", None) or DashboardAccess(), payload)
        if rt.ai is not None:
            for alert in new_alerts:
                _schedule_ai_indexing(rt, alert)
    except Exception as e:  # CancelledError сюди не потрапляє (це BaseException), тож зупинка сервісу працює
        sh.errors += 1
        sh.consecutive += 1
        sh.last_error = f"{type(e).__name__}: {e}"
        rt.engine.count("scan_errors")
        if sh.consecutive == 1 or sh.consecutive % 20 == 0:   # не засмічуємо лог 2 рядками на секунду
            log.exception("збій скану (поспіль: %d, усього: %d)", sh.consecutive, sh.errors)
        if sh.consecutive == SCAN_ERRORS_BEFORE_RESET:
            log.error("%d збоїв поспіль: скидаю трекер (журнал інцидентів лишається)", sh.consecutive)
            try:
                rt.engine.reset()
            except Exception:
                log.exception("скидання трекера теж не вдалося")
    else:
        sh.consecutive = 0
        sh.last_ok = time.time()


async def scan_loop(app: FastAPI, rt: Runtime) -> None:
    while True:
        await scan_step(app, rt)
        await asyncio.sleep(rt.engine.scan_dt)


app.include_router(dashboard_assets.router)
app.include_router(layout_routes.router)
app.include_router(status_routes.router)
app.include_router(event_routes.router)
app.include_router(incident_routes.router)
app.include_router(assistant_routes.router)
app.include_router(audit_routes.router)


@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    rt: Runtime | None = getattr(websocket.app.state, "runtime", None)
    access: DashboardAccess = getattr(websocket.app.state, "access", None) or DashboardAccess()
    if rt is not None and rt.ha is not None and rt.ha.elector.role is ha.Role.STANDBY:
        await websocket.close(code=1013)   # резерв людям нічого не віддає
        return
    try:
        ident = await asyncio.to_thread(access.identity, websocket)
    except SessionStoreError:
        await websocket.close(code=1013)   # спробуйте пізніше: сховище сесій недоступне
        return
    # до accept: відмова тут стає HTTP 403 на рукостисканні, WebSocket навіть не відкривається. Origin захищає від чужих сайтів.
    # Роль перевіряється тут явно (WebSocket не проходить через require_role): невідома роль = відмова, як і в HTTP
    if rt is None or ident is None or not has_role(ident.role, "viewer") or not dashboard_web.origin_ok(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    rt.clients[websocket] = access.token(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        rt.clients.pop(websocket, None)
