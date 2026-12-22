import logging
import sqlite3
import zlib
from contextlib import closing
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from dronewatch.service.app_runtime import OperatorDep, RuntimeDep
from dronewatch.service.audit import AuditEntry, AuditError
from dronewatch.service.dashboard_web import AUDIT_UNAVAILABLE, client_ip, json_post_guard, require_role
from dronewatch.service.replay import read_replay
from dronewatch.service.store import SqliteStore, Store, StoreError

log = logging.getLogger("dronewatch")

router = APIRouter()


def read_incidents(src: str | Store, limit: int = 100, status: str | None = None) -> list[dict[str, Any]]:
    """`src`: шлях до файлу SQLite або Store. З'єднання окреме на запит і закривається; LIMIT -1 у SQLite = «без ліміту», тож clamp
    знизу. status=new відповідає й NULL (рядки, записані до появи рішень оператора). PostgreSQL: лише читання."""
    where, args = ("WHERE COALESCE(status,'new') = ?", (status,)) if status else ("", ())
    store = SqliteStore(src) if isinstance(src, str) else src
    with closing(store.connect(readonly=store.kind == "postgres")) as db:
        cur = db.execute(f"SELECT * FROM incidents {where} ORDER BY id DESC LIMIT ?", (*args, max(1, min(limit, 1000))))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


@router.get("/api/incidents", dependencies=[Depends(require_role("viewer"))])
def incidents(rt: RuntimeDep, limit: int = 100,
              status: Literal["new", "confirmed", "dismissed"] | None = None) -> list[dict[str, Any]]:
    try:
        return read_incidents(rt.get_store(), limit, status)
    except StoreError as e:
        log.error("журнал інцидентів недоступний: %s", e)   # без тексту драйвера: у ньому може бути адреса сервера
        raise HTTPException(503, "Сховище інцидентів недоступне") from None


@router.get("/api/incidents/{incident_id}/replay", dependencies=[Depends(require_role("viewer"))])
def incident_replay(incident_id: int, rt: RuntimeDep) -> dict[str, Any]:
    """Кадри цілей навколо тривоги (див. replay.py) для відтворення на карті. Лише читання. 404: інциденту чи запису немає
    (старі інциденти, вимкнений запис, прибрані за терміном)."""
    try:
        found = read_replay(rt.get_store(), incident_id)
    except StoreError as e:
        log.error("відтворення інциденту %s: сховище недоступне: %s", incident_id, e)
        raise HTTPException(503, "Сховище інцидентів недоступне") from None
    except (ValueError, sqlite3.Error, zlib.error) as e:   # зіпсований запис: не віддаємо напіввідновлене
        log.error("відтворення інциденту %s не прочитано: %s", incident_id, e)
        raise HTTPException(500, "Запис відтворення пошкоджено") from e
    if found is None:
        raise HTTPException(404, "Запису відтворення для цього інциденту немає")
    return found


class ReviewRequest(BaseModel):
    status: Literal["new", "confirmed", "dismissed"]
    note: str | None = Field(default=None, max_length=500)


@router.post("/api/incidents/{incident_id}/review", dependencies=[Depends(json_post_guard)])
def review_incident(incident_id: int, body: ReviewRequest, ident: OperatorDep, request: Request, rt: RuntimeDep) -> dict[str, Any]:
    """Рішення оператора (підтвердити/відхилити/повернути в new). Автор береться з сесії; нічого не пригнічує.
    Рішення й рядок журналу пишуться в одній транзакції: журнал не записався, рішення теж немає (503)."""
    entry = AuditEntry(ident.user, ident.role, "review", f"incident={incident_id} status={body.status}", "ok", client_ip(request))
    try:
        row = rt.engine.review_incident(incident_id, body.status, ident.user, body.note, audit=entry)
    except AuditError as e:
        log.error("%s", e)
        raise HTTPException(503, AUDIT_UNAVAILABLE) from e
    if row is None:
        raise HTTPException(404, "Інциденту з таким id немає")
    return row
