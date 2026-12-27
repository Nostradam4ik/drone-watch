"""Назви в даних для AI мовою відповіді: моделі дронів, країни, класи, зони. Словники ті самі, що в дашборда
(static/app/lang_*.js, чистий JSON після `=`), тож перекладів не два набори. Перекладаються лише відомі тексти самої системи;
те, що написала людина (коментар оператора, власна назва зони з конфігу), лишається як є."""
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from dronewatch.service.catalog import DRONES

APP = Path(__file__).resolve().parent.parent / "static" / "app"
HUMAN_FIELDS = ("review_note", "reviewed_by")   # вільний текст людини
ZONE_PREFIXES = {"Буферна зона": "zone.buffer", "Критична зона": "zone.critical"}   # так їх називає layout.derive_zones


@lru_cache(maxsize=4)
def _dictionary(lang: str) -> dict[str, dict[str, str]]:
    text = (APP / f"lang_{lang}.js").read_text(encoding="utf-8")
    found = re.search(r"^export const \w+ = (\{.*\});\s*$", text, re.S | re.M)
    if not found:
        raise ValueError(f"lang_{lang}.js: не знайдено словник")
    data: dict[str, dict[str, str]] = json.loads(found.group(1))
    return data


def ui_text(lang: str, key: str) -> str:
    return _dictionary(lang)["ui"][key]


def _zones(text: str, ui: dict[str, str]) -> str:
    for prefix, key in ZONE_PREFIXES.items():
        text = text.replace(prefix, ui[key].replace("{rest}", ""))
    return text


def _name(text: str, lang: str) -> str:
    """Значення поля: точний текст каталогу або назва зони. Інше лишається."""
    words = _dictionary(lang)
    if text in words["server"]:
        return words["server"][text]
    if re.fullmatch(r"(?:Буферна|Критична) зона(?: .*)?", text):
        return _zones(text, words["ui"])
    return text


def _free_text(text: str, lang: str) -> str:
    """Рядок, у якому назви стоять усередині речення (знайдені схожі інциденти)."""
    words = _dictionary(lang)
    for info in DRONES.values():
        if info["name"] in words["server"]:
            text = text.replace(info["name"], words["server"][info["name"]])
    return _zones(text, words["ui"])


def localize(value: Any, lang: str) -> Any:
    if lang == "uk":
        return value
    if isinstance(value, str):
        return _name(value, lang)
    if isinstance(value, dict):
        return {k: v if k in HUMAN_FIELDS else localize(v, lang) for k, v in value.items()}
    if isinstance(value, list):
        return [localize(v, lang) for v in value]
    return value


def localize_hits(hits: list[str], lang: str) -> list[str]:
    return hits if lang == "uk" else [_free_text(h, lang) for h in hits]
