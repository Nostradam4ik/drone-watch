from typing import Annotated

from fastapi import APIRouter, Body, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from dronewatch.service.app_runtime import RuntimeDep
from dronewatch.service.radar_class import target_class as normalize_target_class

router = APIRouter()


MAX_HTTP_BATCH = 1000          # подій в одному POST /api/events; більше відхиляється (422) ще до обробки


class Detection(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)   # JSON-літерали NaN/Infinity Python приймає, а фільтру вони шкодять: 422
    sensor_id: str
    ts: float | None = None             # обовʼязковий для детекції (рушій відхилить без нього), не потрібен для heartbeat
    azimuth_deg: float | None = None   # обовʼязковий для детекції, не потрібен для heartbeat
    heartbeat: bool = False            # «я живий, але нічого не бачу»
    range_m: float | None = None
    elevation_deg: float | None = None
    target_class: Annotated[str | None, BeforeValidator(normalize_target_class)] = None
    drone_model: str | None = Field(default=None, max_length=40)   # ключ моделі з RF-детектора (див. catalog.py)


@router.post("/api/events", response_model=None)   # то dict, то JSONResponse(401)
def post_events(events: Annotated[list[Detection], Body(max_length=MAX_HTTP_BATCH)], rt: RuntimeDep,
                x_api_key: Annotated[str | None, Header()] = None) -> dict[str, int] | JSONResponse:
    """Ключ датчика в заголовку X-API-Key (не в тілі: тіла частіше потрапляють у логи). Ключ належить одному датчику:
    події інших датчиків у цьому ж запиті відхиляються. 401, якщо жодної події не прийнято через ключ."""
    r = rt.engine.ingest_detailed([{**e.model_dump(), "key": x_api_key} for e in events])
    if rt.ha is not None and rt.ha.relay is not None and r.relay:
        rt.ha.relay.publish(r.relay)   # резерв бачить ті самі події (без ключів); збій Redis подій не губить і відповідь не міняє
    if r.unauthorized and not r.accepted:
        return JSONResponse({"detail": "відсутній або хибний ключ датчика (заголовок X-API-Key)"}, status_code=401,
                            headers={"WWW-Authenticate": "ApiKey"})
    return {"accepted": r.accepted, "rejected": r.rejected, "unauthorized": r.unauthorized}
