"""Дашборд у справжньому браузері (Playwright, Chromium). Запуск: pytest -m browser

Сервіс піднімається окремим процесом у demo-режимі з трьома користувачами (viewer, operator, admin): вхід обовʼязковий,
відкритий HTTP лише на 127.0.0.1. Сторінку, статику
й HTTP API віддає він сам. WebSocket у більшості тестів підмінено: тест сам шле знімок стану, тож тривоги й треки
видно одразу і щоразу ті самі (симуляція демо йде в реальному часі, перші тривоги лише за ~40-60 с). Один тест іде
на живому WebSocket, щоб підміна не приховала розбіжність із сервером.

Кожен тест падає на будь-якій JS-помилці сторінки (pageerror, console.error): так розбиття index.html на файли
не зможе непомітно зламати, скажімо, функцію, яка опинилася не в тому файлі.

Без Playwright тести пропускаються. DW_REQUIRE_BROWSER=1 (CI) перетворює пропуск на збій."""
import itertools
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "browser-test-password-1"
UK = "uk-UA"   # більшість тестів перевіряють українські підписи; EN і FR перевіряються окремо в кінці файлу
ROLES = ("viewer", "operator", "admin")
pytestmark = pytest.mark.browser

if os.environ.get("DW_REQUIRE_BROWSER") == "1":
    from playwright.sync_api import Page, WebSocketRoute, expect, sync_playwright
else:
    sync_api = pytest.importorskip("playwright.sync_api", reason="pip install -e '.[browser]' && playwright install chromium")
    Page, WebSocketRoute, expect, sync_playwright = sync_api.Page, sync_api.WebSocketRoute, sync_api.expect, sync_api.sync_playwright


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=2) as r:
        return json.load(r)


def login_json(base: str, role: str, path: str) -> Any:
    """Входить через /api/login і віддає JSON за `path` (конфіг потрібен тестам до відкриття сторінки)."""
    req = urllib.request.Request(base + "/api/login", data=json.dumps({"username": role, "password": PASSWORD}).encode(),
                                 headers={"Content-Type": "application/json", "Origin": base})
    with urllib.request.urlopen(req, timeout=30) as r:   # вхід хешує пароль: на завантаженій машині довше за 5 с (було нестійке)
        cookie = r.headers["Set-Cookie"].split(";")[0]
    with urllib.request.urlopen(urllib.request.Request(base + path, headers={"Cookie": cookie}), timeout=30) as r:
        return json.load(r)


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    """Сервіс у demo-режимі. Робоча тека тимчасова: власної карти там немає (map: none), журнал інцидентів свій."""
    work = tmp_path_factory.mktemp("browser")
    port = free_port()
    from dronewatch.service.dashboard_auth import hash_password
    h = hash_password(PASSWORD)
    conf = work / "config.yaml"
    conf.write_text((ROOT / "deploy" / "config.demo.yaml").read_text(encoding="utf-8") + "dashboard:\n  users:\n" +
                    "".join(f'    - {{name: {r}, password_hash: "{h}", role: {r}}}\n' for r in ROLES), encoding="utf-8")
    env = {**os.environ, "CONFIG": str(conf), "DB_PATH": str(work / "incidents.db")}
    env.pop("MISTRAL_API_KEY", None)
    log = (work / "server.log").open("w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "dronewatch.service.app:app", "--host", "127.0.0.1", "--port", str(port),
                             "--log-level", "warning"], cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 30
        while True:
            try:
                get_json(base + "/api/health")   # публічний: без входу віддає лише {"ok": ...}
                break
            except OSError:
                if proc.poll() is not None or time.time() > deadline:
                    log.close()
                    raise RuntimeError("сервіс не стартував:\n" + (work / "server.log").read_text(encoding="utf-8")) from None
                time.sleep(0.2)
        yield {"base": base, "cfg": login_json(base, "admin", "/api/config")}
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with sync_playwright() as pw:
        try:
            b = pw.chromium.launch()
        except Exception as e:   # пакет є, а браузер не скачано: локально пропуск, у CI збій
            if os.environ.get("DW_REQUIRE_BROWSER") == "1":
                raise
            pytest.skip(f"Chromium для Playwright не встановлено (playwright install chromium): {str(e).splitlines()[0]}")
        yield b
        b.close()


# Кадри шле тест, і між ними минає скільки завгодно часу. Сторож свіжості (setInterval раз на 500 мс у main.js) тут вважав би
# це обривом: показав би банер, подав сигнал і змінив зʼєднання. Його перевіряють окремі тести, з watch=True.
NO_STALE_WATCH = """(() => {
    const real = window.setInterval;
    window.setInterval = (fn, ms, ...args) => ms === 500 ? 0 : real(fn, ms, ...args);
})()"""
OPENED = re.compile("на звʼязку|даних немає")   # друге: сторінка відкривалась довше за межу свіжості, а кадрів ще не було


class Dashboard:
    """Відкрита сторінка дашборда з підміненим WebSocket. push() шле кадр стану так, ніби його надіслав сервер."""

    def __init__(self, page: Page, cfg: dict[str, Any]) -> None:
        self.page, self.cfg = page, cfg
        self.ws: WebSocketRoute | None = None
        self.errors: list[str] = []

    def push(self, msg: dict[str, Any]) -> None:
        assert self.ws is not None, "сторінка ще не відкрила WebSocket"
        self.ws.send(json.dumps(msg))

    def state(self, tracks: list[dict[str, Any]] | None = None, alerts: list[dict[str, Any]] | None = None,
              sensors: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
        if sensors is None:
            sensors = [{"id": s["id"], "label": s["kind"], "state": "OK", "age_s": 0.0} for s in self.cfg["sensors"]]
        stats = {"events_in": 1234, "events_rejected": 0, "events_unauthorized": 0, "events_dropped": 0, "heartbeats": 10,
                 "scans": 50, "scan_errors": 0, "tracks_capped": 0, "bearings_truncated": 0}
        return {"type": "state", "t": 12.0, "tracks": tracks or [], "stats": stats,
                "calibration": {"done": True, "note": "тест"}, "sensors": sensors, "layout_rev": self.cfg.get("layout_rev", 0),
                "tentative": 1, "alerts": alerts or [], "mqtt": None, **extra}


def wait_for_socket(d: Dashboard) -> None:
    deadline = time.time() + 15
    while d.ws is None and time.time() < deadline:
        d.page.wait_for_timeout(50)
    assert d.ws is not None, "сторінка не відкрила WebSocket"


def track(tid: int, level: str = "NONE", side: str = "unknown", **kw: Any) -> dict[str, Any]:
    t = {"id": tid, "x": 100.0 + tid, "y": 50.0, "z": 60.0, "vx": -10.0, "vy": 1.0, "vz": 0.0, "speed": 10.1, "err": 8.0,
         "score": 3.0, "kinds": ["radar", "rf"], "coasting": False, "level": level, "diving": False, "ttg": 20.0,
         "model": "dji-mini-4", "model_name": "DJI Mini 4 Pro", "side": side, "country": "КНР", "drone_kind": "квадрокоптер",
         "shape": "quad", "identified_by": "rf", "identity_conflict": False, "alt_known": True}
    t.update(kw)
    return t


def alert(aid: int, track_id: int, level: str = "CRITICAL", status: str = "new", **kw: Any) -> dict[str, Any]:
    a = {"id": aid, "ts": 1795352309.0 + aid, "track_id": track_id, "level": level, "zone": "Критична зона radar1",
         "pos": [100.0, 50.0, 60.0], "speed": 14.9, "sensors": ["radar", "rf"], "model": "dji-mini-4",
         "model_name": "DJI Mini 4 Pro", "side": "unknown", "status": status, "reviewed_by": None, "reviewed_at": None,
         "review_note": None}
    a.update(kw)
    return a


def tab(page: Page, name: str) -> None:
    """Нижня частина бокової панелі має вкладки (треки, датчики, AI, журнал): відкрити потрібну."""
    page.locator(f"#tab-{name}").click()


def watch_errors(page: Page) -> list[str]:
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    # «Failed to load resource» браузер пише сам на кожну HTTP-помилку, зокрема навмисну в тесті. Файли, що не
    # завантажилися, ловить test_static_app_files_load_without_404.
    page.on("console", lambda m: errors.append(f"console.error: {m.text}")
            if m.type == "error" and not m.text.startswith("Failed to load resource") else None)
    return errors


def sign_in(page: Page, base: str, role: str, username: str = "", password: str = PASSWORD) -> int:
    """Вхід у контексті браузера (кука лишається в ньому). Повертає HTTP-статус."""
    page.goto(base + "/login")
    return int(page.evaluate("""async ([u, p]) => (await fetch("/api/login", {method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"}, body: JSON.stringify({username: u, password: p})})).status""",
                             [username or role, password]))


@pytest.fixture
def dash_as(server: dict[str, Any], browser: Any) -> Iterator[Any]:
    """dash_as(role) відкриває дашборд користувачем із цією роллю, WebSocket підмінено (кадри шле тест)."""
    ctxs: list[Any] = []

    def make(role: str, watch: bool = False) -> Dashboard:
        ctx = browser.new_context(reduced_motion="reduce", viewport={"width": 1400, "height": 900}, locale=UK)
        ctxs.append(ctx)
        if not watch:
            ctx.add_init_script(NO_STALE_WATCH)
        page = ctx.new_page()
        errors = watch_errors(page)
        assert sign_in(page, server["base"], role) == 200
        d = Dashboard(page, server["cfg"])
        d.errors = errors

        def on_ws(ws: WebSocketRoute) -> None:   # до сервера не підключаємось: кадри шле тест
            d.ws = ws
        page.route_web_socket("**/ws", on_ws)
        page.goto(server["base"] + "/")
        expect(page.locator("#conn")).to_have_text(OPENED)
        wait_for_socket(d)
        return d
    yield make
    for c in ctxs:
        c.close()


@pytest.fixture
def dash(dash_as: Any) -> Iterator[Dashboard]:
    """Оператор: вирішує тривоги й питає AI (наявні тести працюють саме так)."""
    d = dash_as("operator")
    yield d
    assert not d.errors, "\n".join(d.errors)


# ---------- живий сервер ----------
def test_page_loads_and_shows_live_tracks_from_the_real_websocket(server, browser):
    ctx = browser.new_context(locale=UK)
    page = ctx.new_page()
    errors = watch_errors(page)
    assert sign_in(page, server["base"], "admin") == 200
    page.goto(server["base"] + "/")
    expect(page.locator("#conn")).to_have_text("на звʼязку")
    expect(page.locator("#mode")).to_have_text("ДЕМО (симуляція)")
    expect(page.locator("#tbody tr").first).to_be_visible(timeout=20_000)   # симуляція: перший трек за кілька секунд
    tab(page, "sensors")
    expect(page.locator("#sensors .sensor").first).to_be_visible()
    expect(page.locator("#edit-sensors")).to_be_visible()   # демо: розстановка датчиків доступна
    ctx.close()
    assert not errors, "\n".join(errors)


def test_edit_while_layout_save_is_pending(dash_as):
    d = dash_as("admin")
    page = d.page
    d.push(d.state())
    tab(page, "sensors")
    page.locator("#edit-sensors").click()
    fields = page.locator("#sensors input[data-h]")
    expect(fields.first).to_be_visible()
    ids = [fields.nth(i).get_attribute("data-h") for i in range(2)]
    requests = []
    page.route("**/api/layout", lambda route: requests.append(route))
    for sid, value in zip(ids, ("11", "22"), strict=True):
        field = page.locator(f'#sensors input[data-h="{sid}"]')
        field.fill(value)
        field.press("Enter")
    assert len(requests) == 1
    reloads = []

    def config_reply(route):
        reloads.append(route.request.url)
        route.fulfill(json=d.cfg)

    page.route("**/api/config", config_reply)
    d.push(d.state(layout_rev=101, tracks=[track(7)]))
    expect(page.locator("#s-tracks")).to_have_text("1")
    assert not reloads
    reply = json.loads(json.dumps(d.cfg))
    reply["layout_rev"] = 101
    for sensor in reply["sensors"]:
        if sensor["id"] == ids[0]:
            sensor["height"] = 11
    with page.expect_request("**/api/layout") as second:
        requests[0].fulfill(json=reply)
    heights = {s["id"]: s["height"] for s in second.value.post_data_json["sensors"]}
    assert [heights[sid] for sid in ids] == [11, 22]


def test_sensor_height_is_edited_and_saved_with_the_layout(server, browser):
    ctx = browser.new_context(locale=UK)
    page = ctx.new_page()
    errors = watch_errors(page)
    assert sign_in(page, server["base"], "admin") == 200
    page.goto(server["base"] + "/")
    tab(page, "sensors")
    expect(page.locator("#sensors .sensor").first).to_be_visible(timeout=20_000)
    page.locator("#edit-sensors").click()
    field = page.locator("#sensors input[data-h]").first
    expect(field).to_be_visible()
    sid = field.get_attribute("data-h")
    with page.expect_request(lambda r: r.url.endswith("/api/layout") and r.method == "PUT") as req:
        field.fill("15")
        field.press("Enter")
    body = json.loads(req.value.post_data or "{}")
    assert {s["id"]: s["height"] for s in body["sensors"]}[sid] == 15, "висота йде в тілі PUT"
    assert all("height" in s for s in body["sensors"])
    expect(page.locator(f'#sensors input[data-h="{sid}"]')).to_have_value("15")
    # ще раз збереження іншим способом не скидає висоту (регрес: редактор раніше не надсилав height взагалі)
    page.locator("#edit-sensors").click()
    assert {s["id"]: s["height"] for s in login_json(server["base"], "admin", "/api/config")["sensors"]}[sid] == 15
    page.locator("#edit-sensors").click()
    with page.expect_request(lambda r: r.url.endswith("/api/layout") and r.method == "DELETE"):
        page.locator("#layout-reset").click()   # повертаємо вбудовані датчики: решта тестів модуля чекає демо-розстановку
    ctx.close()
    assert not errors, "\n".join(errors)


def test_static_app_files_load_without_404(server, browser):
    ctx = browser.new_context(locale=UK)
    page = ctx.new_page()
    failed: list[str] = []
    assert sign_in(page, server["base"], "admin") == 200
    page.on("response", lambda r: failed.append(f"{r.status} {r.url}") if r.status >= 400 else None)
    page.goto(server["base"] + "/", wait_until="networkidle")
    ctx.close()
    assert not failed, failed


# ---------- шапка, треки, датчики ----------
def test_header_counters_follow_the_state(dash):
    dash.push(dash.state(tracks=[track(1, side="enemy"), track(2, side="enemy", coasting=True), track(3, side="friend")]))
    p = dash.page
    expect(p.locator("#s-tracks")).to_have_text("2")   # трек, що лише дотягується прогнозом (coasting), не рахуємо
    expect(p.locator("#s-enemy")).to_have_text("1")
    expect(p.locator("#s-tent")).to_have_text("1")
    expect(p.locator("#s-ev")).to_have_text("1234")
    expect(p.locator("#s-t")).to_have_text("12")
    n = len(dash.cfg["sensors"])
    expect(p.locator("#sens")).to_have_text(f"датчики: {n}/{n}")


def test_track_table_is_sorted_by_threat_and_friend_level_is_dimmed(dash):
    dash.push(dash.state(tracks=[track(5), track(7, level="CRITICAL"), track(6, level="WARNING", side="friend")]))
    rows = dash.page.locator("#tbody tr")
    expect(rows).to_have_count(3)
    assert [rows.nth(i).get_attribute("data-id") for i in range(3)] == ["7", "6", "5"]
    friend_level = rows.nth(1).locator("td").nth(2)
    expect(friend_level).to_have_text("увага")
    assert "dim" in friend_level.get_attribute("class")
    for level in ("WARNING", "CRITICAL", "NONE"):
        ratio = friend_level.evaluate("""(el, level) => {
            el.className = level + " dim";
            el.closest("tr").classList.add("sel");
            const rgb = color => color.match(/[0-9]+/g).map(Number);
            const lum = c => c.map(v => v / 255).map(v => v <= .04045 ? v / 12.92 : ((v+.055)/1.055)**2.4)
                .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
            const style = getComputedStyle(el), alpha = Number(style.opacity);
            const bg = rgb(getComputedStyle(el.closest("tr")).backgroundColor);
            const fg = rgb(style.color).map((v, i) => v * alpha + bg[i] * (1 - alpha));
            return (lum(fg) + .05) / (lum(bg) + .05);
        }""", level)
        assert ratio >= 4.5, (level, ratio)


def test_phone_header_keeps_the_map_in_view(dash):
    page = dash.page
    page.set_viewport_size({"width": 390, "height": 844})
    dash.push(dash.state(tracks=[track(1, level="WARNING", side="friend")]))
    expect(page.locator("#s-tracks")).to_have_text("1")
    tab(page, "tracks")
    page.evaluate("document.fonts.ready")
    page.wait_for_timeout(500)
    if path := os.environ.get("DW_PHONE_CAPTURE"):
        page.screenshot(path=path)
    height = page.locator("header").bounding_box()["height"]
    print(f"phone header {height}px")
    assert height <= 125
    for selector in ("#conn", "#sens", "#sound"):   # стан звуку має бути видно завжди
        expect(page.locator(selector)).to_be_visible()
    for selector in ("#s-ev", "#lang", "#logout"):
        expect(page.locator(selector)).to_be_hidden()
    page.locator("#header-details").click()
    for selector in ("#s-ev", "#lang", "#logout"):
        expect(page.locator(selector)).to_be_visible()
    page.locator("#header-details").click()
    expect(page.locator("#s-ev")).to_be_hidden()


def test_phone_shows_two_alerts_under_the_map(dash):
    page = dash.page
    page.set_viewport_size({"width": 390, "height": 844})
    dash.push(dash.state(alerts=[alert(i, i) for i in (1, 2, 3)], tracks=[track(i) for i in range(1, 9)]))
    second = page.locator("#alerts .alert").nth(1)
    expect(second).to_be_visible()
    box, lst = second.bounding_box(), page.locator("#alerts").bounding_box()
    assert box["y"] + box["height"] <= lst["y"] + lst["height"], (box, lst)   # список прокручується: не лише "на екрані", а видно цілком
    assert page.locator("#mapwrap").bounding_box()["height"] <= 844 * 0.36


def test_phone_folded_legend_takes_little_of_the_map(dash):
    dash.page.set_viewport_size({"width": 390, "height": 844})
    dash.push(dash.state())
    box = dash.page.locator("#legend").bounding_box()
    assert box["height"] <= 50, box   # лише рядок кнопок під палець, без порожніх полів навколо


def test_phone_open_legend_can_always_be_closed(dash):
    page = dash.page
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("localStorage.setItem('dw-coverage', 'on')")   # з покриттям легенда найвища
    page.reload()
    dash.push(dash.state())
    button = page.locator("#legend-toggle")
    expect(page.locator("#cov-toggle")).to_have_attribute("aria-pressed", "true")
    button.click()
    for _ in range(2):   # другий прохід: відкрита легенда памʼятається після перезавантаження
        expect(button).to_have_attribute("aria-expanded", "true")
        expect(button).to_be_in_viewport()
        legend, area = page.locator("#legend").bounding_box(), page.locator("#mapwrap").bounding_box()
        assert legend["y"] >= area["y"], (legend, area)
        page.reload()
        dash.push(dash.state())
    expect(button).to_have_attribute("aria-expanded", "true")   # сторінка вже ожила
    expect(page.locator("#cov-stats div").first).to_be_attached()   # цифри покриття довантажились: легенда більше не росте
    button.click()
    expect(button).to_have_attribute("aria-expanded", "false")


def test_phone_first_tap_does_not_move_the_screen(dash):
    page = dash.page
    page.set_viewport_size({"width": 390, "height": 844})
    dash.push(dash.state())
    page.reload()   # свіжа сторінка: звук ще не дозволений, на кнопці довгий напис
    dash.push(dash.state())
    expect(page.locator("#sound")).to_contain_text("клікніть")
    before = page.locator("#mapwrap").bounding_box()["y"]
    page.mouse.click(200, 400)
    expect(page.locator("#sound")).not_to_contain_text("клікніть")
    assert page.locator("#mapwrap").bounding_box()["y"] == before
    assert page.locator("header").bounding_box()["height"] <= 125


@pytest.mark.parametrize("locale", ["uk-UA", "fr-FR", "en-GB"])
def test_phone_header_stays_small_with_a_healthy_mqtt_broker(server, browser, locale):
    ctx, d = open_in(server, browser, locale)
    page = d.page
    page.set_viewport_size({"width": 390, "height": 844})
    d.push(d.state(mqtt={"host": "mosquitto:8883", "tls": True, "connected": True, "idle_s": 0}))
    chip = page.locator("#mqtt")
    expect(chip).to_be_attached()
    expect(chip).to_be_hidden()   # справний брокер не займає рядок; його видно за «Деталями»
    assert page.locator("header").bounding_box()["height"] <= 125
    page.locator("#header-details").click()
    expect(chip).to_be_visible()
    page.locator("#header-details").click()
    d.push(d.state(mqtt={"host": "mosquitto:8883", "tls": True, "connected": False, "idle_s": 0}))
    expect(chip).to_be_visible()   # біда видна завжди
    ctx.close()


def test_phone_controls_are_big_enough_for_a_finger(dash):
    page = dash.page
    page.set_viewport_size({"width": 390, "height": 844})
    dash.push(dash.state(tracks=[track(1)], alerts=[alert(1, 1)]))
    expect(page.locator("#alerts .alert").first).to_be_visible()
    small = """() => [...document.querySelectorAll("button, select, summary")]
        .filter(e => e.offsetParent && !e.classList.contains("maplibregl-ctrl-attrib-button"))
        .filter(e => { const r = e.getBoundingClientRect(); return r.height && r.height < 43.5; })
        .map(e => (e.id || e.className || e.textContent.trim()) + " " + Math.round(e.getBoundingClientRect().height))"""
    assert page.evaluate(small) == []
    page.locator("#header-details").click()
    page.locator("#legend-toggle").click()
    assert page.evaluate(small) == []
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_negative_altitude_is_flagged_on_map_and_table(dash):
    dash.push(dash.state(tracks=[track(1, z=-52.0)]))
    label = """async () => {
        const {S} = await import("/static/app/core.js");
        return S.map?.getLayer("tracks-hit")
          ? S.map.queryRenderedFeatures({layers: ["tracks-hit"]})[0]?.properties.label : null;
    }"""
    deadline = time.time() + 20
    while not (text := dash.page.evaluate(label)):
        assert time.time() < deadline
        dash.page.wait_for_timeout(100)
    assert "?" in text and "-52" not in text
    dash.page.locator("#tbody tr").first.click()
    expect(dash.page.locator(".dossier .maplibregl-popup-content")).to_contain_text("52 м нижче рівня землі")
    expect(dash.page.locator('#tbody tr[data-id="1"] td').nth(4)).to_have_text("?")


def test_altitude_display_tolerance(dash):
    dash.push(dash.state(tracks=[track(1, z=-0.1), track(2, z=-0.5), track(3, z=-0.6)]))
    for i, value in enumerate(["0", "0", "?"], 1):
        cell = dash.page.locator(f'#tbody tr[data-id="{i}"] td').nth(4)
        expect(cell).to_have_text(value, timeout=1500)
    assert "0.6 м нижче" in (cell.get_attribute("title") or "")


def test_unmeasured_altitude_is_shown_as_a_dash_not_as_assumed_metres(dash):
    dash.push(dash.state(tracks=[track(1, z=60.0, alt_known=False), track(2, z=83.4)]))
    unknown = dash.page.locator('#tbody tr[data-id="1"] td').nth(4)
    expect(unknown).to_have_text("—")
    assert "висоту не виміряно" in (unknown.get_attribute("title") or "")
    expect(dash.page.locator('#tbody tr[data-id="2"] td').nth(4)).to_have_text("83")


def test_overload_counts_recent_cuts_and_clears(dash):
    chip = dash.page.locator("#overload")
    frame = dash.state()
    dash.push(frame)
    frame["stats"]["bearings_truncated"] = 7
    dash.push(frame)
    expect(chip).to_have_text("Перевантаження: пеленгів 7", timeout=2500)
    frame["stats"].update(events_dropped=2, tracks_capped=1, bearings_truncated=10)
    dash.push(frame)
    expect(chip).to_have_text("Перевантаження: подій 2, треків 1, пеленгів 10")
    dash.push(frame)
    dash.page.wait_for_timeout(600)
    expect(chip).to_be_visible()
    expect(chip).to_be_hidden(timeout=12000)
    dash.push(dash.state())
    expect(chip).to_be_hidden()


def test_the_map_draws_a_track(dash):
    """Цілі на карті малює воркер MapLibre. Без нього (не той шлях воркера чи його заборонила CSP) таблиця заповнена, а карта
    порожня: інші тести цього не помітять."""
    dash.push(dash.state(tracks=[track(1)]))
    drawn = """async () => { const {S} = await import("/static/app/core.js");
        return S.map && S.map.getLayer("tracks-hit") ? S.map.queryRenderedFeatures({layers: ["tracks-hit"]}).length : 0; }"""
    deadline = time.time() + 20
    while not dash.page.evaluate(drawn):
        assert time.time() < deadline, "карта не намалювала ціль"
        dash.page.wait_for_timeout(200)


# ---------- спокійна карта: короткі підписи, покриття за кнопкою ----------
def map_labels(page: Page, layer: str, prop: str) -> list[str]:
    """Тексти, які шар карти справді намалював (сховані через накладання сюди не входять)."""
    return page.evaluate("""async ([layer, prop]) => { const {S} = await import("/static/app/core.js");
        return S.map && S.map.getLayer(layer) ? [...new Set(S.map.queryRenderedFeatures({layers: [layer]}).map(f => f.properties[prop]))].sort() : []; }""",
                         [layer, prop])


def wait_labels(page: Page, layer: str, prop: str, want: Any) -> list[str]:
    deadline = time.time() + 20
    while not want(got := map_labels(page, layer, prop)):
        assert time.time() < deadline, got
        page.wait_for_timeout(200)
    return got


def test_only_hostile_diving_and_selected_targets_carry_a_name(dash):
    far = {"level": "CRITICAL", "z": 60.0}
    dash.push(dash.state(tracks=[
        track(1, side="enemy", x=-400.0, y=0.0, **far), track(2, side="friend", x=400.0, y=0.0, **far),
        track(3, x=0.0, y=400.0, **far), track(4, x=0.0, y=-400.0, diving=True, **far)]))
    names = lambda got: {x.split(" ")[0]: x for x in got}   # noqa: E731
    got = names(wait_labels(dash.page, "tracks-hit", "label", lambda g: len(g) == 4))
    assert got["#1"] == "#1 · DJI Mini 4 Pro · 60 м"
    assert got["#2"] == "#2" and got["#3"] == "#3"
    assert "DJI" in got["#4"] and got["#4"].endswith("↓")
    dash.page.locator('#tbody tr[data-id="2"]').click()
    got = names(wait_labels(dash.page, "tracks-hit", "label", lambda g: any(x.startswith("#2 ·") for x in g)))
    assert got["#2"] == "#2 · DJI Mini 4 Pro · 60 м"


def test_static_labels_give_way_to_targets_but_a_lost_sensor_never_hides(dash):
    pos = dash.cfg["sensors"][0]["pos"]
    sensor = dash.cfg["sensors"][0]["id"]
    states = [{"id": s["id"], "label": s["kind"], "state": "OK", "age_s": 0.0} for s in dash.cfg["sensors"]]
    dash.push(dash.state(sensors=states))
    wait_labels(dash.page, "sensors-label", "sid", lambda g: sensor in g)
    crowd = [track(i, "CRITICAL", "enemy", x=pos[0] + dx, y=pos[1] + dy) for i, (dx, dy) in enumerate(
        [(0, 0), (0, -40), (0, 40), (40, 0), (-40, 0)], 1)]
    dash.push(dash.state(tracks=crowd, sensors=states))
    wait_labels(dash.page, "sensors-label", "sid", lambda g: sensor not in g)
    states[0]["state"] = "LOST"
    dash.push(dash.state(tracks=crowd, sensors=states))
    wait_labels(dash.page, "sensors-lost-label", "sid", lambda g: g == [sensor])


def test_coverage_is_off_until_asked_for_and_the_choice_is_remembered(dash):
    asked: list[str] = []
    dash.page.on("request", lambda q: asked.append(q.url) if "/api/coverage" in q.url else None)
    button, stats = dash.page.locator("#cov-toggle"), dash.page.locator("#cov-stats i")
    dash.push(dash.state())
    dash.page.wait_for_timeout(800)
    expect(button).to_have_attribute("aria-pressed", "false")
    assert asked == []
    button.click()
    expect(button).to_have_attribute("aria-pressed", "true")
    expect(stats.first).to_be_attached()
    assert dash.page.evaluate("localStorage.getItem('dw-coverage')") == "on"
    button.click()
    expect(stats).to_have_count(0)
    expect(button).to_have_attribute("aria-pressed", "false")
    dash.page.evaluate("() => { const b = document.querySelector('#cov-toggle'); b.click(); b.click(); }")   # запит ще в черзі
    dash.page.wait_for_timeout(2000)
    expect(button).to_have_attribute("aria-pressed", "false")
    expect(stats).to_have_count(0)
    dash.page.locator("#legend-toggle").click()
    dash.page.locator("#cov-floor").check()   # ці галочки малюють той самий шар, тож вмикають його
    expect(button).to_have_attribute("aria-pressed", "true")


def test_placing_sensors_shows_coverage_without_changing_the_choice(dash_as):
    d = dash_as("admin")
    d.push(d.state())
    stats = d.page.locator("#cov-stats i")
    tab(d.page, "sensors")
    d.page.locator("#edit-sensors").click()
    expect(stats.first).to_be_attached()   # розставляти датчики наосліп не можна
    d.page.locator("#edit-sensors").click()
    expect(stats).to_have_count(0)
    expect(d.page.locator("#cov-toggle")).to_have_attribute("aria-pressed", "false")
    assert not d.errors, "\n".join(d.errors)


def test_side_and_legend_colours_are_painted(dash):
    """Кольори сторін і легенд задаються без style="..." (CSP): якщо щось не пофарбувалось, тут видно."""
    page = dash.page

    def css(selector, prop):
        return page.locator(selector).first.evaluate("(el, p) => getComputedStyle(el)[p]", prop)

    dash.push(dash.state(tracks=[track(1, level="CRITICAL", side="enemy", diving=True), track(2, side="friend")],
                         alerts=[alert(1, 1, side="enemy")]))
    expect(page.locator("#tbody tr")).to_have_count(2)
    assert css('#tbody tr[data-id="1"] i.sd', "backgroundColor") == "rgb(255, 59, 99)"
    assert css('#tbody tr[data-id="2"] i.sd', "backgroundColor") == "rgb(51, 230, 194)"
    assert css('#tbody tr[data-id="1"] td:nth-child(2) b', "color") == "rgb(255, 59, 99)"   # стрілка піке
    assert css('#tbody tr[data-id="2"] td:nth-child(3)', "color") == "rgb(167, 187, 198)"   # своя ціль приглушена
    assert css("#alerts .tag", "color") == "rgb(255, 59, 99)"
    assert css("#s-enemy", "color") == "rgb(255, 59, 99)"
    page.locator('#tbody tr[data-id="1"]').click()
    expect(page.locator(".dossier .ttl b")).to_be_visible()
    assert css(".dossier .ttl b", "color") == "rgb(255, 59, 99)"
    swatches = page.eval_on_selector_all("#legend-body > div > i", "els => els.map(e => [getComputedStyle(e).backgroundColor, "
                                         "getComputedStyle(e).borderTopColor, getComputedStyle(e).borderTopWidth])")
    assert [s[0] for s in swatches[:3]] == ["rgb(255, 59, 99)", "rgb(51, 230, 194)", "rgb(185, 198, 207)"]
    assert [s[2] for s in swatches[3:5]] == ["2px", "2px"] and swatches[3][1] != swatches[4][1]   # кільця зон
    assert [s[0] for s in swatches[5:]] == ["rgb(79, 195, 255)", "rgb(180, 140, 255)", "rgb(255, 184, 107)"]
    page.locator("#cov-toggle").click()
    expect(page.locator("#cov-stats i").first).to_be_attached()
    fills = page.eval_on_selector_all("#cov-stats i", "els => els.map(e => getComputedStyle(e).backgroundColor)")
    assert fills and "rgba(0, 0, 0, 0)" not in fills, fills


def test_login_and_dashboard_break_no_content_security_policy(server, browser):
    ctx = browser.new_context(locale=UK)
    ctx.add_init_script("""window.__csp = []; addEventListener("securitypolicyviolation",
        e => window.__csp.push(e.violatedDirective + " " + e.blockedURI + " " + e.sourceFile + ":" + e.lineNumber));""")
    page = ctx.new_page()
    errors = watch_errors(page)
    page.goto(server["base"] + "/login")
    expect(page.locator("#submit")).to_have_text("Увійти")   # код сторінки входу виконався
    assert page.evaluate("window.__csp") == []
    page.locator('input[name="username"]').fill("admin")
    page.locator('input[name="password"]').fill(PASSWORD)
    page.locator("#submit").click()
    expect(page.locator("#conn")).to_have_text("на звʼязку", timeout=20_000)
    expect(page.locator("#tbody tr").first).to_be_visible(timeout=20_000)
    # клік у самій сторінці: живі кадри перебудовують таблицю, і «звичайний» клік по рядку іноді не встигає
    page.evaluate("document.querySelector('#tbody tr').click()")
    expect(page.locator(".maplibregl-popup-content")).to_be_visible()
    assert page.evaluate("window.__csp") == []
    ctx.close()
    assert not errors, "\n".join(errors)


def test_clicking_a_track_row_selects_and_second_click_deselects(dash):
    dash.push(dash.state(tracks=[track(1), track(2)]))
    row = dash.page.locator('#tbody tr[data-id="2"]')
    row.click()
    expect(row).to_have_class("sel")
    row.click()
    expect(row).not_to_have_class("sel")


def test_lost_radar_shows_degraded_banner(dash):
    sensors = [{"id": s["id"], "label": s["kind"], "state": "LOST" if s["kind"] == "radar" else "OK", "age_s": 42.0}
               for s in dash.cfg["sensors"]]
    assert any(s["state"] == "LOST" for s in sensors), "у демо-конфігу має бути радар"
    dash.push(dash.state(sensors=sensors))
    banner = dash.page.locator("#degraded")
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("без радара")
    expect(banner).to_contain_text("можливі хибні й пропущені треки")   # точність це не все: за кількох цілей картина ненадійна
    expect(dash.page.locator("#sens")).to_have_class("chip off")
    expect(dash.page.locator("#tab-sensors")).to_have_class("warn")   # placeholder
    tab(dash.page, "sensors")
    expect(dash.page.locator("#sensors .sensor.LOST").first).to_contain_text("42 с")


def test_broken_terrain_shows_a_banner_until_it_is_fixed(dash):
    banner = dash.page.locator("#terrain-warn")
    dash.push(dash.state(terrain_error=None))
    expect(banner).to_be_hidden()
    dash.push(dash.state(terrain_error="датчик <b>rf1</b> поза файлом рельєфу"))
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("Рельєф не враховано")
    expect(banner).to_contain_text("датчик <b>rf1</b>")   # лише текст, не розмітка
    dash.push(dash.state(terrain_error=None))
    expect(banner).to_be_hidden()


def test_visibility_floor_view_replaces_coverage_classes_and_says_what_it_ignores(dash):
    asked: list[str] = []

    def answer(route):
        asked.append(route.request.url)
        body = {"cell": 60.0, "cells": [[0, 0, 2], [1, 0, 0]], "los": True, "buildings": True, "terrain": False, "target_alt_m": 30.0,
                "stats": {"blind": 50.0, "weak": 0.0, "good": 50.0, "strong": 0.0, "total": 2, "ident": 0.0}}
        if "floor=true" in route.request.url:
            body |= {"floor": [8, None], "floor_stats": [50.0, 0.0, 0.0, 0.0, 0.0, 50.0]}
        route.fulfill(json=body)

    dash.page.route("**/api/coverage*", answer)
    dash.page.locator("#legend-toggle").click()
    stats = dash.page.locator("#cov-stats")
    dash.page.locator("#cov-floor").check()
    expect(stats).to_contain_text("до 10 м")
    expect(stats).to_contain_text("не видно")
    expect(stats).to_contain_text("Акустика не врахована")
    expect(stats).to_contain_text("будинків")
    expect(stats).not_to_contain_text("сліпа зона")
    assert "floor=true" in asked[-1]
    dash.page.locator("#cov-floor").uncheck()
    expect(stats).to_contain_text("сліпа зона")
    assert "floor" not in asked[-1]


def test_slow_coverage_answer_is_not_buried_by_newer_identical_requests(dash):
    """Кадри стану приходять кожні 0,5 с. Поки відповідь про покриття ще летить, такий самий запит не повторюється: інакше
    кожна відповідь ставала «застарілою», і на повільному сервері чи мережі підсвітка не зʼявлялась ніколи."""
    held: list[Any] = []
    dash.page.route("**/api/coverage*", lambda route: held.append(route))   # відповідь не віддаємо, доки самі не вирішимо
    dash.page.locator("#legend-toggle").click()
    dash.page.locator("#cov-floor").check()
    for _ in range(8):
        dash.push(dash.state())
        dash.page.wait_for_timeout(250)
    asked = [r for r in held if "floor=true" in r.request.url]   # перед галочкою міг летіти ще запит звичайного покриття
    assert len(asked) == 1, f"однакових запитів, поки перший ще летить: {len(asked)}"
    asked[0].fulfill(json={"cell": 60.0, "cells": [[0, 0, 2]], "los": True, "buildings": True, "terrain": True, "target_alt_m": 30.0,
                          "stats": {"blind": 0.0, "weak": 0.0, "good": 100.0, "strong": 0.0, "total": 1, "ident": 0.0},
                          "floor": [8], "floor_stats": [100.0, 0.0, 0.0, 0.0, 0.0, 0.0]})
    expect(dash.page.locator("#cov-stats")).to_contain_text("до 10 м")


def test_trees_checkbox_asks_for_a_worst_case_and_never_pretends_trees_were_counted(dash):
    asked: list[str] = []
    have_file = {"yes": True}

    def answer(route):
        url = route.request.url
        asked.append(url)
        used = "trees=true" in url and have_file["yes"]
        body = {"cell": 60.0, "cells": [[0, 0, 2]], "los": True, "buildings": True, "terrain": True, "target_alt_m": 30.0,
                "trees": used, "tree_height_m": 12.0 if used else None,
                "stats": {"blind": 0.0, "weak": 0.0, "good": 100.0, "strong": 0.0, "total": 1, "ident": 0.0}}
        if "floor=true" in url:
            body |= {"floor": [8], "floor_stats": [100.0, 0.0, 0.0, 0.0, 0.0, 0.0]}
        if "accuracy=true" in url:
            body["accuracy"] = {"h": [5], "stats": [100, 0, 0, 0, 0, 0], "median_h_m": 5}
        route.fulfill(json=body)

    dash.page.route("**/api/coverage*", answer)
    dash.page.locator("#legend-toggle").click()
    stats, trees = dash.page.locator("#cov-stats"), dash.page.locator("#cov-trees")
    expect(trees).not_to_be_checked()   # за замовчуванням вимкнено: це припущення, а не дані
    trees.check()
    expect(stats).to_contain_text("Гірший випадок")
    expect(stats).to_contain_text("12 м: це припущення")
    assert "trees=true" in asked[-1] and "floor" not in asked[-1]
    dash.page.locator("#cov-floor").check()   # обидві галочки разом
    expect(stats).to_contain_text("до 10 м")
    expect(stats).to_contain_text("12 м: це припущення")
    expect(stats).not_to_contain_text("Дерева, дроти")
    assert "floor=true" in asked[-1] and "trees=true" in asked[-1]
    trees.uncheck()
    expect(stats).to_contain_text("Дерева, дроти й мости не враховані")
    expect(stats).not_to_contain_text("припущення")
    have_file["yes"] = False
    trees.check()
    expect(stats).to_contain_text("Дерева НЕ враховано")
    dash.page.locator("#cov-acc").check()
    expect(stats).to_contain_text("Медіанна похибка")
    expect(stats).to_contain_text("Дерева НЕ враховано", timeout=1500)
    trees.uncheck()
    expect(stats).to_contain_text("Медіанна похибка")
    expect(stats).not_to_contain_text("Дерева НЕ враховано")
    have_file["yes"] = True
    trees.check()
    expect(stats).to_contain_text("12 м: це припущення")
    expect(stats).to_contain_text("Медіанна похибка")


def test_legend_toggles(dash):
    btn = dash.page.locator("#legend-toggle")
    expect(btn).to_have_attribute("aria-expanded", "false")
    btn.click()
    expect(btn).to_have_attribute("aria-expanded", "true")
    expect(dash.page.locator("#legend")).not_to_have_class("collapsed")


# ---------- тривоги ----------
def test_alerts_unreviewed_first_with_counter(dash):
    dash.push(dash.state(tracks=[track(1)], alerts=[
        alert(10, 1, status="confirmed", reviewed_by="oper", reviewed_at=1795352400.0),
        alert(11, 1, level="WARNING"),
        alert(12, 1, status="dismissed", reviewed_by="oper", reviewed_at=1795352400.0),
        alert(13, 1)]))
    cards = dash.page.locator("#alerts .alert")
    expect(cards).to_have_count(4)
    ids = [cards.nth(i).locator(".rv").get_attribute("data-id") for i in range(4)]
    assert ids == ["13", "11", "10", "12"]   # нерозглянута загроза, решта без рішення, далі в порядку сервера
    expect(cards.nth(2)).to_have_class("alert CRITICAL reviewed")
    expect(cards.nth(2).locator(".rv .st")).to_have_text("✓ підтверджено")
    expect(dash.page.locator("#alerts-new")).to_have_text("· без рішення: 2")


def test_no_alerts_shows_placeholder_and_hides_counter(dash):
    dash.push(dash.state(alerts=[alert(1, 1)]))
    expect(dash.page.locator("#alerts .alert")).to_have_count(1)
    dash.push(dash.state(alerts=[]))
    expect(dash.page.locator("#alerts .empty")).to_have_text("Тривог немає")
    expect(dash.page.locator("#alerts-new")).to_be_hidden()


def test_new_alert_raises_a_toast_but_the_first_frame_does_not(dash):
    dash.push(dash.state(alerts=[alert(1, 1)]))   # перший кадр: тривоги вже були до відкриття сторінки
    expect(dash.page.locator("#alerts .alert")).to_have_count(1)
    expect(dash.page.locator("#toast .toast")).to_have_count(0)
    dash.push(dash.state(alerts=[alert(2, 4, zone="Зона B"), alert(1, 1)]))
    toast = dash.page.locator("#toast .toast")
    expect(toast).to_have_count(1)
    expect(toast).to_have_class("toast CRITICAL")
    expect(toast).to_contain_text("#4")


def test_alarm_toasts_of_one_level_share_one_line_with_a_count(dash):
    dash.push(dash.state())
    dash.push(dash.state(alerts=[alert(1, 1)]))
    dash.push(dash.state(alerts=[alert(3, 3), alert(2, 2), alert(1, 1)]))
    critical = dash.page.locator("#toast .toast.CRITICAL")
    expect(critical).to_have_count(1)
    expect(critical).to_contain_text("(ще 2)")
    expect(critical).to_contain_text("#3")   # названа найновіша ціль (сервер шле тривоги новими вперед)
    dash.push(dash.state(alerts=[alert(4, 4, level="WARNING"), alert(3, 3), alert(2, 2), alert(1, 1)]))
    expect(dash.page.locator("#toast .toast")).to_have_count(2)   # нижчий рівень не ховає вищий


def test_error_toasts_do_not_pile_up_and_never_push_out_an_alarm(dash):
    dash.push(dash.state())
    dash.push(dash.state(alerts=[alert(1, 1)]))
    dash.page.evaluate("""async () => { const {toast} = await import("/static/app/dossier.js");
        for (let i = 0; i < 6; i++) toast({level: "WARNING", text: "помилка " + i}); }""")
    toasts = dash.page.locator("#toast .toast")
    expect(toasts).to_have_count(3)
    expect(dash.page.locator("#toast .toast.CRITICAL")).to_have_count(1)
    expect(toasts.last).to_have_text("помилка 5")


@pytest.mark.parametrize("east", [-300.0, 0.0, 300.0])
def test_the_target_card_stands_beside_its_target(dash, east):
    dash.push(dash.state(tracks=[track(1, x=0.0, y=0.0)]))
    dash.page.locator("#tbody tr").first.click()
    card = dash.page.locator(".dossier .maplibregl-popup-content")
    expect(card).to_be_visible()
    dash.page.wait_for_timeout(700)
    dash.push(dash.state(tracks=[track(1, x=east, y=0.0)]))
    dash.page.wait_for_timeout(1500)   # ціль плавно долітає, картка за нею
    x = dash.page.evaluate("""async () => { const {S} = await import("/static/app/core.js"); const {toLL} = await import("/static/app/map.js");
        return S.map.project(toLL(S.state.tracks[0].x, S.state.tracks[0].y)).x + S.map.getContainer().getBoundingClientRect().x; }""")
    box = card.bounding_box()
    assert box["x"] >= x + 15 or box["x"] + box["width"] <= x - 15, (x, box)


def test_confirm_posts_the_decision_with_the_typed_note(dash):
    sent: list[dict[str, Any]] = []

    def review(route: Any) -> None:
        sent.append({"url": route.request.url, "body": json.loads(route.request.post_data or "{}")})
        route.fulfill(status=200, content_type="application/json", body="{}")
    dash.page.route("**/api/incidents/*/review", review)
    dash.push(dash.state(tracks=[track(1)], alerts=[alert(21, 1)]))
    card = dash.page.locator('.rv[data-id="21"]')
    open_details(dash.page, 21)
    card.locator("input[data-note]").fill("птах, не дрон")
    card.locator('button[data-review="dismissed"]').click()
    deadline = time.time() + 5
    while not sent and time.time() < deadline:
        dash.page.wait_for_timeout(50)
    assert sent and sent[0]["url"].endswith("/api/incidents/21/review")
    assert sent[0]["body"] == {"status": "dismissed", "note": "птах, не дрон"}


def test_failed_review_shows_a_warning_toast(dash):
    dash.page.route("**/api/incidents/*/review", lambda r: r.fulfill(status=500, body="boom"))
    dash.push(dash.state(alerts=[alert(30, 1)]))
    dash.page.locator('.rv[data-id="30"] button[data-review="confirmed"]').click()
    expect(dash.page.locator("#toast .toast.WARNING")).to_contain_text("Не вдалося зберегти рішення (HTTP 500)")


def test_comment_draft_and_focus_survive_a_new_alert(dash):
    dash.push(dash.state(alerts=[alert(40, 1)]))
    note = dash.page.locator('.rv[data-id="40"] input[data-note]')
    open_details(dash.page, 40)
    note.click()
    note.press_sequentially("пише оператор")
    dash.push(dash.state(alerts=[alert(41, 2), alert(40, 1)]))   # нова тривога перебудовує список
    expect(dash.page.locator("#alerts .alert")).to_have_count(2)
    note = dash.page.locator('.rv[data-id="40"] input[data-note]')
    expect(note).to_have_value("пише оператор")
    expect(note).to_be_focused()
    note.press_sequentially("!")
    expect(note).to_have_value("пише оператор!")


# ---------- картка тривоги: компактна, з «Скасувати», свої окремо ----------
def open_details(page: Page, aid: int) -> None:
    """Коментар, докази й повтор сховано, поки оператор не розгорне картку."""
    page.locator(f'button[data-more="{aid}"]').click()


def record_reviews(page: Page, status: int = 200) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    def review(route: Any) -> None:
        sent.append({"id": int(route.request.url.split("/")[-2]), **route.request.post_data_json})
        route.fulfill(status=status, content_type="application/json", body="{}")
    page.route("**/api/incidents/*/review", review)
    return sent


def wait_sent(page: Page, sent: list[Any], n: int) -> None:
    deadline = time.time() + 5
    while len(sent) < n and time.time() < deadline:
        page.wait_for_timeout(50)
    assert len(sent) == n, sent


def test_a_click_in_the_middle_of_a_card_never_decides(dash):
    sent = record_reviews(dash.page)
    dash.push(dash.state(tracks=[track(1, "CRITICAL", "enemy")], alerts=[alert(1, 1, side="enemy")]))
    dash.page.locator("#alerts .alert").click()   # Playwright клацає в центр
    dash.page.wait_for_timeout(300)
    assert sent == []
    expect(dash.page.locator('.rv[data-id="1"] input[data-note]')).to_be_visible()   # натомість картка розгорнулась


def test_a_decision_can_be_undone(dash):
    sent = record_reviews(dash.page)
    dash.push(dash.state(alerts=[alert(1, 7, side="enemy")]))
    open_details(dash.page, 1)
    dash.page.locator('.rv[data-id="1"] input[data-note]').fill("птах")
    dash.page.locator('.rv[data-id="1"] button[data-review="dismissed"]').click()
    bar = dash.page.locator("#undo")
    expect(bar).to_contain_text("#7")
    expect(bar).to_contain_text("відхилено")
    dash.push(dash.state(alerts=[alert(1, 7, side="enemy", status="dismissed", reviewed_by="oper", reviewed_at=1795352400.0, review_note="птах")]))
    bar.locator("button").click()
    wait_sent(dash.page, sent, 2)
    assert sent == [{"id": 1, "status": "dismissed", "note": "птах"}, {"id": 1, "status": "new", "note": None}]
    expect(bar).to_be_hidden()
    dash.push(dash.state(alerts=[alert(1, 7, side="enemy")]))
    expect(dash.page.locator('.rv[data-id="1"] input[data-note]')).to_have_value("птах")   # набране не пропало


def test_undo_returns_the_previous_decision_not_a_blank_one(dash):
    sent = record_reviews(dash.page)
    dash.push(dash.state(alerts=[alert(1, 7, status="confirmed", reviewed_by="oper", reviewed_at=1795352400.0, review_note="дрон")]))
    open_details(dash.page, 1)
    dash.page.locator('.rv[data-id="1"] button[data-review="dismissed"]').click()
    dash.page.locator("#undo button").click()
    wait_sent(dash.page, sent, 2)
    assert sent[1] == {"id": 1, "status": "confirmed", "note": "дрон"}


def test_a_failed_decision_offers_no_undo_and_a_failed_undo_keeps_the_button(dash):
    dash.page.route("**/api/incidents/*/review", lambda r: r.fulfill(status=500, body="boom"))
    dash.push(dash.state(alerts=[alert(1, 7)]))
    dash.page.locator('.rv[data-id="1"] button[data-review="dismissed"]').click()
    expect(dash.page.locator("#toast .toast.WARNING")).to_have_count(1)
    expect(dash.page.locator("#undo")).to_be_hidden()
    dash.page.unroute("**/api/incidents/*/review")
    dash.page.route("**/api/incidents/*/review", lambda r: r.fulfill(
        status=500 if r.request.post_data_json["status"] == "new" else 200, content_type="application/json", body="{}"))
    dash.page.locator('.rv[data-id="1"] button[data-review="dismissed"]').click()
    dash.page.locator("#undo button").click()
    expect(dash.page.locator("#toast .toast.WARNING")).to_have_count(2)
    expect(dash.page.locator("#undo button")).to_be_visible()


def test_a_double_click_decides_one_alert_only(dash):
    sent = record_reviews(dash.page)
    alarms = [alert(1, 1), alert(2, 2)]
    dash.push(dash.state(alerts=alarms))
    button = dash.page.locator('.rv[data-id="1"] button[data-review="dismissed"]')
    box = button.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    dash.page.mouse.click(x, y)
    wait_sent(dash.page, sent, 1)
    dash.push(dash.state(alerts=[alert(2, 2), alert(1, 1, status="dismissed", reviewed_by="oper", reviewed_at=1795352400.0)]))
    expect(dash.page.locator("#alerts .alert").first.locator(".rv")).to_have_attribute("data-id", "2")   # під курсором уже інша
    dash.page.evaluate("""([x, y]) => document.elementFromPoint(x, y).dispatchEvent(
        new MouseEvent("click", { bubbles: true, detail: 2 }))""", [x, y])
    dash.page.wait_for_timeout(300)
    assert [s["id"] for s in sent] == [1]


# ---------- кадр, що прийшов між натисканням і відпусканням, не краде клік ----------
def push_while_pressed(d: Dashboard, frame: dict[str, Any], mark: int = 4321) -> None:
    """Шле кадр і чекає, поки сторінка його намалює (лічильник подій у шапці від натискання не залежить)."""
    frame["stats"]["events_in"] = mark
    d.push(frame)
    expect(d.page.locator("#s-ev")).to_have_text(str(mark))


def centre(target: Any) -> tuple[float, float]:
    target.scroll_into_view_if_needed()
    box = target.bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def test_a_new_alarm_under_a_pressed_button_does_not_lose_the_decision(dash):
    sent = record_reviews(dash.page)
    dash.push(dash.state(alerts=[alert(1, 1)]))
    dash.page.mouse.move(*centre(dash.page.locator('.rv[data-id="1"] button[data-review="confirmed"]')))
    dash.page.mouse.down()
    both = [alert(2, 2), alert(1, 1)]
    push_while_pressed(dash, dash.state(alerts=both))
    dash.page.mouse.up()
    wait_sent(dash.page, sent, 1)
    assert sent[0]["id"] == 1
    dash.push(dash.state(alerts=both))
    expect(dash.page.locator("#alerts .alert")).to_have_count(2)   # відпустили: список наздоганяє


@pytest.fixture
def touch(server, browser):
    """Дашборд із сенсорним екраном: дотики йдуть через CDP, щоб між початком і кінцем міг прийти кадр."""
    ctx = browser.new_context(reduced_motion="reduce", viewport={"width": 1400, "height": 900}, locale=UK, has_touch=True)
    ctx.add_init_script(NO_STALE_WATCH)
    page = ctx.new_page()
    errors = watch_errors(page)
    assert sign_in(page, server["base"], "operator") == 200
    d = Dashboard(page, server["cfg"])

    def on_ws(ws: WebSocketRoute) -> None:
        d.ws = ws
    page.route_web_socket("**/ws", on_ws)
    page.goto(server["base"] + "/")
    wait_for_socket(d)
    cdp = ctx.new_cdp_session(page)

    def finger(kind: str, at: tuple[float, float] | None = None) -> None:
        cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": at[0], "y": at[1]}] if at else []})
    yield d, finger
    ctx.close()
    assert not errors, "\n".join(errors)


def decision(page: Any, incident: int, status: str) -> Any:
    return page.locator(f'.rv[data-id="{incident}"] button[data-review="{status}"]')


def test_a_tap_never_lands_on_the_alarm_that_arrived_under_the_finger(touch):
    """На дотику клік шукає ціль наприкінці натискання: перебудований список підставив би під палець іншу тривогу."""
    d, finger = touch
    sent = record_reviews(d.page)
    d.push(d.state(alerts=[alert(1, 1)]))
    finger("touchStart", centre(decision(d.page, 1, "confirmed")))
    push_while_pressed(d, d.state(alerts=[alert(2, 2), alert(1, 1)]))
    finger("touchEnd")
    wait_sent(d.page, sent, 1)
    assert sent[0]["id"] == 1


def test_a_long_tap_that_outlives_the_hold_decides_nothing(touch):
    """Стеля утримання минула, список перебудувався: краще загублене натискання, ніж рішення по чужій тривозі."""
    d, finger = touch
    sent = record_reviews(d.page)
    d.push(d.state(alerts=[alert(1, 1)]))
    finger("touchStart", centre(decision(d.page, 1, "confirmed")))
    d.page.wait_for_timeout(1200)
    push_while_pressed(d, d.state(alerts=[alert(2, 2), alert(1, 1)]))
    finger("touchEnd")
    d.page.wait_for_timeout(300)
    decision(d.page, 1, "dismissed").click()   # наступне справжнє натискання: воно й має бути єдиним рішенням
    wait_sent(d.page, sent, 1)
    assert [(r["id"], r["status"]) for r in sent] == [(1, "dismissed")]


@pytest.mark.parametrize("button", ["left", "right"])
def test_a_second_pointer_cannot_lend_its_press_to_a_tap(touch, button):
    """Палець і миша разом: натискання миші на чужій тривозі не робить її ціллю дотику, що почався раніше."""
    d, finger = touch
    sent = record_reviews(d.page)
    d.push(d.state(alerts=[alert(1, 1)]))
    finger("touchStart", centre(decision(d.page, 1, "confirmed")))
    d.page.wait_for_timeout(1200)
    push_while_pressed(d, d.state(alerts=[alert(2, 2), alert(1, 1)]))
    d.page.mouse.move(*centre(decision(d.page, 2, "confirmed")))
    d.page.mouse.down(button=button)
    finger("touchEnd")
    d.page.wait_for_timeout(500)
    assert sent == []


def test_a_tap_that_began_beside_a_button_never_decides(touch):
    d, finger = touch
    sent = record_reviews(d.page)
    d.push(d.state(alerts=[alert(2, 2), alert(1, 1)]))
    below = centre(decision(d.page, 1, "confirmed"))   # тут кнопка опиниться, коли прийде друга тривога
    d.push(d.state(alerts=[alert(1, 1)]))
    expect(d.page.locator('.rv[data-id="2"]')).to_have_count(0)
    finger("touchStart", below)
    d.page.wait_for_timeout(1200)
    push_while_pressed(d, d.state(alerts=[alert(2, 2), alert(1, 1)]))
    finger("touchEnd")
    d.page.wait_for_timeout(300)
    decision(d.page, 1, "dismissed").click()
    wait_sent(d.page, sent, 1)
    assert [(r["id"], r["status"]) for r in sent] == [(1, "dismissed")]


def test_an_emptied_list_does_not_pull_the_button_from_under_the_finger(touch):
    d, finger = touch
    sent = record_reviews(d.page)
    d.push(d.state(alerts=[alert(1, 1)]))
    finger("touchStart", centre(decision(d.page, 1, "confirmed")))
    push_while_pressed(d, d.state(alerts=[]))
    push_while_pressed(d, d.state(alerts=[alert(2, 2)]), 4322)
    finger("touchEnd")
    wait_sent(d.page, sent, 1)
    assert sent[0]["id"] == 1


@pytest.mark.parametrize("press", ["mouse", "space"])
def test_undo_never_reverses_a_decision_that_arrived_under_the_press(dash, press):
    """Відповідь на друге рішення може прийти, поки «Скасувати» натиснуте: кнопка та сама, а ціль уже інша."""
    sent, held = [], []

    def review(route: Any) -> None:
        sent.append((int(route.request.url.split("/")[-2]), route.request.post_data_json["status"]))
        if len(sent) == 2:
            held.append(route)   # відповідь на друге рішення затримуємо
        else:
            route.fulfill(status=200, content_type="application/json", body="{}")
    page = dash.page
    page.route("**/api/incidents/*/review", review)
    dash.push(dash.state(alerts=[alert(2, 2), alert(1, 1)]))
    bar = page.locator("#undo span")
    page.locator('.rv[data-id="1"] button[data-review="confirmed"]').click()
    expect(bar).to_contain_text("#1")
    page.locator('.rv[data-id="2"] button[data-review="confirmed"]').click()
    wait_sent(page, held, 1)
    button = page.locator("#undo button")
    if press == "mouse":
        page.mouse.move(*centre(button))
        page.mouse.down()
    else:
        button.focus()
        page.keyboard.down("Space")
    held[0].fulfill(status=200, content_type="application/json", body="{}")
    expect(bar).to_contain_text("#2")
    if press == "mouse":
        page.mouse.up()
    else:
        page.keyboard.up("Space")
    page.wait_for_timeout(300)
    assert sent == [(1, "confirmed"), (2, "confirmed")]
    button.click()   # свіже натискання скасовує те, що написано на панелі
    wait_sent(page, sent, 3)
    assert sent[2] == (2, "new")


def test_a_decision_from_the_keyboard_still_works(dash):
    sent = record_reviews(dash.page)
    dash.push(dash.state(alerts=[alert(1, 1)]))
    decision(dash.page, 1, "confirmed").press("Enter")
    wait_sent(dash.page, sent, 1)
    assert sent[0]["id"] == 1


def test_a_press_on_a_sensor_survives_the_next_frame(dash):
    """Список датчиків малювався заново на кожному кадрі, тобто двічі на секунду."""
    dash.push(dash.state())
    tab(dash.page, "sensors")
    dash.page.mouse.move(*centre(dash.page.locator("#sensors .sensor > span").first))
    dash.page.mouse.down()
    push_while_pressed(dash, dash.state())
    dash.page.mouse.up()
    expect(dash.page.locator("#sensors .sensor-spec")).to_have_count(1)


def test_a_press_on_a_track_row_survives_a_changed_altitude(dash):
    dash.push(dash.state(tracks=[track(1)]))
    dash.page.mouse.move(*centre(dash.page.locator("#tbody tr").first))
    dash.page.mouse.down()
    push_while_pressed(dash, dash.state(tracks=[track(1, z=75.0)]))
    dash.page.mouse.up()
    expect(dash.page.locator("#tbody tr.sel")).to_have_count(1)


def test_a_press_on_more_in_the_target_card_survives_the_next_frame(dash):
    card = open_card(dash)
    summary = card.locator("summary")
    expect(summary).to_be_visible()
    dash.page.wait_for_timeout(700)   # карта доїжджає до цілі
    dash.page.mouse.move(*centre(summary))
    dash.page.mouse.down()
    push_while_pressed(dash, dash.state(tracks=[track(1, z=75.0)]))
    dash.page.mouse.up()
    expect(card.locator("details")).to_have_attribute("open", "")


def test_a_pressed_lost_target_row_stays_until_released(dash):
    def lost(age: float) -> dict[str, Any]:
        return dash.state(lost=[{"id": 3, "age": age, "reason": "dive", "x": 0, "y": 0, "z": 10, "vx": 1, "vy": 1, "model_name": None,
                                 "side": "enemy", "level": "WARNING", "err": 5, "search": {"fx": 10, "fy": 10, "r": 20}}])

    dash.push(lost(4.0))
    row = dash.page.locator("#lost-list .lost-row")
    dash.page.mouse.move(*centre(row))
    pressed = row.element_handle()
    dash.page.mouse.down()
    push_while_pressed(dash, lost(5.0))
    assert pressed.evaluate("el => el.isConnected"), "рядок під курсором замінено"
    dash.page.mouse.up()
    dash.push(lost(6.0))
    expect(row).to_contain_text("6")
    dash.page.mouse.move(*centre(row))
    dash.page.mouse.down()
    push_while_pressed(dash, dash.state(lost=[]), 4322)
    expect(row).to_be_visible()   # порожній список не ховає блок, поки на ньому натиснуто
    dash.page.mouse.up()
    dash.push(dash.state(lost=[]))
    expect(row).to_be_hidden()


def test_a_held_button_does_not_freeze_the_list_for_good(dash):
    dash.push(dash.state(alerts=[alert(1, 1)]))
    dash.page.mouse.move(*centre(dash.page.locator("#alerts .alert .top")))
    dash.page.mouse.down()
    dash.page.wait_for_timeout(1300)   # довше за стелю утримання
    push_while_pressed(dash, dash.state(alerts=[alert(2, 2), alert(1, 1)]))
    expect(dash.page.locator("#alerts .alert")).to_have_count(2)
    dash.page.mouse.up()


FRIEND = {"side": "friend", "model": "leleka-100", "model_name": "Лелека-100"}


def friend_track(tid: int, **kw: Any) -> dict[str, Any]:
    return track(tid, "CRITICAL", **{**FRIEND, "rf_stale": False, "rf_change": None, "rf_current": "leleka-100", **kw})


def shown_order(page: Page) -> list[str]:
    return page.locator("#alerts .rv").evaluate_all("els => els.map(e => e.dataset.id)")


def test_hostile_alerts_come_first_and_friends_are_folded_but_counted(dash):
    decided = {"reviewed_by": "o", "reviewed_at": 1795352400.0}
    dash.push(dash.state(tracks=[friend_track(1)], alerts=[
        alert(1, 1, **FRIEND), alert(2, 2, level="WARNING"), alert(3, 3, side="enemy"),
        alert(4, 4, status="confirmed", **decided, **FRIEND), alert(5, 5, status="dismissed", **decided)]))
    page = dash.page
    expect(page.locator("#alerts .alert")).to_have_count(5)
    assert shown_order(page) == ["3", "2", "5", "1", "4"]
    fold = page.locator("#alerts button.friends")
    expect(fold).to_contain_text("Свої: 2")
    expect(fold).to_contain_text("без рішення: 1")
    expect(fold).to_have_attribute("aria-expanded", "false")
    expect(page.locator('.rv[data-id="1"]')).to_be_hidden()
    expect(page.locator("#alerts-new")).to_have_text("· без рішення: 3")   # згорнуті свої лишаються в лічильнику
    fold.click()
    expect(page.locator('.rv[data-id="1"]')).to_be_visible()
    dash.push(dash.state(tracks=[friend_track(1), friend_track(6)], alerts=[alert(6, 6, **FRIEND), alert(1, 1, **FRIEND)]))
    expect(page.locator('.rv[data-id="6"]')).to_be_visible()   # розгорнуте лишається розгорнутим


@pytest.mark.parametrize("live", [
    {"side": "enemy"}, {"side": "unknown"}, {"identity_conflict": True}, {"rf_stale": True}, {"model": "furia"},
    {"rf_current": None}, {"rf_current": "conflict"}, {"rf_current": "geran-2"},   # журнал змін (rf_change) ще мовчить
    {"rf_change": {"previous": "leleka-100", "current": "conflict"}},   # накопичені голоси ще кажуть «свій»
    {"rf_change": {"previous": "leleka-100", "current": "geran-2"}}])
def test_a_friend_whose_identity_is_in_doubt_is_not_folded(dash, live):
    dash.push(dash.state(tracks=[friend_track(1, **live)], alerts=[alert(1, 1, **FRIEND)]))
    expect(dash.page.locator('.rv[data-id="1"]')).to_be_visible()
    expect(dash.page.locator("#alerts button.friends")).to_have_count(0)


def test_a_change_back_to_the_same_friendly_model_may_be_folded(dash):
    back = {"previous": "conflict", "current": "leleka-100"}
    dash.push(dash.state(tracks=[friend_track(1, rf_change=back)], alerts=[alert(1, 1, **FRIEND)]))
    expect(dash.page.locator("#alerts button.friends")).to_be_visible()


def test_a_card_unfolds_when_rf_data_stop_agreeing(dash):
    """Обмеження журналу (одна зміна на 30 с) не має затримувати те, що бачить оператор."""
    alarms, page = [alert(1, 1, **FRIEND), alert(2, 2, level="WARNING")], dash.page
    old = {"previous": "geran-2", "current": "leleka-100"}
    dash.push(dash.state(tracks=[friend_track(1, rf_change=old)], alerts=alarms))
    expect(page.locator('.rv[data-id="1"]')).to_be_hidden()
    dash.push(dash.state(tracks=[friend_track(1, rf_change=old, rf_current=None)], alerts=alarms))
    expect(page.locator('.rv[data-id="1"]')).to_be_visible()
    assert shown_order(page) == ["2", "1"]
    dash.push(dash.state(tracks=[friend_track(1, rf_change=old, rf_current="conflict")], alerts=alarms))
    expect(page.locator("#alerts .rv").first).to_have_attribute("data-id", "1")   # стійка суперечність: серед загроз


def test_an_undecided_friend_stays_in_sight_when_its_track_is_gone(dash):
    alarms = [alert(1, 1, **FRIEND), alert(2, 2, **FRIEND), alert(3, 3, level="WARNING")]
    page = dash.page
    dash.push(dash.state(tracks=[friend_track(1, side="enemy"), friend_track(2)], alerts=alarms))
    expect(page.locator('.rv[data-id="1"]')).to_be_visible()
    expect(page.locator('.rv[data-id="2"]')).to_be_hidden()
    dash.push(dash.state(tracks=[], alerts=alarms))   # зникнення треку нічого не підтверджує
    expect(page.locator('.rv[data-id="2"]')).to_be_visible()
    expect(page.locator('.rv[data-id="1"]')).to_be_visible()
    assert shown_order(page) == ["1", "3", "2"]   # та, що виявилась «не своєю», лишається серед загроз


def test_a_restored_friend_does_not_borrow_a_new_track_with_the_same_number(dash):
    dash.push(dash.state(tracks=[friend_track(1)], alerts=[alert(1, 1, restored=True, **FRIEND)]))
    expect(dash.page.locator('.rv[data-id="1"]')).to_be_visible()
    expect(dash.page.locator("#alerts button.friends")).to_have_count(0)


def test_four_cards_fit_a_laptop_and_open_details_survive_new_frames(dash):
    dash.page.set_viewport_size({"width": 1440, "height": 900})
    alarms = [alert(i, i, side="enemy", ts=time.time()) for i in range(1, 9)]   # сьогоднішні: у старих ще й дата окремим рядком
    dash.push(dash.state(alerts=alarms))
    box = dash.page.locator("#alerts").bounding_box()
    fourth = dash.page.locator("#alerts .alert").nth(3).bounding_box()
    assert fourth["y"] + fourth["height"] <= box["y"] + box["height"] + 1, (fourth, box)
    note, replay = dash.page.locator('.rv[data-id="1"] input[data-note]'), dash.page.locator('button[data-replay="1"]')
    expect(note).to_be_hidden()
    expect(replay).to_be_hidden()
    open_details(dash.page, 1)
    dash.push(dash.state(alerts=[alert(9, 9, side="enemy"), *alarms]))
    expect(dash.page.locator("#alerts .alert")).to_have_count(9)
    expect(note).to_be_visible()
    expect(replay).to_be_visible()
    open_details(dash.page, 1)
    expect(note).to_be_hidden()


def test_weak_evidence_is_visible_without_opening_the_card(dash):
    """Рішення за одним радаром ризиковане: оператор має бачити це до кліку."""
    dash.push(dash.state(alerts=[alert(1, 1, sensors=["radar"], model=None, model_name=None), alert(2, 2)]))
    weak = dash.page.locator("#alerts .alert", has=dash.page.locator('.rv[data-id="1"]')).locator(".evidence")
    expect(weak).to_be_visible()
    expect(weak).to_contain_text("лише радар")
    expect(dash.page.locator("#alerts .alert", has=dash.page.locator('.rv[data-id="2"]')).locator(".evidence")).to_be_hidden()


def test_decision_buttons_are_readable_and_big_enough_for_a_finger(dash):
    dash.push(dash.state(alerts=[alert(1, 1)]))
    ratio = """el => {
        const rgb = s => s.match(/[\\d.]+/g).map(Number), lum = c => { const f = c.slice(0, 3).map(v => (v /= 255) <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4);
            return .2126 * f[0] + .7152 * f[1] + .0722 * f[2]; };
        let bg = el; while (bg && (rgb(getComputedStyle(bg).backgroundColor)[3] ?? 1) === 0) bg = bg.parentElement;
        const [a, b] = [lum(rgb(getComputedStyle(el).color)), lum(rgb(getComputedStyle(bg).backgroundColor))].sort((x, y) => y - x);
        return (a + .05) / (b + .05);
    }"""
    for selector in ("button[data-review]", ".alert .meta", ".alert .id"):
        el = dash.page.locator(f"#alerts {selector}").first
        assert el.evaluate(ratio) >= 7, selector
        assert float(el.evaluate("e => parseFloat(getComputedStyle(e).fontSize)")) >= 13, selector
    dash.page.set_viewport_size({"width": 390, "height": 844})
    for i in range(2):
        assert dash.page.locator("#alerts button[data-review]").nth(i).bounding_box()["height"] >= 44
    assert dash.page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_no_stripes_over_the_text(dash):
    assert "repeating-linear-gradient" not in dash.page.locator("#hud").evaluate("e => getComputedStyle(e).backgroundImage")


def test_untrusted_alert_text_is_escaped(dash):
    evil = '<img src=x onerror="window.__pwned=1">'
    dash.push(dash.state(alerts=[alert(50, 1, zone=evil, status="dismissed", reviewed_by=evil, reviewed_at=1795352400.0,
                                       review_note=evil)]))
    card = dash.page.locator("#alerts .alert")
    expect(card).to_contain_text(evil)
    assert dash.page.locator("#alerts img").count() == 0
    assert dash.page.evaluate("window.__pwned") is None


# ---------- AI-асистент ----------
def test_ai_answer_is_rendered_as_safe_markdown_with_tool_chips(dash):
    asked: list[Any] = []

    def ask(route: Any) -> None:
        asked.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"answer": "У зоні **2 цілі** <b>x</b>", "tool_calls": [{"name": "get_incident_stats"}]}))
    dash.page.route("**/api/ai/ask", ask)
    tab(dash.page, "ai")
    dash.page.locator("#ai-q-input").fill("що в зоні A?")
    dash.page.locator("#ai-form button").click()
    answer = dash.page.locator("#ai-log .ai-a")
    expect(answer.locator("strong")).to_have_text("2 цілі")
    expect(answer).to_contain_text("<b>x</b>")   # HTML від моделі лишається текстом
    expect(answer.locator(".tool-chip")).to_have_text("get_incident_stats")
    expect(dash.page.locator("#ai-log .ai-q")).to_have_text("що в зоні A?")
    assert asked == [{"question": "що в зоні A?", "lang": "uk"}]


def test_ai_unavailable_is_reported(dash):
    dash.page.route("**/api/ai/ask", lambda r: r.fulfill(status=503, body="{}"))
    tab(dash.page, "ai")
    dash.page.locator("#ai-q-input").fill("стан?")
    dash.page.locator("#ai-form button").click()
    expect(dash.page.locator("#ai-log .ai-a")).to_have_text("AI недоступний")


# ---------- ролі ----------
def test_viewer_sees_no_review_buttons_editor_or_ai(dash_as):
    d = dash_as("viewer")
    d.push(d.state(alerts=[alert(1, 1), alert(2, 1, status="confirmed", reviewed_by="oper", reviewed_at=1795352400.0)]))
    expect(d.page.locator("#alerts .alert")).to_have_count(2)
    expect(d.page.locator("button[data-review]")).to_have_count(0)
    expect(d.page.locator("input[data-note]")).to_have_count(0)
    expect(d.page.locator('.rv[data-id="2"] .st')).to_have_text("✓ підтверджено")   # підсумок рішення видно
    expect(d.page.locator("#edit-sensors")).to_be_hidden()
    expect(d.page.locator("#ai-box")).to_be_hidden()
    expect(d.page.locator("#audit-box")).to_be_hidden()
    expect(d.page.locator("#tab-ai")).to_be_hidden()      # вкладок AI й журналу в перегляду немає
    expect(d.page.locator("#tab-audit")).to_be_hidden()
    expect(d.page.locator("#who-name")).to_have_text("viewer (перегляд)")
    assert not d.errors, d.errors


def test_operator_reviews_but_cannot_edit_layout(dash_as):
    d = dash_as("operator")
    d.push(d.state(alerts=[alert(1, 1)]))
    expect(d.page.locator("button[data-review]")).to_have_count(2)
    tab(d.page, "ai")
    expect(d.page.locator("#ai-form")).to_be_visible()
    tab(d.page, "sensors")
    expect(d.page.locator("#edit-sensors")).to_be_hidden()
    expect(d.page.locator("#audit-box")).to_be_hidden()
    expect(d.page.locator("#catalog-body [draggable]")).to_have_count(0)
    assert not d.errors, d.errors


def test_forbidden_review_shows_insufficient_rights_toast(dash):
    dash.page.route("**/api/incidents/*/review", lambda r: r.fulfill(status=403, body="{}"))
    dash.push(dash.state(alerts=[alert(60, 1)]))
    dash.page.locator('.rv[data-id="60"] button[data-review="confirmed"]').click()
    expect(dash.page.locator("#toast .toast.WARNING")).to_contain_text("Недостатньо прав")


def test_admin_sees_audit_tab_with_integrity_ok(dash_as):
    d = dash_as("admin")
    tab(d.page, "sensors")
    expect(d.page.locator("#edit-sensors")).to_be_visible()
    tab(d.page, "ai")
    expect(d.page.locator("#ai-form")).to_be_visible()
    tab(d.page, "audit")
    expect(d.page.locator("#audit-box")).to_be_visible()
    expect(d.page.locator("#audit-body tr", has_text="login").first).to_be_visible()
    expect(d.page.locator("#audit-integrity")).to_have_text("цілий на момент старту")
    assert not d.errors, d.errors


def test_audit_rows_are_rendered_as_text(dash_as, server):
    # Невідоме ім'я журнал не зберігає (там може бути пароль), а відомі імена конфіг обмежує безпечними символами. Тож
    # зловмисний рядок потрапляє в журнал через шлях відмовленого запиту (запис `denied`): клієнт керує ним повністю.
    evil = '<img src=x onerror=window.__pwned=1>'
    d0 = dash_as("viewer")
    status = d0.page.evaluate("""async (p) => (await fetch(p, {method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"}, body: "{}"})).status""", f"/api/incidents/{evil}/review")
    assert status == 403
    d = dash_as("admin")
    tab(d.page, "audit")
    row = d.page.locator("#audit-body tr", has_text="denied").first
    expect(row).to_contain_text(evil)
    assert d.page.locator("#audit-body img").count() == 0
    assert d.page.evaluate("window.__pwned") is None
    assert not d.errors, d.errors


# ---------- відтворення інциденту ----------
def replay_payload(cfg: dict[str, Any], complete: bool = True) -> dict[str, Any]:
    row = lambda x, lvl: [1, x, 20.0, 50.0, 1.0, 0.0, lvl, "e", 0, 1, 0]  # noqa: E731
    return {"incident_id": 7, "ts": 1795352316.0, "complete": complete, "v": 1, "step": 0.2,
            "target": {"track_id": 1, "pos": [10.0, 20.0, 50.0], "level": "WARNING", "zone": "A"},
            "setup": {"sensors": [{k: s[k] for k in ("id", "label", "pos", "max_range", "heading_deg", "fov_deg")} for s in cfg["sensors"]],
                      "zones": cfg["zones"], "origin": cfg["origin"]},
            "frames": [[-3.0, [row(8.0, 0)]], [-2.0, [row(9.0, 0)]], [0.0, [row(10.0, 1)]], [2.0, [row(11.0, 1)]]]}


def test_replay_plays_pauses_seeks_and_restores_live_view(dash):
    dash.page.route("**/api/incidents/7/replay", lambda r: r.fulfill(json=replay_payload(dash.cfg)))
    dash.push(dash.state(tracks=[track(1)], alerts=[alert(7, 1)]))
    open_details(dash.page, 7)
    dash.page.locator('button[data-replay="7"]').click()
    expect(dash.page.locator("#replay")).to_be_visible()
    expect(dash.page.locator("#rp-time")).to_contain_text("T")
    dash.page.locator("#rp-play").click()   # пауза
    expect(dash.page.locator("#rp-play")).to_have_text("▶")
    dash.page.locator("#rp-seek").fill("0")
    expect(dash.page.locator("#rp-time")).to_have_text("T−3 с")
    dash.page.locator("#rp-seek").fill("3")
    expect(dash.page.locator("#rp-time")).to_have_text("T+2 с")
    dash.page.locator("#rp-close").click()
    expect(dash.page.locator("#replay")).to_be_hidden()
    dash.push(dash.state(tracks=[track(2), track(3)], alerts=[alert(7, 1)]))
    expect(dash.page.locator("#tbody tr")).to_have_count(2)   # живий вигляд повернувся


def test_live_alerts_still_arrive_during_replay(dash):
    dash.page.route("**/api/incidents/7/replay", lambda r: r.fulfill(json=replay_payload(dash.cfg)))
    dash.push(dash.state(tracks=[track(1)], alerts=[alert(7, 1)]))
    open_details(dash.page, 7)
    dash.page.locator('button[data-replay="7"]').click()
    expect(dash.page.locator("#replay")).to_be_visible()
    dash.push(dash.state(tracks=[track(1)], alerts=[alert(8, 1, level="CRITICAL"), alert(7, 1)]))
    expect(dash.page.locator("#alerts .alert")).to_have_count(2)   # жива тривога не губиться під час відтворення
    dash.page.keyboard.press("Escape")
    expect(dash.page.locator("#replay")).to_be_hidden()


def test_missing_replay_gives_a_toast_not_a_player(dash):
    dash.page.route("**/api/incidents/7/replay", lambda r: r.fulfill(status=404, json={"detail": "немає"}))
    dash.push(dash.state(tracks=[track(1)], alerts=[alert(7, 1)]))
    open_details(dash.page, 7)
    dash.page.locator('button[data-replay="7"]').click()
    expect(dash.page.locator("#toast .toast.WARNING")).to_contain_text("Запису відтворення")
    expect(dash.page.locator("#replay")).to_be_hidden()


# ---------- розкладка: роздільник і відкріплені панелі ----------
def aside_width(page: Page) -> float:
    return float(page.evaluate("document.querySelector('aside').getBoundingClientRect().width"))


def test_splitter_resizes_the_side_panel_and_remembers_it(dash):
    page = dash.page
    assert abs(aside_width(page) - 348) < 2
    box = page.locator("#splitter").bounding_box()
    assert box is not None
    y = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + 3, y)
    page.mouse.down()
    page.mouse.move(box["x"] - 150, y, steps=5)
    page.mouse.up()
    assert 480 < aside_width(page) < 520
    page.reload()
    expect(page.locator("#conn")).to_have_text("на звʼязку", timeout=20_000)
    assert 480 < aside_width(page) < 520   # ширина пережила перезавантаження
    page.locator("#splitter").dblclick()
    assert abs(aside_width(page) - 348) < 2
    page.locator("#splitter").focus()
    page.keyboard.press("ArrowLeft")
    assert abs(aside_width(page) - 368) < 2   # з клавіатури: 20 px за натискання
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")
    assert abs(aside_width(page) - 328) < 2
    for _ in range(10):
        page.keyboard.press("Shift+ArrowRight")
    assert abs(aside_width(page) - 280) < 2   # менше мінімуму не стискається


def open_panel(dash: Dashboard, name: str) -> Dashboard:
    """Відкріплена панель у тому ж контексті (та сама сесія й BroadcastChannel), WebSocket підмінено так само."""
    page = dash.page.context.new_page()
    panel = Dashboard(page, dash.cfg)
    panel.errors = watch_errors(page)

    def on_ws(ws: WebSocketRoute) -> None:
        panel.ws = ws
    page.route_web_socket("**/ws", on_ws)
    page.goto(dash.page.url.split("/")[0] + "//" + dash.page.url.split("/")[2] + "/panel/" + name)
    wait_for_socket(panel)
    return panel


def test_detach_button_opens_the_panel_in_its_own_window(dash):
    with dash.page.expect_popup() as popup:
        dash.page.locator('button[data-detach="alerts"]').click()
    assert popup.value.url.endswith("/panel/alerts")
    popup.value.close()


def test_detached_alerts_panel_shows_only_alerts_and_reviews_them(dash):
    panel = open_panel(dash, "alerts")
    errors = panel.errors
    panel.push(panel.state(tracks=[track(7, "CRITICAL", "enemy")], alerts=[alert(1, 7)]))
    expect(panel.page.locator("#alerts .alert")).to_have_count(1)
    expect(panel.page.locator("#mapwrap")).to_be_hidden()
    expect(panel.page.locator("#tracks")).to_be_hidden()
    expect(panel.page.locator("#sensors-box")).to_be_hidden()
    expect(panel.page.locator("#ai-box")).to_be_hidden()   # правило з #id не має перебивати приховування
    expect(panel.page.locator("#audit-box")).to_be_hidden()
    posted: list[Any] = []

    def review(route: Any) -> None:
        posted.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body="{}")
    panel.page.route("**/api/incidents/1/review", review)
    panel.page.locator('#alerts button[data-review="confirmed"]').click()
    deadline = time.time() + 5
    while not posted and time.time() < deadline:
        panel.page.wait_for_timeout(50)
    assert posted == [{"status": "confirmed", "note": None}]
    assert not errors, "\n".join(errors)


def test_clicks_in_detached_panels_drive_the_main_window(dash):
    tracks = [track(1), track(2, "CRITICAL", "enemy")]
    dash.push(dash.state(tracks=tracks, alerts=[alert(1, 2)]))
    tracks_panel = open_panel(dash, "tracks")
    alerts_panel = open_panel(dash, "alerts")
    for p in (tracks_panel, alerts_panel):
        p.push(p.state(tracks=tracks, alerts=[alert(1, 2)]))
    expect(alerts_panel.page.locator("#alerts .alert")).to_have_count(1)
    expect(tracks_panel.page.locator('#tbody tr[data-id="1"]')).to_be_visible()
    expect(tracks_panel.page.locator("#alerts")).to_be_hidden()
    tracks_panel.page.locator('#tbody tr[data-id="1"]').click()
    expect(dash.page.locator('#tbody tr[data-id="1"]')).to_have_class("sel")   # головне вікно виділило ціль
    alerts_panel.page.locator("#alerts .alert .id").click()
    dash.push(dash.state(tracks=tracks, alerts=[alert(1, 2)]))
    expect(dash.page.locator('#tbody tr[data-id="2"]')).to_have_class("sel")
    for p in (tracks_panel, alerts_panel):
        assert not p.errors, "\n".join(p.errors)


# ---------- вкладки бокової панелі ----------
def test_tabs_show_one_bottom_pane_and_keep_alerts_visible(dash):
    page = dash.page
    dash.push(dash.state(tracks=[track(1)], alerts=[alert(1, 1)]))
    expect(page.locator("#tracks")).to_be_visible()
    expect(page.locator("#sensors-box")).to_be_hidden()
    expect(page.locator("#ai-box")).to_be_hidden()
    tab(page, "sensors")
    expect(page.locator("#sensors-box")).to_be_visible()
    expect(page.locator("#tracks")).to_be_hidden()
    expect(page.locator("#alerts .alert")).to_be_visible()   # тривоги видно на будь-якій вкладці
    tab(page, "ai")
    expect(page.locator("#ai-box")).to_be_visible()
    expect(page.locator("#alerts .alert")).to_be_visible()
    page.locator("#tab-ai").focus()
    page.keyboard.press("ArrowRight")   # стрілки перемикають вкладки (admin бачить ще й журнал, оператор повертається до треків)
    expect(page.locator("#tab-ai")).to_have_attribute("aria-selected", "false")


def test_selected_tab_is_remembered_and_lost_sensor_marks_its_tab(dash):
    page = dash.page
    tab(page, "sensors")
    page.reload()
    expect(page.locator("#conn")).to_have_text("на звʼязку", timeout=20_000)
    expect(page.locator("#sensors-box")).to_be_visible()   # після перезавантаження та сама вкладка
    tab(page, "tracks")
    sensors = [{"id": s["id"], "label": s["kind"], "state": "LOST" if s["kind"] == "radar" else "OK", "age_s": 9.0} for s in dash.cfg["sensors"]]
    page.route_web_socket("**/ws", lambda ws: setattr(dash, "ws", ws))
    page.reload()
    expect(page.locator("#conn")).to_have_text("на звʼязку")
    dash.push(dash.state(sensors=sensors))
    expect(page.locator("#tab-sensors")).to_have_class("warn")   # втрату датчика видно, хоч відкрито треки


# ---------- плавний рух цілей ----------
def test_targets_glide_between_scan_frames(server, browser):
    ctx = browser.new_context(locale=UK)   # без reduced_motion: саме він вимикає згладжування
    page = ctx.new_page()
    errors = watch_errors(page)
    assert sign_in(page, server["base"], "viewer") == 200
    page.goto(server["base"] + "/")
    expect(page.locator("#conn")).to_have_text("на звʼязку")
    xs = page.evaluate("""async () => {
        const { S } = await import("/static/app/core.js"), m = await import("/static/app/map.js");
        S.cfg = { ...S.cfg, scan_dt: 0.5 }; S.replay = null;
        const tr = x => ({ id: 9001, x, y: 0, vx: 10, vy: 0 });
        S.state = { tracks: [tr(0)] }; m.displayTracks(1000);
        S.state = { tracks: [tr(5)] };                      // новий кадр: ціль за вимірюванням у 5 м, летить 10 м/с
        const at = t => m.displayTracks(t)[0].x;
        const out = [at(1000), at(1250), at(1500), at(3500)];   // початок, половина, кінець кадру, кадр, що дуже запізнився
        S.state = { tracks: [tr(5000)] };                   // стрибок на кілометри: не пливемо, а стаємо на місце
        out.push(at(1500));
        return out;
    }""")
    assert xs[0] == 0 and abs(xs[1] - 5) < 1e-6 and abs(xs[2] - 10) < 1e-6   # рівномірно від 0 до передбаченого 10 м
    assert abs(xs[3] - 20) < 1e-6   # запізнілий кадр: ще не довше за 1 с по швидкості, далі стоїмо
    assert xs[4] == 5000
    ctx.close()
    assert not errors, "\n".join(errors)


# ---------- прогноз і втрачені цілі ----------
def lost(tid: int, reason: str = "dive", side: str = "enemy", age: float = 12.0, **kw: Any) -> dict[str, Any]:
    r = {"id": tid, "age": age, "reason": reason, "x": 100.0, "y": 50.0, "z": 40.0, "vx": 10.0, "vy": 0.0, "model_name": "Герань-2",
         "side": side, "level": "WARNING", "err": 6.0, "search": {"fx": 220.0, "fy": 50.0, "r": 30.0}}
    r.update(kw)
    return r


def test_lost_targets_are_listed_with_a_reason_and_announced_once(dash):
    page = dash.page
    expect(page.locator("#lost-box")).to_be_hidden()   # поки нікого не втрачено, блоку немає
    dash.push(dash.state(tracks=[track(1)]))            # перший кадр: нічого не оголошуємо
    dash.push(dash.state(tracks=[track(1)], lost=[lost(7), lost(8, "low", side="friend")]))
    expect(page.locator("#lost-box")).to_be_visible()
    expect(page.locator("#lost-list .lost-row")).to_have_count(2)
    expect(page.locator('#lost-list .lost-row[data-id="7"]')).to_contain_text("імовірно впала")
    toasts = page.locator("#toast .toast.WARNING")
    expect(toasts).to_have_count(1)                      # тост лише про чужу ціль: про «свого» не лякаємо
    expect(toasts.first).to_contain_text("#7")
    dash.push(dash.state(tracks=[track(1)], lost=[lost(7, age=13.0), lost(8, "low", side="friend")]))
    expect(toasts).to_have_count(1)                      # той самий запис удруге не оголошується


def test_untrusted_lost_text_is_escaped_and_forecast_toggle_exists(dash):
    dash.push(dash.state(lost=[lost(9, "unknown", model_name="<img src=x onerror=window.__pwned=1>")]))
    expect(dash.page.locator("#lost-list .lost-row")).to_contain_text("<img src=x")
    assert dash.page.locator("#lost-list img").count() == 0
    assert dash.page.evaluate("window.__pwned") is None
    dash.page.locator("#legend-toggle").click()
    expect(dash.page.locator("#fc-on")).to_be_checked()   # прогноз за замовчуванням увімкнено


# ---------- мови: EN, FR, UK ----------
# усе, що людина може прочитати: видимий і прихований у цю мить текст, підказки, підписи для читачів екрана, поля
ALL_TEXT = """() => {
  const out = [document.title];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) if (!walker.currentNode.parentElement.closest("script, style")) out.push(walker.currentNode.textContent);
  for (const el of document.querySelectorAll("[title], [aria-label], [placeholder]"))
    for (const a of ["title", "aria-label", "placeholder"]) if (el.hasAttribute(a)) out.push(el.getAttribute(a));
  return out.map(s => s.trim()).filter(s => /[Ѐ-ӿ]/.test(s));
}"""


def open_in(server: dict[str, Any], browser: Any, locale: str, role: str = "operator") -> tuple[Any, Dashboard]:
    """Дашборд у браузері з такою мовою; WebSocket підмінено, кадри шле тест."""
    ctx = browser.new_context(reduced_motion="reduce", viewport={"width": 1400, "height": 900}, locale=locale)
    ctx.add_init_script(NO_STALE_WATCH)
    page = ctx.new_page()
    errors = watch_errors(page)
    assert sign_in(page, server["base"], role) == 200
    d = Dashboard(page, server["cfg"])
    d.errors = errors

    def on_ws(ws: WebSocketRoute) -> None:
        d.ws = ws
    ctx.route_web_socket("**/ws", on_ws)
    page.goto(server["base"] + "/")
    wait_for_socket(d)
    return ctx, d


def server_made_frame(d: Dashboard) -> dict[str, Any]:
    """Кадр, у якому все, що сервер присилає українською, справжнє: моделі дронів з каталогу, назви зон, калібрування."""
    from dronewatch.service.catalog import DRONES
    geran, lancet = DRONES["geran-2"], DRONES["lancet-3"]
    dive = track(7, "CRITICAL", "enemy", model="geran-2", model_name=geran["name"], country=geran["country"],
                 drone_kind=geran["kind"], diving=True, vz=-12.0, ttg=5.0, forecast=[{"t": 5, "x": 1, "y": 1, "r": 9}] * 3)
    unknown = track(8, "WARNING", "unknown", model=None, model_name=None, country=None, drone_kind=None, identified_by=None,
                    alt_known=False, identity_conflict=False)
    sensors = [{"id": s["id"], "label": s["label"], "state": "LOST" if s["kind"] == "radar" else "OK", "age_s": 9.0}
               for s in d.cfg["sensors"]]
    lost = [{"id": 3, "age": 4.0, "reason": "dive", "x": 0, "y": 0, "z": 10, "vx": 1, "vy": 1, "model_name": lancet["name"],
             "side": "enemy", "level": "WARNING", "err": 5, "search": {"fx": 10, "fy": 10, "r": 20}}]
    alerts = [alert(1, 7, zone="Критична зона radar1", model_name=geran["name"], side="enemy"),
              alert(2, 8, level="WARNING", zone="Буферна зона", status="confirmed", reviewed_by="operator", reviewed_at=1795352400.0,
                    model=None, model_name=None)]
    frame = d.state([dive, unknown], alerts, sensors, lost=lost, terrain_error="датчик rf1 поза файлом рельєфу",
                    mqtt={"host": "broker", "tls": False, "connected": True, "idle_s": 30})
    frame["calibration"] = {"done": True, "note": "еталонний політ + компенсація затримок"}
    frame["stats"] |= {"events_unauthorized": 3, "events_dropped": 5, "tracks_capped": 1}
    return frame


@pytest.mark.parametrize(("locale", "lang", "expected"), [
    ("en-US", "en", ["connected", "THREAT", "HOSTILE", "Critical zone radar1", "Geran-2", "Terrain is NOT applied: sensor rf1 is outside",
                     "Contact lost", "reference flight", "probably crashed"]),
    ("fr-FR", "fr", ["connecté", "MENACE", "HOSTILE", "Zone critique radar1", "Geran-2", "Relief NON pris en compte : le capteur rf1",
                     "Contact perdu", "vol de référence", "probablement tombée"]),
])
def test_nothing_in_ukrainian_is_left_on_screen_in_english_and_french(server, browser, locale, lang, expected):
    ctx, d = open_in(server, browser, locale)
    page = d.page
    frame = server_made_frame(d)
    d.push(d.state())
    frame["stats"]["bearings_truncated"] = 7
    d.push(frame)
    expected_badge = ("Overload, dropped: events: 5, tracks: 1, bearings: 7" if lang == "en"
                      else "Surcharge, rejets : événements : 5, pistes : 1, relèvements : 7")
    expect(page.locator("#overload")).to_have_text(expected_badge)
    expect(page.locator("#alerts .alert").first).to_be_visible()
    page.locator("#legend-toggle").click()
    tab(page, "sensors")
    page.locator("#sensors .sensor").first.click()   # розгортає опис датчика
    page.evaluate("document.querySelectorAll('details').forEach(el => el.open = true)")
    tab(page, "tracks")
    page.locator("#tbody tr").first.click()   # досьє цілі
    expect(page.locator(".dossier .ttl")).to_be_visible()
    d.push(frame)
    page.wait_for_timeout(700)
    assert page.evaluate("document.documentElement.lang") == lang
    body = page.evaluate("document.body.textContent + ' ' + [...document.querySelectorAll('[title]')].map(e => e.title).join(' ')")
    assert [e for e in expected if e.lower() not in body.lower()] == []
    assert page.evaluate(ALL_TEXT) == []
    ctx.close()
    assert not d.errors, "\n".join(d.errors)


@pytest.mark.parametrize("locale", ["en-US", "fr-FR"])
def test_the_real_demo_with_the_sensor_editor_open_has_no_ukrainian(server, browser, locale):
    """Справжній сервер і симуляція: палітра, реальні моделі радарів з їхніми поясненнями, каталог, покриття."""
    ctx = browser.new_context(locale=locale, reduced_motion="reduce", viewport={"width": 1400, "height": 900})
    page = ctx.new_page()
    errors = watch_errors(page)
    assert sign_in(page, server["base"], "admin") == 200
    page.goto(server["base"] + "/")
    expect(page.locator("#tbody tr").first).to_be_visible(timeout=30_000)
    page.locator("#cov-toggle").click()
    page.locator("#legend-toggle").click()
    expect(page.locator("#cov-stats div").first).to_be_visible(timeout=30_000)
    assert page.evaluate(ALL_TEXT) == []
    page.locator("#cov-floor").check()
    page.locator("#cov-trees").check()
    page.wait_for_timeout(1000)
    assert page.evaluate(ALL_TEXT) == []
    page.locator("#legend-toggle").click()
    tab(page, "sensors")
    page.locator("#edit-sensors").click()
    real = page.locator("#palette button[data-tool].real")
    assert real.count() >= 4
    for i in range(real.count()):
        real.nth(i).click()   # підказка під палітрою: опис і дані виробника
        assert page.evaluate(ALL_TEXT) == []
    page.evaluate("document.querySelectorAll('details').forEach(el => el.open = true)")
    page.wait_for_timeout(1000)
    assert page.evaluate(ALL_TEXT) == []
    page.locator("#edit-sensors").click()
    ctx.close()
    assert not errors, "\n".join(errors)


@pytest.mark.parametrize(("locale", "lang"), [("fr-CA", "fr"), ("uk-UA", "uk"), ("de-DE", "en"), ("en-GB", "en")])
def test_first_visit_follows_the_browser_language(server, browser, locale, lang):
    ctx, d = open_in(server, browser, locale)
    assert d.page.evaluate("document.documentElement.lang") == lang
    expect(d.page.locator("#lang")).to_have_value(lang)
    ctx.close()


def test_the_switcher_is_remembered_and_reaches_the_detached_window(server, browser):
    ctx, d = open_in(server, browser, "en-US")
    page = d.page
    expect(page.locator("#conn")).to_have_text("connected")
    panel = ctx.new_page()
    panel.goto(server["base"] + "/panel/alerts")
    expect(panel.locator("h2.hd-alerts")).to_contain_text("Alerts")
    page.locator("#lang").select_option("fr")
    expect(page.locator("#conn")).to_have_text("connecté")
    expect(panel.locator("h2.hd-alerts")).to_contain_text("Alertes")   # відкріплене вікно переходить на ту саму мову
    page.reload()
    expect(page.locator("#conn")).to_have_text("connecté")
    page.locator("#lang").select_option("uk")
    expect(page.locator("#conn")).to_have_text("на звʼязку")
    ctx.close()


def test_login_page_speaks_the_chosen_language(server, browser):
    ctx = browser.new_context(locale="fr-FR")
    page = ctx.new_page()
    page.goto(server["base"] + "/login")
    expect(page.locator("#submit")).to_have_text("Se connecter")
    assert page.evaluate(ALL_TEXT) == []
    page.locator("input[name=username]").fill("nobody")
    page.locator("input[name=password]").fill("wrong-password-123")
    page.locator("#submit").click()
    expect(page.locator("#err")).to_have_text("Identifiant ou mot de passe incorrect")
    page.locator("#lang").select_option("en")
    expect(page.locator("#submit")).to_have_text("Sign in")
    ctx.close()


def test_zone_names_and_layout_errors_made_by_the_server_are_translated(server, browser):
    """Шаблони звіряються зі справжніми текстами сервера: зміниться формулювання там, і тест це побачить."""
    from dronewatch.fusion.sim import make_sensor
    from dronewatch.service import layout
    texts = [z.name for z in layout.derive_zones([make_sensor("radar-mid", "R1", 0, 0)])]
    texts += [z.name for z in layout.derive_zones([make_sensor("rf", "RF1", 0, 0)])]
    for bad in [{"sensors": []}, {"sensors": [{"id": "a", "type": "tank", "x": 0, "y": 0}]},
                {"sensors": [{"id": "a", "type": "radar-mid", "x": 0, "y": 0}] * 2}]:
        try:
            layout.Layout(**bad)
        except ValueError as e:
            texts.append(e.errors()[0]["msg"].removeprefix("Value error, "))
    assert len(texts) == 7   # 4 назви зон і 3 відмови
    ctx, d = open_in(server, browser, "en-US")
    out = d.page.evaluate("""async texts => { const m = await import("/static/app/i18n.js"); return texts.map(m.serverText); }""", texts)
    assert [o for o in out if any("Ѐ" <= ch <= "ӿ" for ch in o)] == [], out
    assert out[:3] == ["Buffer zone R1", "Critical zone R1", "Buffer zone"]
    keep = d.page.evaluate("""async () => (await import("/static/app/i18n.js")).serverText("Склад номер 3")""")
    assert keep == "Склад номер 3"   # власну назву зони з конфігу не чіпаємо
    ctx.close()


# ---------- історія AI-чату, підказки ----------
def ask_ai_in(page: Any, question: str) -> None:
    tab(page, "ai")
    page.locator("#ai-q-input").fill(question)
    page.locator("#ai-form button").click()


def test_ai_chat_survives_a_language_switch_and_is_forgotten_on_sign_out(server, browser):
    ctx, d = open_in(server, browser, "fr-FR")
    page = d.page
    page.route("**/api/ai/ask", lambda route: route.fulfill(json={"answer": "<img src=x onerror=alert(1)> **neuf**",
                                                                   "tool_calls": [{"name": "get_state", "args": {}}]}))
    ask_ai_in(page, "<b>question</b>")
    expect(page.locator("#ai-log .ai-a")).to_contain_text("neuf")
    expect(page.locator("#ai-log .tool-chip")).to_have_text("get_state")
    page.locator("#lang").select_option("en")
    expect(page.locator("#conn")).to_have_text("connected")
    tab(page, "ai")
    expect(page.locator("#ai-log .ai-q")).to_have_text("<b>question</b>")   # лише текст, не розмітка, і після відновлення теж
    expect(page.locator("#ai-log .ai-a strong")).to_have_text("neuf")
    assert page.locator("#ai-log img").count() == 0
    expect(page.locator("#ai-log .tool-chip")).to_have_text("get_state")
    page.reload()
    tab(page, "ai")
    expect(page.locator("#ai-log .ai-q")).to_have_count(1)
    page.locator("#logout").click()
    page.wait_for_url("**/login")
    assert page.evaluate("sessionStorage.getItem('dw-ai-chat')") is None
    ctx.close()


def test_ai_chat_of_another_user_is_never_shown_and_the_login_page_clears_it(server, browser):
    ctx, d = open_in(server, browser, "en-US")
    page = d.page
    stored = json.dumps({"user": "somebody-else", "items": [{"q": "secret question", "a": "secret answer", "tools": []}]})
    page.evaluate("v => sessionStorage.setItem('dw-ai-chat', v)", stored)
    page.reload()
    tab(page, "ai")
    expect(page.locator("#ai-log")).not_to_contain_text("secret")
    page.evaluate("v => sessionStorage.setItem('dw-ai-chat', v)", stored)
    ctx.clear_cookies()   # сесія скінчилась (увійденому сервер форму входу не показує, а веде на дашборд)
    page.goto(server["base"] + "/login")
    page.wait_for_function("sessionStorage.getItem('dw-ai-chat') === null")
    ctx.close()


def test_the_ai_panel_warns_that_answers_need_checking(dash):
    tab(dash.page, "ai")
    expect(dash.page.locator("#ai-caveat")).to_contain_text("звіряйте з картою")


@pytest.mark.parametrize(("role", "expected", "absent"), [("viewer", "роль admin", "бойовому режимі"), ("operator", "роль admin", "бойовому режимі")])
def test_the_catalog_says_why_placement_is_locked_in_the_demo(dash_as, role, expected, absent):
    d = dash_as(role)
    tab(d.page, "sensors")
    d.page.locator("#catalog summary").first.click()
    expect(d.page.locator("#catalog-body")).to_contain_text(expected)
    expect(d.page.locator("#catalog-body")).not_to_contain_text(absent)


@pytest.mark.parametrize(("locale", "text"), [("uk-UA", "Ціль #9: зникла без видимої причини"),
                                              ("en-US", "Target #9: vanished for no apparent reason")])
def test_the_lost_target_message_does_not_repeat_itself(server, browser, locale, text):
    ctx, d = open_in(server, browser, locale)
    d.push(d.state())
    lost = {"id": 9, "age": 1.0, "reason": "unknown", "x": 0, "y": 0, "z": 10, "vx": 1, "vy": 1, "model_name": None,
            "side": "unknown", "level": "WARNING", "err": 5, "search": {"fx": 1, "fy": 1, "r": 20}}
    d.push(d.state(lost=[lost]))
    expect(d.page.locator("#toast .toast").first).to_have_text(text)
    ctx.close()


@pytest.mark.parametrize("height", [900, 640])   # другий: низький екран, де панелі тісно
def test_the_ai_panel_parts_do_not_overlap(dash, height):
    """Напис «перевіряйте відповіді» зайняв рядок сітки, призначений для чату, і наклався на запитання."""
    page = dash.page
    page.set_viewport_size({"width": 1400, "height": height})
    page.route("**/api/ai/ask", lambda route: route.fulfill(json={"answer": "\n".join(f"рядок {i}" for i in range(40)), "tool_calls": []}))
    ask_ai_in(page, "що в зоні?")
    expect(page.locator("#ai-log .ai-a")).to_contain_text("рядок 39")
    page.evaluate("document.getElementById('ai-log').scrollTop = 0")
    box = {name: page.locator(sel).bounding_box() for name, sel in
           [("title", "#ai-box h2"), ("caveat", "#ai-caveat"), ("log", "#ai-log"), ("form", "#ai-form"), ("panel", "#ai-box")]}
    order = ["title", "caveat", "log", "form"]
    for upper, lower in itertools.pairwise(order):
        assert box[upper]["y"] + box[upper]["height"] <= box[lower]["y"] + 1, (upper, "накладається на", lower, box)
    assert box["log"]["height"] >= 60, box   # чату лишається місце, щоб читати
    assert box["form"]["y"] + box["form"]["height"] <= box["panel"]["y"] + box["panel"]["height"] + 1, box


# ---------- спливні тривоги не закривають досьє; мова вкладки AI; час відповіді AI ----------
def test_rf_change_and_loss_keep_the_critical_alert(dash):
    alarms = [alert(1, 1)]
    dash.push(dash.state(tracks=[track(1, level="CRITICAL")], alerts=alarms))
    dash.page.locator("#tbody tr").first.click()
    card = dash.page.locator(".dossier")
    expect(card).not_to_contain_text("Остання зміна RF-моделі")
    change = {"previous": "dji-mini-4", "current": "geran-2", "previous_name": "DJI Mini 4 Pro",
              "current_name": "Герань-2 (Shahed-136)"}
    for stale in (False, True):
        target = track(1, level="CRITICAL", rf_change=change, rf_stale=stale)
        dash.push(dash.state(tracks=[target], alerts=alarms))
        expect(card).to_contain_text("DJI Mini 4 Pro → Герань-2 (Shahed-136)")
        expect(dash.page.locator("#alerts .alert.CRITICAL")).to_have_count(1)
    expect(card).to_contain_text("Немає свіжої RF-ідентифікації")
    change["current"] = "conflict"
    dash.push(dash.state(tracks=[track(1, rf_change=change)], alerts=alarms))
    expect(card).to_contain_text("конфлікт датчиків")
    expect(card).not_to_contain_text("Немає свіжої RF-ідентифікації")


def test_radar_only_keeps_critical_alert_when_live_evidence_changes(dash):
    unknown = {"model": None, "model_name": None}
    target = track(1, kinds=["radar"], identified_by=None, **unknown)
    dash.push(dash.state(tracks=[target]))
    dash.page.locator("#tbody tr").first.click()
    card = dash.page.locator(".dossier")
    expect(card).to_contain_text("лише радар")
    alarms = [alert(1, 1, sensors=["radar"], **unknown)]
    dash.push(dash.state(tracks=[target], alerts=alarms))
    critical = dash.page.locator("#alerts .alert.CRITICAL")
    expect(critical).to_contain_text("лише радар")
    expect(dash.page.locator("#toast .toast")).to_be_visible()
    dash.push(dash.state(tracks=[track(1, kinds=["radar", "acoustic"], **unknown)], alerts=alarms))
    expect(card).to_contain_text("кілька типів датчиків")
    expect(card).not_to_contain_text("лише радар")
    expect(critical).to_contain_text("лише радар")
    dash.push(dash.state(tracks=[track(1, kinds=["radar"])], alerts=alarms))
    expect(card).to_contain_text("DJI Mini 4 Pro")
    expect(card).not_to_contain_text("лише радар")


def test_live_radar_hint_preserves_critical_alert(dash):
    alarms = [alert(1, 1)]
    hint = {"class": "bird", "sources": [{"sensor_id": "<b>r1</b>", "class": "bird"}], "conflict": True}
    dash.push(dash.state(tracks=[track(1, radar_hint=hint)], alerts=alarms))
    dash.page.locator("#tbody tr").first.click()
    card = dash.page.locator(".dossier")
    critical = dash.page.locator("#alerts .alert.CRITICAL")
    expect(card).to_contain_text("DJI Mini 4 Pro")
    expect(card).to_contain_text("<b>r1</b>")
    for box in (card, critical):
        expect(box).to_contain_text("можливо, птах")
        expect(box).to_contain_text("дані суперечливі")
    dash.push(dash.state(tracks=[track(1)], alerts=alarms))
    expect(critical).to_be_visible()
    for box in (card, critical):
        expect(box).not_to_contain_text("можливо, птах")


def test_bird_does_not_change_alarm_order_or_tones(dash):
    dash.page.evaluate("""() => {
        window.tones = [];
        const set = AudioParam.prototype.setValueAtTime;
        AudioParam.prototype.setValueAtTime = function(value, time) {
            if (value > 1) window.tones.push(value);
            return set.call(this, value, time);
        };
    }""")
    dash.push(dash.state(tracks=[track(1)]))
    dash.page.locator("#tbody tr").first.click()
    dash.page.wait_for_function("performance.now() > 1100")
    hint = {"class": "bird", "sources": [{"sensor_id": "r", "class": "bird"}], "conflict": True}
    alarms = [alert(1, 1), alert(2, 2, level="WARNING")]
    dash.push(dash.state(tracks=[track(1, "CRITICAL", "enemy", radar_hint=hint)], alerts=alarms))
    cards = dash.page.locator("#alerts .alert")
    expect(cards.first).to_contain_text("можливо, птах")
    assert dash.page.evaluate("window.tones") == [880, 660, 880, 660]
    for current in (hint, None):
        dash.push(dash.state(tracks=[track(1, "CRITICAL", "enemy", radar_hint=current)], alerts=alarms))
        if current is None:
            expect(cards.first).not_to_contain_text("можливо, птах")
        assert cards.evaluate_all("els => els.map(el => el.dataset.track)") == ["1", "2"]
    assert dash.page.evaluate("window.tones") == [880, 660, 880, 660]


def overlap(a: dict[str, float], b: dict[str, float]) -> bool:
    return (a["x"] < b["x"] + b["width"] and b["x"] < a["x"] + a["width"]
            and a["y"] < b["y"] + b["height"] and b["y"] < a["y"] + a["height"])


@pytest.mark.parametrize("east", [-300.0, 0.0, 200.0, 350.0])
def test_toasts_never_cover_the_open_target_card(dash, east):
    dash.push(dash.state(tracks=[track(1, x=0.0, y=0.0)]))
    dash.page.locator("#tbody tr").first.click()
    card = dash.page.locator(".dossier .maplibregl-popup-content")
    expect(card).to_be_visible()
    dash.page.wait_for_timeout(700)   # карта могла зсунутись, щоб картка вмістилась
    moved = [track(1, x=east, y=0.0)]   # ціль летить далі: картка їде за нею по карті
    dash.push(dash.state(tracks=moved))
    dash.push(dash.state(tracks=moved, alerts=[alert(60, 1), alert(61, 2, level="WARNING")]))
    toasts = dash.page.locator("#toast .toast")
    expect(toasts).to_have_count(2)
    box, area = card.bounding_box(), dash.page.locator("#mapwrap").bounding_box()
    for i in range(2):
        t = toasts.nth(i).bounding_box()
        assert not overlap(t, box), (t, box)
        assert t["x"] >= area["x"] and t["x"] + t["width"] <= area["x"] + area["width"], (t, area)


@pytest.mark.parametrize(("locale", "label"), [("en-GB", "AI"), ("fr-FR", "IA"), ("uk-UA", "ШІ")])
def test_ai_tab_is_named_in_the_dashboard_language(server, browser, locale, label):
    ctx, d = open_in(server, browser, locale)
    expect(d.page.locator("#tab-ai")).to_have_text(label)
    ctx.close()


def test_ai_answer_says_when_its_data_was_read_and_keeps_that_time_after_reload(dash):
    dash.page.route("**/api/ai/ask", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps({"answer": "тихо", "tool_calls": []})))
    tab(dash.page, "ai")
    dash.page.clock.set_fixed_time(1795352400)   # Python-API бере секунди
    expected = "стан на " + dash.page.evaluate("new Date(1795352400000).toLocaleTimeString('uk-UA')")
    dash.page.locator("#ai-q-input").fill("стан?")
    dash.page.locator("#ai-form button").click()
    expect(dash.page.locator("#ai-log .ai-a .ai-time")).to_have_text(expected)
    dash.page.clock.set_fixed_time(1795359600)   # минуло дві години: стара відповідь не «молодшає»
    dash.page.reload()
    tab(dash.page, "ai")
    expect(dash.page.locator("#ai-log .ai-a .ai-time")).to_have_text(expected)


def open_card(dash: Dashboard, **kw: Any) -> Any:
    dash.push(dash.state(tracks=[track(1, **kw)]))
    dash.page.locator("#tbody tr").first.click()
    card = dash.page.locator(".dossier .maplibregl-popup-content")
    expect(card).to_be_visible()
    return card


@pytest.mark.parametrize(("zone", "near_edge", "text", "warns"), [
    ("Критична зона radar1", False, "Прогноз падіння: Критична зона radar1 (±40 м)", False),
    (None, False, "Прогноз падіння: поза зонами (±40 м)", False),
    ("Буферна зона radar1", True, "Прогноз падіння: Буферна зона radar1 (±40 м)", True),
])
def test_card_of_a_diving_target_names_the_impact_zone(dash, zone, near_edge, text, warns):
    card = open_card(dash, diving=True, vz=-8.0, ttg=7.5, impact={"x": 20.0, "y": 50.0, "r": 40.0, "zone": zone, "near_edge": near_edge})
    where = card.locator(".dive .impact")
    expect(where).to_contain_text(text)
    expect(card).to_contain_text("до землі ~7.5 с")
    if warns:
        expect(where).to_contain_text("поруч межа зони: зона непевна")
    else:
        expect(where).not_to_contain_text("межа зони")


def test_gentle_descent_does_not_announce_time_to_ground(dash):
    card = open_card(dash, diving=False, vz=-1.3, ttg=44.1, impact=None)
    expect(card).to_contain_text("-1.3 м/с")
    expect(card).not_to_contain_text("до землі")


def test_untrusted_zone_name_in_the_impact_line_is_escaped(dash):
    evil = '<img src=x onerror="window.__pwned=1">'
    card = open_card(dash, diving=True, vz=-8.0, ttg=7.5, impact={"x": 20.0, "y": 50.0, "r": 40.0, "zone": evil, "near_edge": False})
    expect(card.locator(".dive .impact")).to_contain_text(evil)
    assert card.locator("img").count() == 0
    assert dash.page.evaluate("window.__pwned") is None


def sensor_frame(**states: str) -> list[dict[str, Any]]:
    """sensor_frame(rf1="OK", radar1="LOST"): стан датчиків у кадрі; вид датчика впливає з імені."""
    kind = {"radar1": "radar", "rf1": "rf", "ac1": "acoustic"}
    return [{"id": sid, "label": kind[sid], "state": st, "age_s": 1.0} for sid, st in states.items()]


def test_layout_without_any_radar_keeps_a_warning_on_screen(dash):
    banner = dash.page.locator("#noradar")
    dash.push(dash.state(sensors=sensor_frame(radar1="OK", rf1="OK")))
    expect(banner).to_be_hidden()
    dash.push(dash.state(sensors=sensor_frame(rf1="OK", ac1="OK")))
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("У розстановці немає радара")
    expect(banner).to_contain_text("можливі хибні й пропущені треки")
    expect(dash.page.locator("#degraded")).to_be_hidden()   # усі датчики на звʼязку: це не відмова
    dash.push(dash.state(sensors=sensor_frame(rf1="OK", ac1="LOST")))
    expect(banner).to_be_visible()                          # відмова пеленгового датчика попередження не прибирає
    expect(dash.page.locator("#degraded")).to_be_visible()
    dash.push(dash.state(sensors=sensor_frame(radar1="OK", rf1="OK")))
    expect(banner).to_be_hidden()


def test_a_lost_radar_uses_the_failure_banner_not_the_no_radar_one(dash):
    dash.push(dash.state(sensors=sensor_frame(radar1="LOST", rf1="OK")))
    expect(dash.page.locator("#degraded")).to_contain_text("без радара")
    expect(dash.page.locator("#noradar")).to_be_hidden()


# ---------- звук і застиглий екран ----------
CRITICAL_TONES, DIVE_TONES, SOFT_TONE = [880, 660, 880, 660], [1400, 1150, 950, 780], [620]


def listen(dash: Dashboard) -> Any:
    """Дозволяє звук справжнім кліком і повертає функцію: які тони пролунали від минулого виклику."""
    dash.page.evaluate("""() => {
        window.tones = [];
        const set = AudioParam.prototype.setValueAtTime;
        AudioParam.prototype.setValueAtTime = function(value, time) {
            if (value > 1) window.tones.push(value);
            return set.call(this, value, time);
        };
    }""")
    dash.push(dash.state(tracks=[track(99)]))   # перший кадр завжди мовчить
    dash.page.locator("#tbody tr").first.click()
    expect(dash.page.locator("#sound")).to_contain_text("увімк")

    clock = itertools.count(1000)

    def tones(*frames: dict[str, Any]) -> list[float]:
        dash.page.wait_for_timeout(1100)   # сигнали йдуть не частіше одного за секунду
        dash.page.evaluate("window.tones = []")
        for frame in frames:
            shown = next(clock)
            dash.push({**frame, "t": float(shown)})
        expect(dash.page.locator("#s-t")).to_have_text(str(shown))   # останній кадр уже показано, отже й озвучено
        return list(dash.page.evaluate("window.tones"))
    return tones


def test_an_unidentified_target_sounds_in_the_critical_zone_but_not_in_the_buffer(dash):
    tones = listen(dash)
    buffer, critical = alert(1, 5, "WARNING"), alert(2, 5)
    assert tones(dash.state([track(5, "WARNING")], [buffer])) == []
    assert tones(dash.state([track(5, "CRITICAL")], [critical, buffer])) == CRITICAL_TONES
    assert tones(dash.state([track(5, "CRITICAL")], [critical, buffer])) == [], "та сама тривога звучить один раз"
    assert tones(dash.state([track(5, "CRITICAL", diving=True)], [critical, buffer])) == DIVE_TONES


def test_a_friendly_target_makes_no_sound(dash):
    tones = listen(dash)
    assert tones(dash.state([track(6, "CRITICAL", "friend", diving=True)], [alert(3, 6, side="friend")])) == []


@pytest.mark.parametrize("side", ["enemy", "unknown"])
def test_a_repeated_critical_alert_sounds_again(dash, side):
    tones = listen(dash)
    first, again = alert(4, 7, side=side), alert(5, 7, side=side)
    assert tones(dash.state([track(7, "CRITICAL", side)], [first])) == CRITICAL_TONES
    assert tones(dash.state([track(7, "NONE", side)], [first])) == []
    assert tones(dash.state([track(7, "CRITICAL", side)], [again, first])) == CRITICAL_TONES


def test_an_enemy_heard_before_its_alert_is_not_announced_twice(dash):
    tones = listen(dash)
    assert tones(dash.state([track(8, "CRITICAL", "enemy")])) == CRITICAL_TONES
    assert tones(dash.state([track(8, "CRITICAL", "enemy")], [alert(6, 8, side="enemy")])) == []


def test_an_alarm_right_after_another_one_is_delayed_not_lost(dash):
    tones = listen(dash)
    enemy, critical = track(9, "WARNING", "enemy"), alert(7, 10)
    frame = dash.state([enemy, track(10, "CRITICAL")], [critical])
    assert tones(dash.state([enemy]), frame) == SOFT_TONE, "ще триває секунда після попереднього сигналу"
    dash.page.wait_for_timeout(1100)   # нових кадрів немає: сигнал не має від них залежати
    assert dash.page.evaluate("window.tones") == SOFT_TONE + CRITICAL_TONES
    assert tones(frame) == [], "відкладений сигнал звучить один раз"


def test_a_delayed_critical_is_heard_even_if_the_screen_freezes(dash_as):
    dash = dash_as("operator", watch=True)
    tones = listen(dash)
    enemy = track(9, "WARNING", "enemy")
    assert tones(dash.state([enemy]), dash.state([enemy, track(10, "CRITICAL")], [alert(7, 10)])) == SOFT_TONE
    expect(dash.page.locator("#stale")).to_be_visible(timeout=6_000)
    dash.page.wait_for_timeout(1100)
    assert dash.page.evaluate("window.tones") == SOFT_TONE + CRITICAL_TONES + SOFT_TONE   # остання: дані застигли


def test_a_friendly_alert_sounds_once_the_target_stops_being_friendly(dash):
    tones, old = listen(dash), alert(8, 11, side="friend")
    assert tones(dash.state([track(11, "CRITICAL", "friend")], [old])) == []
    assert tones(dash.state([track(11, "CRITICAL", "unknown")], [old])) == CRITICAL_TONES


def test_a_frozen_screen_says_so_and_recovers_with_the_next_frame(dash_as):
    dash = dash_as("operator", watch=True)
    page, banner = dash.page, dash.page.locator("#stale")
    dash.push(dash.state([track(1)]))
    expect(page.locator("#tbody tr")).to_have_count(1)
    first = dash.ws
    expect(banner).to_be_visible(timeout=6_000)   # зʼєднання відкрите, але кадрів немає
    expect(page.locator("#conn")).to_contain_text("даних немає")
    expect(page.locator("#conn")).to_have_class("chip off")
    deadline = time.time() + 12
    while dash.ws is first and time.time() < deadline:
        page.wait_for_timeout(200)
    assert dash.ws is not first, "зʼєднання, що мовчить, має бути замінене новим"
    dash.push(dash.state([track(1), track(2)]))
    expect(banner).to_be_hidden()
    expect(page.locator("#conn")).to_have_text("на звʼязку")
    expect(page.locator("#tbody tr")).to_have_count(2)
    assert not dash.errors, "\n".join(dash.errors)


def test_a_detached_panel_also_shows_the_frozen_banner(dash_as):
    dash = dash_as("operator", watch=True)
    panel = open_panel(dash, "alerts")
    expect(panel.page.locator("#stale")).to_be_visible(timeout=6_000)


def test_the_page_starts_by_itself_when_the_service_comes_up_later(server, browser):
    ctx = browser.new_context(locale=UK)
    page = ctx.new_page()
    assert sign_in(page, server["base"], "operator") == 200
    down = [True]
    page.route("**/api/config", lambda r: r.fulfill(status=503, json={"detail": "недоступно"}) if down[0] else r.continue_())
    page.goto(server["base"] + "/")
    expect(page.locator("#stale")).to_be_visible(timeout=6_000)
    down[0] = False
    expect(page.locator("#conn")).to_have_text("на звʼязку", timeout=10_000)
    expect(page.locator("#stale")).to_be_hidden(timeout=10_000)
    ctx.close()


# ---------- нерозглянуті CRITICAL ----------
def test_undecided_critical_comes_first_and_hidden_ones_are_counted(dash):
    dash.push(dash.state(alerts=[alert(9, 9, level="WARNING"), alert(8, 8, status="dismissed", reviewed_by="op", reviewed_at=1.0),
                                 alert(3, 3, quiet=True)], alerts_hidden=12))
    cards = dash.page.locator("#alerts .alert")
    expect(cards).to_have_count(3)
    expect(cards.nth(0)).to_contain_text("#3")
    expect(cards.nth(1)).to_contain_text("#9")
    expect(dash.page.locator("#alerts-new")).to_have_text("· без рішення: 2 · ще 12 старіших загроз не вмістилось")


def test_old_alerts_return_without_toast_and_sound(dash):
    tones = listen(dash)
    old = [alert(5, 5, quiet=True), alert(4, 4, restored=True)]
    assert tones(dash.state(alerts=old)) == []
    expect(dash.page.locator("#alerts .alert")).to_have_count(2)
    expect(dash.page.locator("#toast .toast")).to_have_count(0)
    assert tones(dash.state(alerts=[alert(6, 6), *old])) == CRITICAL_TONES   # а нова звучить
    expect(dash.page.locator("#toast .toast")).to_have_count(1)


def test_restored_alert_is_not_tied_to_a_live_track_with_the_same_number(dash):
    dash.push(dash.state(tracks=[track(4, "CRITICAL", "enemy")], alerts=[alert(4, 4, restored=True, model=None, model_name=None)]))
    card = dash.page.locator("#alerts .alert")
    expect(card).to_have_count(1)
    expect(card.locator(".tag")).to_have_count(0)
    card.click(position={"x": 5, "y": 5})
    expect(dash.page.locator(".toast")).to_have_count(1)   # «цілі вже немає», а не чужий дрон
    expect(dash.page.locator("#tbody tr.sel")).to_have_count(0)


def test_old_alert_shows_its_date(dash):
    now = time.time()
    dash.push(dash.state(alerts=[alert(2, 2, ts=now), alert(1, 1, ts=now - 86400)]))
    today = dash.page.evaluate("ts => new Date(ts * 1000).toLocaleDateString('uk-UA')", now)
    yesterday = dash.page.evaluate("ts => new Date(ts * 1000).toLocaleDateString('uk-UA')", now - 86400)
    expect(dash.page.locator("#alerts .alert", has_text="#1")).to_contain_text(yesterday)
    expect(dash.page.locator("#alerts .alert", has_text="#2")).not_to_contain_text(today)
