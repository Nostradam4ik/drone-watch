"""Бібліотеки дашборда (MapLibre, Three.js) віддаються з сервісу, а не з CDN: лише відомі файли, жодних шляхів із клієнта."""
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dronewatch.service.app import APP_FILES, VENDOR_FILES, app

STATIC = Path(__file__).resolve().parent.parent / "src" / "dronewatch" / "service" / "static"


def dashboard_source() -> str:
    """Уся сторінка дашборда: index.html і його власні css/js (static/app/)."""
    return "\n".join((STATIC / p).read_text(encoding="utf-8") for p in ["index.html", *(f"app/{n}" for n in APP_FILES)])


@pytest.fixture
def client():
    return TestClient(app)


@pytest.mark.parametrize("name", sorted(VENDOR_FILES))
def test_known_vendor_files_are_served_with_the_right_type(client, name):
    r = client.get(f"/static/vendor/{name}")
    assert r.status_code == 200 and len(r.content) > 10_000
    assert r.headers["content-type"].split(";")[0] == VENDOR_FILES[name]


@pytest.mark.parametrize("name", ["app.py", "../app.py", "..%2Fapp.py", "%2e%2e/app.py", "config.yaml", "nope.js", "vendor", ""])
def test_anything_else_is_not_found(client, name):
    assert client.get(f"/static/vendor/{name}").status_code in (404, 405)


def test_every_whitelisted_file_exists_on_disk():
    for name in VENDOR_FILES:
        assert (STATIC / "vendor" / name).is_file(), name
    for name in APP_FILES:
        assert (STATIC / "app" / name).is_file(), name


# ---------- власний код дашборда (static/app/) ----------
@pytest.mark.parametrize("name", sorted(APP_FILES))
def test_app_files_are_served_with_the_right_type(client, name):
    r = client.get(f"/static/app/{name}")
    assert r.status_code == 200 and len(r.content) > 500
    assert r.headers["content-type"].split(";")[0] == APP_FILES[name]


@pytest.mark.parametrize("name", ["../app.py", "..%2Fapp.py", "%2e%2e/index.html", "index.html", "nope.js", "app.js", ""])
def test_unknown_app_paths_are_not_found(client, name):
    assert client.get(f"/static/app/{name}").status_code in (404, 405)


def test_app_dir_has_no_unlisted_files():
    """Файл, доданий у static/app/, але не в APP_FILES, сервер не віддасть: сторінка тихо лишиться без нього."""
    assert {p.name for p in (STATIC / "app").iterdir()} == set(APP_FILES)


def test_each_page_loads_one_module_and_every_import_resolves():
    """Одна точка входу на сторінку: main.js для дашборда, login.js для входу. Решта файлів потрапляє через import, і кожен
    import має вказувати на файл зі списку APP_FILES та на ім'я, яке той файл справді експортує (інакше сторінка мовчки не стартує)."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert re.findall(r'<script src="/static/app/', html) == []   # жодних звичайних скриптів нашого коду
    assert re.findall(r'<script type="module" src="/static/app/([^"]+)"></script>', html) == ["main.js"]
    login = (STATIC / "login.html").read_text(encoding="utf-8")
    assert re.findall(r'<script type="module" src="/static/app/([^"]+)"></script>', login) == ["login.js"]
    js = {n for n in APP_FILES if n.endswith(".js")}
    exported = {n: set(re.findall(r"^export (?:async function|function|const|class)\s+(\w+)", (STATIC / "app" / n).read_text(encoding="utf-8"), re.M))
                for n in js}
    reached, todo = set(), ["main.js", "login.js"]
    while todo:
        n = todo.pop()
        if n in reached:
            continue
        reached.add(n)
        for names, mod in re.findall(r'^import \{([^}]*)\} from "\./([\w.]+)";', (STATIC / "app" / n).read_text(encoding="utf-8"), re.M):
            assert mod in js, f"{n} імпортує {mod}, якого немає в APP_FILES"
            missing = {x.strip() for x in names.split(",")} - exported[mod]
            assert not missing, f"{n} імпортує з {mod} неекспортоване: {missing}"
            todo.append(mod)
    assert reached == js, f"модулі, до яких не веде жоден import: {js - reached}"
    assert '<link rel="stylesheet" href="/static/app/dashboard.css">' in html


def test_dashboard_page_has_no_third_party_scripts():
    """Код сторінки — лише з нашого сервера. Шрифти (CSS) і дані тайлів карти йдуть ззовні, але це не виконуваний код."""
    html = dashboard_source()
    assert "cdn.jsdelivr.net" not in html and "unpkg.com" not in html
    assert '<script src="/static/vendor/maplibre-gl-csp.js">' in html


@pytest.mark.parametrize("name", ["maplibre-gl-csp.js", "maplibre-gl-csp-worker.js"])
def test_vendored_maplibre_has_the_attribution_xss_fix(name):
    """GHSA-jrc7-96c5-q579 (XSS через підпис карти з чужих тайлів) виправлено в 5.24.1: стара копія в vendor/ повернула б ваду."""
    head = (STATIC / "vendor" / name).read_text(encoding="utf-8")[:600]
    found = re.search(r"maplibre-gl-js/blob/v(\d+)\.(\d+)\.(\d+)/LICENSE", head)
    assert found, "у файлі нема позначки версії"
    assert tuple(int(x) for x in found.groups()) >= (5, 24, 1), found.group(0)


def test_vendor_files_are_packaged_into_the_wheel(tmp_path):
    """Регресія: package-data `static/*` не захоплює підтеку vendor/, і образ Docker (pip install .) лишався без карти."""
    import subprocess
    import sys
    root = Path(__file__).resolve().parent.parent
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", str(tmp_path), str(root)], check=True,
                   capture_output=True)
    names = zipfile.ZipFile(next(tmp_path.glob("dronewatch*.whl"))).namelist()
    for name in VENDOR_FILES:
        assert f"dronewatch/service/static/vendor/{name}" in names, name
    for name in APP_FILES:   # та сама пастка для static/app/: без нього в образі сторінка без коду
        assert f"dronewatch/service/static/app/{name}" in names, name


# ---------- CSP: нічого вбудованого ----------
@pytest.mark.parametrize("name", ["index.html", "login.html"])
def test_pages_have_nothing_inline_for_the_policy_to_block(name):
    html = (STATIC / name).read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "вбудований <script>"
    assert "<style" not in html and not re.search(r"\sstyle=", html), "вбудовані стилі"
    assert not re.search(r"\son[a-z]+=", html), "обробник в атрибуті"


def test_js_templates_set_no_style_attributes():
    """style="..." у розмітці, зібраній у JS, CSP теж блокує: колір чи прозорість задають класом або paint() (core.js)."""
    for name in APP_FILES:
        if name.endswith(".js"):
            code = (STATIC / "app" / name).read_text(encoding="utf-8")
            assert not re.search(r"""\sstyle=["'$]|setAttribute\(["']style["']""", code), name


def test_the_policy_names_the_tile_host_the_map_really_uses():
    from dronewatch.service.dashboard_web import TILES_ORIGIN
    code = (STATIC / "app" / "map.js").read_text(encoding="utf-8")
    assert re.search(r'STYLE_URL = "(https://[^/"]+)/', code).group(1) == TILES_ORIGIN


# ---------- шрифти й карта: нічого зовнішнього ----------
def test_pages_make_no_requests_to_google_fonts():
    for name in ("index.html", "login.html"):
        html = (STATIC / name).read_text(encoding="utf-8")
        assert "googleapis" not in html and "gstatic" not in html, name
        assert "/static/webfonts/fonts.css" in html, name


def test_webfonts_are_served_and_only_by_plain_name(client):
    css = client.get("/static/webfonts/fonts.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    assert "googleapis" not in css.text and "gstatic" not in css.text
    names = [line.split("url(")[1].split(")")[0] for line in css.text.splitlines() if "src: url(" in line]
    assert names, "у fonts.css немає жодного @font-face"
    for n in names:
        r = client.get(f"/static/webfonts/{n}")
        assert r.status_code == 200 and r.headers["content-type"] == "font/woff2" and len(r.content) > 1000, n
    for bad in ("../app.py", "..%2Fapp.py", "x.txt", "nope.woff2", "google.css"):
        assert client.get(f"/static/webfonts/{bad}").status_code == 404, bad


def test_map_glyphs_only_for_the_bundled_font_and_numeric_ranges(client):
    ok = client.get("/static/fonts/Noto Sans Regular/0-255.pbf")
    assert ok.status_code == 200 and ok.headers["content-type"] == "application/x-protobuf" and len(ok.content) > 1000
    assert client.get("/static/fonts/Other Font/0-255.pbf").status_code == 404
    # діапазон, якого нема серед збережених: порожній валідний файл, а не 404 (404 ламає шар підписів на карті)
    missing = client.get("/static/fonts/Noto Sans Regular/11008-11263.pbf")
    assert missing.status_code == 200 and missing.content == b"" and missing.headers["content-type"] == "application/x-protobuf"
    for bad in ("abc-def", "..%2F0-255", "0-255x", "999999-1"):
        assert client.get(f"/static/fonts/Noto Sans Regular/{bad}.pbf").status_code == 404, bad


def make_runtime(tmp_path, monkeypatch, **map_cfg):
    from dronewatch.service import config
    from dronewatch.service.app import build_runtime
    from dronewatch.service.dashboard_web import DashboardAccess
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    app.state.runtime = build_runtime(config.Config(mode="demo", map=config.MapCfg(**map_cfg)))
    app.state.access = DashboardAccess()
    return app.state.runtime


def test_map_mode_is_offline_only_when_the_file_exists_and_online_only_by_consent(client, tmp_path, monkeypatch):
    tiles = tmp_path / "paris.pmtiles"
    make_runtime(tmp_path, monkeypatch, pmtiles=str(tiles))
    assert client.get("/api/config").json()["map"]["mode"] == "none"            # файлу немає, онлайн не дозволено: нічого зовнішнього
    assert client.get("/map/paris.pmtiles").status_code == 404
    make_runtime(tmp_path, monkeypatch, pmtiles=str(tiles), online_tiles=True)
    assert client.get("/api/config").json()["map"]["mode"] == "online"          # лише з явного дозволу
    tiles.write_bytes(bytes(range(256)) * 8)
    make_runtime(tmp_path, monkeypatch, pmtiles=str(tiles), online_tiles=True)
    assert client.get("/api/config").json()["map"]["mode"] == "offline"         # власний файл переважає онлайн


def test_pmtiles_file_supports_range_requests(client, tmp_path, monkeypatch):
    tiles = tmp_path / "paris.pmtiles"
    data = bytes(range(256)) * 8
    tiles.write_bytes(data)
    make_runtime(tmp_path, monkeypatch, pmtiles=str(tiles))
    r = client.get("/map/paris.pmtiles", headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and r.content == data[10:20]
    assert client.get("/map/paris.pmtiles").content == data


def test_dashboard_has_operator_review_ui():
    html = dashboard_source()
    assert "/api/incidents/${id}/review" in html and "data-review" in html
    assert ".alert.reviewed" in html and 'id="alerts-new"' in html
    assert "esc(a.review_note)" in html and "esc(a.reviewed_by" in html   # недовірений текст екранується


def test_alert_list_is_not_frozen_while_typing_a_comment():
    """Рев'ю: заморожування списку під час набору ховало нові тривоги, а чернетка в порівнюваному HTML
    перебудовувала картку між mousedown і mouseup кнопки. Чернетка не входить у HTML, фокус відновлюється після перебудови."""
    html = dashboard_source()
    assert 'closest("input[data-note]"))) { lastAlerts' not in html
    assert 'value="${esc(noteDraft' not in html
    assert "setSelectionRange" in html
