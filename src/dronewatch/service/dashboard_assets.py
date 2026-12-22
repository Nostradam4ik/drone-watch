"""Сторінки дашборда і локальні статичні файли."""
import re
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, RedirectResponse, Response

from dronewatch.service.dashboard_auth import has_role
from dronewatch.service.dashboard_web import Identity, page_identity

BASE = Path(__file__).resolve().parent
router = APIRouter()


@router.get("/")
def index(ident: Annotated[Identity | None, Depends(page_identity)]) -> Response:
    if ident is None or not has_role(ident.role, "viewer"):   # без входу (чи з невідомою роллю) сторінку не віддаємо: на форму входу
        return RedirectResponse("/login", status_code=303)
    return FileResponse(BASE / "static" / "index.html")


PANELS = ("alerts", "tracks")   # панелі, які можна відкріпити в окреме вікно (на інший монітор)


@router.get("/panel/{name}", include_in_schema=False)
def panel(name: str, ident: Annotated[Identity | None, Depends(page_identity)]) -> Response:
    """Та сама сторінка, але JS показує лише одну панель (тривоги чи треки). Вхід і роль ті самі, що для `/`: окреме вікно
    не дає нічого, чого немає в основному. Невідому панель віддаємо як 404 (жодних шляхів із клієнта)."""
    if ident is None or not has_role(ident.role, "viewer"):
        return RedirectResponse("/login", status_code=303)
    if name not in PANELS:
        return Response(status_code=404)
    return FileResponse(BASE / "static" / "index.html")


VENDOR_FILES = {"maplibre-gl-csp.js": "text/javascript", "maplibre-gl-csp-worker.js": "text/javascript", "maplibre-gl.css": "text/css",
                "three.module.min.js": "text/javascript", "pmtiles.js": "text/javascript"}


@router.get("/static/vendor/{name}", include_in_schema=False)
def vendor(name: str) -> Response:   # бібліотеки віддаємо самі, а не з CDN: без стороннього коду на сторінці
    if name not in VENDOR_FILES:   # лише відомі файли: жодних шляхів із клієнта
        return Response(status_code=404)
    return FileResponse(BASE / "static" / "vendor" / name, media_type=VENDOR_FILES[name])


# Код і стилі самого дашборда. JS це ES-модулі: index.html підключає лише main.js, решту він тягне через import (сервер віддає
# тільки файли з цього списку, тож новий модуль треба додати сюди).
APP_FILES = {"dashboard.css": "text/css", "login.css": "text/css", **{f"{n}.js": "text/javascript" for n in
             ("core", "geo", "map", "viewer3d", "dossier", "panels", "sound", "editor", "audit", "replay", "layout", "main",
              "i18n", "lang_en", "lang_fr", "lang_uk", "login")}}


@router.get("/static/app/{name}", include_in_schema=False)
def app_file(name: str) -> Response:   # як і vendor: лише відомі імена, жодних шляхів із клієнта
    if name not in APP_FILES:
        return Response(status_code=404)
    return FileResponse(BASE / "static" / "app" / name, media_type=APP_FILES[name])


FONT_STACK = "Noto Sans Regular"   # єдиний шрифт, що лежить у static/vendor/fonts
GLYPH_RANGE = re.compile(r"^\d{1,5}-\d{1,5}$")


@router.get("/static/fonts/{stack}/{glyph_range}.pbf", include_in_schema=False)
def font_glyphs(stack: str, glyph_range: str) -> Response:   # підписи на карті без жодного зовнішнього запиту
    path = BASE / "static" / "vendor" / "fonts" / FONT_STACK / f"{glyph_range}.pbf"
    if stack != FONT_STACK or not GLYPH_RANGE.match(glyph_range):
        return Response(status_code=404)
    headers = {"Cache-Control": "public, max-age=86400"}
    if not path.is_file():
        # Діапазону немає в збережених: віддаємо порожній, але ВАЛІДНИЙ файл (символів просто не буде). 404 тут ламає
        # весь шар підписів: MapLibre не добудовує тайл, доки не отримає відповідь на кожен гліф.
        return Response(b"", media_type="application/x-protobuf", headers=headers)
    return FileResponse(path, media_type="application/x-protobuf", headers=headers)


WEBFONT_NAME = re.compile(r"^[A-Za-z0-9_-]+\.(css|woff2)$")


@router.get("/static/webfonts/{name}", include_in_schema=False)
def webfont(name: str) -> Response:   # шрифти інтерфейсу теж свої: жодних запитів до Google
    path = BASE / "static" / "vendor" / "webfonts" / name
    if not WEBFONT_NAME.match(name) or not path.is_file():
        return Response(status_code=404)
    kind = "text/css" if name.endswith(".css") else "font/woff2"
    return FileResponse(path, media_type=kind, headers={"Cache-Control": "public, max-age=86400"})
