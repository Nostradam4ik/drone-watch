from typing import Any

from fastapi import APIRouter, Request

from dronewatch.service.app_runtime import AdminDep, RuntimeDep
from dronewatch.service.audit import AuditEntry
from dronewatch.service.dashboard_web import audit_or_503, client_ip

router = APIRouter()


@router.get("/api/audit")
def get_audit(ident: AdminDep, request: Request, rt: RuntimeDep, limit: int = 100) -> list[dict[str, Any]]:
    """Журнал дій, найновіші першими (limit 1..1000). Читання журналу саме є дією: пишеться `audit_read`, а не записалось,
    рядків не віддаємо (503)."""
    rows = rt.engine.audit.read(limit)
    audit_or_503(request, AuditEntry(ident.user, ident.role, "audit_read", f"limit={max(1, min(1000, limit))}", "ok", client_ip(request)))
    return rows
