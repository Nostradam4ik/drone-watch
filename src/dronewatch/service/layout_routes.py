"""Карта, конфігурація, розстановка датчиків і покриття."""
import asyncio
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.requests import HTTPConnection
from fastapi.responses import FileResponse, Response

from dronewatch.fusion.models import Sensor
from dronewatch.service import coverage, dashboard_web, layout
from dronewatch.service.app_runtime import AdminDep, Runtime, RuntimeDep
from dronewatch.service.audit import AuditEntry
from dronewatch.service.dashboard_web import (
    Identity,
    audit_best_effort,
    audit_or_503,
    client_ip,
    json_post_guard,
    require_role,
    same_origin_guard,
)
from dronewatch.service.demo import make_sensors
from dronewatch.service.occlusion import LineOfSight

router = APIRouter()
DroneSize = Literal["nano", "micro", "mini", "small"]   # класи fusion.detection.SIZES: для якого дрона рахувати покриття


def coverage_sight(rt: Runtime, with_trees: bool) -> LineOfSight | None:
    """Лінія видимості для одного запиту покриття: звичайна, а на прохання ще й з деревами."""
    if not with_trees or rt.trees is None:
        return rt.los
    return LineOfSight(rt.los.buildings if rt.los else None, rt.los.terrain if rt.los else None, rt.trees)


@router.get("/map/paris.pmtiles", dependencies=[Depends(require_role("viewer"))], include_in_schema=False)
def map_pmtiles(rt: RuntimeDep) -> Response:
    """Власна карта одним файлом. Браузер читає її діапазонами (Range), це вміє FileResponse. Потрібен вхід: за самим
    файлом видно, яку ділянку покриває система."""
    if rt.map_file is None:
        return Response(status_code=404)
    return FileResponse(rt.map_file, media_type="application/octet-stream", headers={"Cache-Control": "private, max-age=3600"})


@router.get("/api/config", dependencies=[Depends(require_role("viewer"))])
def get_config(rt: RuntimeDep) -> dict[str, Any]:
    return {**rt.engine.config(), "demo": rt.demo, "map": {"mode": dashboard_web.map_mode(rt)},
            "editable": rt.demo_src is not None, "sensor_types": layout.type_catalog(), "max_sensors": layout.MAX_SENSORS,
            "layout_limit_m": layout.LIMIT_M, "zone_rule": {"buffer": layout.BUFFER_FRAC, "critical": layout.CRITICAL_FRAC}}


def apply_layout(rt: Runtime, sensors: list[Sensor]) -> dict[str, Any]:
    """Підміна розстановки в демо: зони виводяться з нових радарів. Без await між кроками: цикл сканів іде в тому ж потоці
    й не побачить напіврозстановку."""
    if rt.demo_src is None:
        raise HTTPException(409, "розстановка датчиків доступна лише в демо-режимі: у бойовому датчики мають ключі й задаються конфігом")
    rt.demo_src.set_sensors(sensors)
    rt.engine.set_sensors(sensors, layout.derive_zones(sensors))
    return {**rt.engine.config(), "demo": rt.demo}


async def audited_change[T](conn: HTTPConnection, ident: Identity, action: str, target: str, change: Callable[[], T]) -> T:
    """Зміна стану з журналом: спершу `started` (не записалось, дії немає: 503), потім дія, потім `ok` чи `error`.
    Результат пишеться «як вийде»: дія вже відбулася, і відкотити її через збій журналу було б гірше (стан наполовину).
    Запис у SQLite іде в потоці, щоб не блокувати цикл подій; сама зміна `change()` лишається в циклі, бо рушій живе в ньому."""
    def entry(result: str) -> AuditEntry:
        return AuditEntry(ident.user, ident.role, action, target, result, client_ip(conn))
    await asyncio.to_thread(audit_or_503, conn, entry("started"))
    try:
        done = change()
    except Exception:   # зокрема HTTPException 409: спроба була, і журнал це показує
        await asyncio.to_thread(audit_best_effort, conn, entry("error"))
        raise
    await asyncio.to_thread(audit_best_effort, conn, entry("ok"))
    return done


@router.put("/api/layout", dependencies=[Depends(json_post_guard)])
async def put_layout(ident: AdminDep, request: Request, body: layout.Layout, rt: RuntimeDep) -> dict[str, Any]:
    """Нова розстановка (повний список датчиків): додати, пересунути чи прибрати датчик це одна атомарна заміна."""
    return await audited_change(request, ident, "layout_save", f"sensors={len(body.sensors)}", lambda: apply_layout(rt, layout.build(body)))


@router.get("/api/coverage", dependencies=[Depends(require_role("viewer"))])
def get_coverage(rt: RuntimeDep, floor: bool = False, trees: bool = False, accuracy: bool = False,
                 target: DroneSize = "micro") -> dict[str, Any]:
    """Покриття буферної зони поточними датчиками рушія (будь-який режим): те, що дашборд підсвічує за замовчуванням."""
    return coverage.coverage(list(rt.engine.sensors.values()), rt.engine.zones, coverage_sight(rt, trees), rt.target_alt, floor,
                             accuracy, target)


@router.post("/api/coverage", dependencies=[Depends(json_post_guard)])
def post_coverage(_: AdminDep, body: layout.Layout, rt: RuntimeDep, floor: bool = False,
                  trees: bool = False, accuracy: bool = False, target: DroneSize = "micro") -> dict[str, Any]:
    """Що покриває ця розстановка в буферній зоні (клітинки з класом). Нічого не змінює: лише рахує для підсвітки в редакторі.
    Лише для admin (інструмент редактора), але в журнал не пишеться: стану не змінює, а редактор кличе його щокілька сотень мс
    під час перетягування, і журнал (та SQLite-коміти в циклі подій) потонули б у попередніх переглядах.
    Звичайний `def`, не `async`: рахунок іде 100-200 мс, тож він у потоці й не тримає цикл подій (прийом подій, кадри)."""
    return coverage.coverage(layout.build(body), None, coverage_sight(rt, trees), rt.target_alt, floor, accuracy, target)


@router.delete("/api/layout", dependencies=[Depends(same_origin_guard)])
async def reset_layout(ident: AdminDep, request: Request, rt: RuntimeDep) -> dict[str, Any]:
    """Повернути вбудовані датчики демо."""
    return await audited_change(request, ident, "layout_reset", "reset", lambda: apply_layout(rt, make_sensors()))
