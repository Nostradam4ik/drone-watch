import logging
import math
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from dronewatch.service.ai import agent
from dronewatch.service.ai.errors import AiUnavailable
from dronewatch.service.app_runtime import OperatorDep, RuntimeDep
from dronewatch.service.dashboard_web import json_post_guard

log = logging.getLogger("dronewatch")

router = APIRouter()


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    lang: agent.Lang = "uk"   # мова відповіді (мова дашборда); лише з переліку, тож у системний запит нічого стороннього не потрапляє


class AskResponse(BaseModel):
    answer: str
    tool_calls: list[dict[str, Any]]


@router.post("/api/ai/ask", response_model=None, dependencies=[Depends(json_post_guard)])
def ask_ai(ident: OperatorDep, body: AskRequest, rt: RuntimeDep) -> AskResponse | JSONResponse:
    """Чат-агент оператора: читає живий стан і минулі інциденти через тули, нічого не пише в систему (і в журнал дій теж:
    лише читання, і запитів багато). 503, якщо AI вимкнено чи недоступний — трекінг дронів від цього не залежить.

    Ключ ліміту запитів — ім'я з require_role (уже перевірена сесія), а не сире значення cookie: інакше клієнт
    обходив би ліміт, просто надсилаючи щоразу нове значення dw_session."""
    if rt.ai is None:
        return JSONResponse({"detail": "AI-асистент вимкнено або недоступний"}, status_code=503)
    if wait := rt.ai.limiter.attempt(ident.user):
        raise HTTPException(429, "Забагато запитів до AI-асистента, спробуйте пізніше",
                            headers={"Retry-After": str(math.ceil(wait))})
    try:
        result = agent.ask(body.question, llm=rt.ai.llm, rt=rt, index=rt.ai.index, max_iterations=rt.ai.max_iterations,
                           lang=body.lang)
    except AiUnavailable as e:   # лог без ключа/секретів — текст помилки формує сам AI-шар (llm.py/rag.py)
        log.warning("AI: /api/ai/ask не вдався: %s", e)
        return JSONResponse({"detail": "AI-асистент вимкнено або недоступний"}, status_code=503)
    return AskResponse(answer=result.answer, tool_calls=result.tool_calls)
