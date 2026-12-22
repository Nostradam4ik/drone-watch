"""Цикл сканування, розсилка стану та фонове індексування тривог."""
import asyncio
import contextlib
import logging
import time
import uuid
from typing import Any

from fastapi import FastAPI, WebSocket

from dronewatch.service.ai.rag import IncidentIndex
from dronewatch.service.app_runtime import Runtime
from dronewatch.service.dashboard_auth import SessionStoreError
from dronewatch.service.dashboard_web import DashboardAccess
from dronewatch.service.engine import Alert

log = logging.getLogger("dronewatch")
SCAN_ERRORS_BEFORE_RESET = 5   # стільки збоїв скану поспіль, і трекер скидається (стан міг зіпсуватися)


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
