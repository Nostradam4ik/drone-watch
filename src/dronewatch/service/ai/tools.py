"""Read-only інструменти агента над Engine/Runtime. Жоден з них нічого не пише в систему — агент лише читає.
Mistral/OpenAI-формат схем (tool-calling), один словник на функцію нижче."""
from typing import TYPE_CHECKING, Any

from dronewatch.service.ai.errors import AiUnavailable
from dronewatch.service.ai.localize import localize, localize_hits
from dronewatch.service.engine import SensorStatus

if TYPE_CHECKING:
    from dronewatch.service.ai.rag import IncidentIndex
    from dronewatch.service.app_runtime import Runtime

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {"type": "function", "function": {"name": "get_state", "description": "Обстановка зараз: готові підрахунки в summary і перелік треків.",
                                      "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_sensors", "description": "Здоров'я кожного датчика: OK/WAITING/LOST.",
                                      "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_incidents", "description": "Останні записані тривоги з журналу.",
                                      "parameters": {"type": "object", "properties": {
                                          "limit": {"type": "integer", "description": "Скільки останніх записів (типово 10)"}}}}},
    {"type": "function", "function": {"name": "get_incident_stats",
                                      "description": "Скільки тривог за зонами й рішеннями оператора (new/confirmed/dismissed) за період; "
                                                     "dismissed це хибні тривоги.",
                                      "parameters": {"type": "object", "properties": {
                                          "days": {"type": "integer", "description": "За скільки останніх днів (типово 7, макс. 365)"}}}}},
    {"type": "function", "function": {"name": "search_similar_incidents",
                                      "description": "Семантичний пошук схожих минулих інцидентів.",
                                      "parameters": {"type": "object", "properties": {
                                          "query": {"type": "string", "description": "Опис ситуації, що шукаємо"}},
                                          "required": ["query"]}}},
]


LEVEL_ORDER = {"CRITICAL": 0, "WARNING": 1, "NONE": 2}


def get_state(rt: "Runtime") -> dict[str, Any]:
    """Обстановка для моделі: підрахунки вже зроблені тут (мовні моделі помиляються, рахуючи довгі списки), а з треку
    лишено тільки те, що правда: невиміряну висоту не віддаємо, прогнози й службові поля не потрібні. Рахуємо як екран:
    треки, яких зараз не чують датчики (coasting), у кількості не входять."""
    state = rt.engine.state()
    seen = sorted((t for t in state["tracks"] if not t["coasting"]), key=lambda t: (LEVEL_ORDER[t["level"]], t["id"]))
    ids = {level: [t["id"] for t in seen if t["level"] == level] for level in LEVEL_ORDER}
    tracks = []
    for t in seen:
        zone = rt.engine.zone_name_at(t["x"], t["y"]) if t["level"] != "NONE" else None
        tracks.append({"id": t["id"], "level": t["level"], "zone": zone, "model": t["model_name"], "side": t["side"],
                       "country": t["country"], "drone_kind": t["drone_kind"], "speed_ms": t["speed"],
                       "altitude_m": t["z"] if t["alt_known"] else None, "diving": t["diving"], "seconds_to_ground": t["ttg"],
                       "confirmed_by": t["kinds"]})
    return {
        "summary": {"tracks": len(seen), "in_critical_zone": len(ids["CRITICAL"]), "in_buffer_zone_only": len(ids["WARNING"]),
                    "outside_zones": len(ids["NONE"]), "hostile": sum(t["side"] == "enemy" for t in seen),
                    "critical_zone_track_ids": ids["CRITICAL"], "buffer_zone_only_track_ids": ids["WARNING"]},
        "tracks": tracks,
        "not_currently_detected_track_ids": [t["id"] for t in state["tracks"] if t["coasting"]],
        "lost": [{"id": r["id"], "reason": r["reason"], "seconds_ago": r["age"], "model": r["model_name"], "side": r["side"]}
                 for r in state.get("lost", [])],
        "sensors": state["sensors"],
        "terrain_error": state.get("terrain_error"),
    }


def get_sensors(rt: "Runtime") -> list[SensorStatus]:
    return list(rt.engine.sensor_status().values())


def get_incidents(rt: "Runtime", limit: int = 10) -> list[dict[str, Any]]:
    from dronewatch.service.incident_routes import read_incidents
    return read_incidents(rt.get_store(), limit)


def get_incident_stats(rt: "Runtime", days: Any = 7) -> list[dict[str, Any]]:
    """Аргумент іде від LLM (недовірений вхід): нечислове значення замінюється на 7, решта стискається до 1..365."""
    n = days if isinstance(days, int) and not isinstance(days, bool) else 7
    return rt.engine.incident_stats(rt.engine.clock() - max(1, min(n, 365)) * 86400)


def search_similar_incidents(index: "IncidentIndex", query: str, k: int = 3) -> list[str] | str:
    try:
        return index.search(query, k)
    except AiUnavailable:
        return "пошук схожих інцидентів тимчасово недоступний"


def call_tool(name: str, args: dict[str, Any], *, rt: "Runtime", index: "IncidentIndex",
              lang: str = "uk") -> dict[str, Any] | list[Any] | str:
    """Дані інструмента з назвами мовою відповіді (інакше модель переписує в неї українські назви як є)."""
    if name == "search_similar_incidents":
        hits = search_similar_incidents(index, args["query"], **({"k": args["k"]} if "k" in args else {}))
        return hits if isinstance(hits, str) else localize_hits(hits, lang)
    result: dict[str, Any] | list[Any] = localize(_raw_tool(name, args, rt=rt), lang)
    return result


def _raw_tool(name: str, args: dict[str, Any], *, rt: "Runtime") -> Any:
    if name == "get_state":
        return get_state(rt)
    if name == "get_sensors":
        return get_sensors(rt)
    if name == "get_incidents":
        return get_incidents(rt, **({"limit": args["limit"]} if "limit" in args else {}))
    if name == "get_incident_stats":
        return get_incident_stats(rt, **({"days": args["days"]} if "days" in args else {}))
    raise KeyError(name)
