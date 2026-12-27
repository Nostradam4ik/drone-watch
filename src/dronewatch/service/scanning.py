"""Цикл сканування, розсилка стану та фонове індексування тривог."""
import asyncio
import contextlib
import logging
import time
from typing import Any

from fastapi import FastAPI, WebSocket

from dronewatch.service.app_runtime import Runtime
from dronewatch.service.dashboard_auth import SessionStoreError
from dronewatch.service.dashboard_web import DashboardAccess
from dronewatch.service.engine import Alert

log = logging.getLogger("dronewatch")
SCAN_ERRORS_BEFORE_RESET = 5   # стільки збоїв скану поспіль, і трекер скидається (стан міг зіпсуватися)


def _scan_task_done(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        log.critical("цикл сканів завершився: %r. Трекінг не працює, /api/health повертає 503", task.exception())


SEND_TIMEOUT_S = 1.0   # клієнт, що не прийняв кадр за цей час, відстає надто: відключаємо, а не гальмуємо скани решти


async def _deliver(rt: Runtime, ws: WebSocket, payload: dict[str, Any], valid: bool) -> None:
    try:
        if valid:
            try:
                async with asyncio.timeout(SEND_TIMEOUT_S):
                    await ws.send_json(payload)
                return
            except Exception:
                rt.clients.pop(ws, None)
        with contextlib.suppress(Exception):
            async with asyncio.timeout(SEND_TIMEOUT_S):
                await ws.close(code=1013 if valid else 1008)
    finally:
        if rt.sends.get(ws) is asyncio.current_task():
            rt.sends.pop(ws, None)


async def broadcast(rt: Runtime, access: DashboardAccess, payload: dict[str, Any]) -> None:
    """Шле стан усім WebSocket-клієнтам паралельно й з таймаутом: повільний клієнт не гальмує інших і скани.
    Сесії, що скінчилися (або вийшли), закриває замість розсилки."""
    clients = list(rt.clients.items())
    try:   # у потоці: спільне сховище сесій (Redis) блокує, а цикл подій не має чекати
        valid = await asyncio.to_thread(lambda: [access.session_valid(token) for _, token in clients])
    except SessionStoreError:
        log.error("сховище сесій недоступне: розсилку пропущено (fail-closed)")
        return
    for (ws, _token), ok in zip(clients, valid, strict=True):
        if ws not in rt.clients:
            continue
        pending = rt.sends.get(ws)
        if not ok:
            rt.clients.pop(ws, None)
            if pending is not None:
                pending.cancel()
        elif pending is not None:
            continue   # не накопичуємо застарілі кадри для повільного клієнта
        rt.sends[ws] = asyncio.create_task(_deliver(rt, ws, payload, ok))
    if clients:
        await asyncio.sleep(0)   # даємо старт надсиланню, не чекаємо відповіді


def _submit_for_indexing(rt: Runtime, alerts: list[Alert], epoch: int | None) -> None:
    """Збій тут не помилка скану: пошук схожих не варто скидання трекера."""
    assert rt.ai is not None
    for alert in alerts:
        try:
            rt.ai.indexer.submit({**alert, "sensors": ",".join(alert["sensors"])}, lambda: rt.leads(epoch))
        except Exception as e:   # лог звідси міг би затримати скан, тож пише його потік черги
            with contextlib.suppress(Exception):
                rt.ai.indexer.reject(f"не вдалося поставити тривогу в чергу ({type(e).__name__}: {e})")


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
        leading, epoch = rt.engine.active, rt.engine.epoch   # хто ми зараз, а не після розсилки
        payload = {"type": "state", **rt.engine.state(truth), **rt.engine.alert_frame(),
                   "mqtt": rt.mqtt.status() if rt.mqtt else None}
        await broadcast(rt, getattr(app.state, "access", None) or DashboardAccess(), payload)
        if rt.ai is not None and leading:   # резерв бачить ті самі тривоги: платить і пише лише лідер
            _submit_for_indexing(rt, new_alerts, epoch)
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
