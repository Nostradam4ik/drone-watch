import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from dronewatch.service import ha
from dronewatch.service.app_runtime import RuntimeDep
from dronewatch.service.dashboard_web import current_user, require_role
from dronewatch.service.engine import SensorStatus

router = APIRouter()


@router.get("/api/health", response_model=None)   # повертає то dict, то JSONResponse(503): моделі відповіді тут нема
def health(user: Annotated[str | None, Depends(current_user)], rt: RuntimeDep) -> dict[str, Any] | JSONResponse:
    """Для healthcheck і моніторингу. 503, якщо цикл сканів помер або давно не було жодного успішного скану.
    Без входу віддає лише {"ok": ...}: імена втрачених датчиків, адреса брокера й тексти помилок це вже подробиці для оператора."""
    now, sh = time.time(), rt.scan
    stale_after = max(5.0, 10 * rt.engine.scan_dt)
    last = sh.last_ok if sh.last_ok is not None else sh.started
    scanning = rt.scan_task is not None and not rt.scan_task.done() and now - last <= stale_after
    if user is None:
        return {"ok": True} if scanning else JSONResponse({"ok": False}, status_code=503)
    lost = rt.engine.degraded()
    body = {"ok": scanning, "degraded": bool(lost), "lost_sensors": lost, "auth": rt.engine.auth is not None,
            "mode": "demo" if rt.demo else "live", "scans": rt.engine.stats["scans"],
            "scan": {"errors": sh.errors, "consecutive_errors": sh.consecutive, "last_error": sh.last_error,
                     "last_ok_age_s": round(now - sh.last_ok, 1) if sh.last_ok is not None else None},
            "mqtt": rt.mqtt.status() if rt.mqtt else None,
            "storage": {"ok": rt.engine.db_healthy, "backend": rt.get_store().kind},
            "audit": ({"ok": rt.audit_status.ok, "rows": rt.audit_status.rows, "broken_at": rt.audit_status.broken_at}
                      if rt.audit_status else None)}   # результат старту, не перевірка зараз: verify() тримає замок рушія
    if rt.ha is not None:
        body["ha"] = {"role": rt.ha.elector.role.value, "epoch": rt.ha.elector.epoch, "instance": rt.ha.instance_id}
    return body if scanning else JSONResponse(body, status_code=503)


@router.get("/readyz", include_in_schema=False)
def readyz(rt: RuntimeDep) -> JSONResponse:
    """Для балансувальника: 200 лише там, де люди бачать систему. Без HA завжди готові; резерв 503; DEGRADED 200 (інакше при
    падінні Redis не лишилось би жодної копії, що показує тривоги)."""
    if rt.ha is None:
        return JSONResponse({"ready": True, "role": "single"})
    role = rt.ha.elector.role
    ready = role is not ha.Role.STANDBY
    return JSONResponse({"ready": ready, "role": role.value}, status_code=200 if ready else 503)


@router.get("/api/sensors", dependencies=[Depends(require_role("viewer"))])
def sensors(rt: RuntimeDep) -> list[SensorStatus]:
    """Стан здоровʼя кожного датчика: OK / WAITING / LOST."""
    return list(rt.engine.sensor_status().values())


@router.get("/api/state", dependencies=[Depends(require_role("viewer"))])
def state(rt: RuntimeDep) -> dict[str, Any]:
    return rt.engine.state()
