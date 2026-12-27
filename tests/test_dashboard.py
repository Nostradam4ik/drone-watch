"""Автентифікація дашборда: паролі, сесії, ліміт спроб, cookie, CSRF/Origin, WebSocket. Запуск: python test_dashboard.py (або pytest)."""
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
from dronewatch.service import dashboard_auth as da
from dronewatch.service.dashboard_auth import LoginLimiter, SessionStore, UserEntry, Users, has_role

PASSWORD = "Correct-Horse-Battery-42"
# хеш із параметрами, які видає keygen
FAST = da.hash_password(PASSWORD)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# ---------- паролі ----------
def test_password_hash_roundtrip_and_format():
    assert FAST.startswith("scrypt$16384$8$5$") and FAST.count("$") == 5
    assert da.verify_password(PASSWORD, FAST)
    assert not da.verify_password(PASSWORD + "x", FAST) and not da.verify_password("", FAST)
    assert da.verify_password("пароль-з-юнікодом-ЇєІ", da.hash_password("пароль-з-юнікодом-ЇєІ"))
    assert da.hash_password(PASSWORD) != da.hash_password(PASSWORD), "сіль має бути випадковою"
    assert PASSWORD not in FAST


def test_hash_parsing_rejects_garbage_and_resource_bombs():
    good = da.parse_hash(FAST)
    assert (good.n, good.r, good.p) == (16384, 8, 5) and len(good.salt) == 16 and len(good.digest) == 32
    for bad in ("", "plain", "scrypt$1$2", "bcrypt$16384$8$1$AAAAAAAAAAA=$AAAAAAAAAAAAAAAAAAAAAA==",
                "scrypt$16384$8$1$!!!$AAAA", "scrypt$abc$8$1$AAAAAAAAAAA=$AAAAAAAAAAAAAAAAAAAAAA==",
                "ЗАМІНІТЬ: dronewatch-keygen --dashboard-user operator"):
        try:
            da.parse_hash(bad)
        except ValueError:
            continue
        raise AssertionError(f"мало відхилити: {bad!r}")
    salt, digest = "AAAAAAAAAAA=", "AAAAAAAAAAAAAAAAAAAAAA=="
    for n, r, p in ((2**30, 8, 1), (16385, 8, 1), (16384, 99, 1), (16384, 8, 99), (1, 8, 1)):   # гігабайти памʼяті, не степінь 2, завеликі r/p
        try:
            da.parse_hash(f"scrypt${n}${r}${p}${salt}${digest}")
        except ValueError:
            continue
        raise AssertionError(f"параметри {(n, r, p)} мали бути відхилені")


def _count_scrypt_calls(monkeypatch) -> list[int]:
    "Підміняє дороге хешування лічильником викликів (результат лишається справжнім)."
    calls: list[int] = []
    original = da._scrypt

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(da, "_scrypt", counting)
    return calls


def test_overlong_password_is_rejected_before_hashing(monkeypatch):
    calls = _count_scrypt_calls(monkeypatch)
    assert da.verify_password("x" * (da.MAX_PASSWORD_LEN + 1), FAST) is False
    assert calls == [], "довгий пароль не має доходити до дорогого хешування"


def test_unknown_user_costs_the_same_as_known_one(monkeypatch):
    """Інакше за часом відповіді видно, які імена існують: хешуємо і для неіснуючого імені."""
    users = Users({"alice": UserEntry(FAST, "admin")})
    calls = _count_scrypt_calls(monkeypatch)
    assert users.authenticate("alice", PASSWORD) == "admin"
    known = len(calls)
    assert users.authenticate("alice", "wrong-password-123") is None
    assert users.authenticate("nobody", PASSWORD) is None, "навіть правильний пароль іншого користувача не годиться"
    assert len(calls) == known * 3, "кожна спроба, відома чи ні, має робити однакову дорогу перевірку"


def test_old_hash_still_works_and_is_reported_as_weak():
    """Хеші, видані до переходу на p=5, діють далі: оновлення сервісу нікого не замикає зовні."""
    old = da.hash_password(PASSWORD, params=(2**14, 8, 1))
    assert old.startswith("scrypt$16384$8$1$")
    users = Users({"old": UserEntry(old, "admin"), "new": UserEntry(FAST, "viewer")})
    assert users.authenticate("old", PASSWORD) == "admin" and users.authenticate("new", PASSWORD) == "viewer"
    assert users.authenticate("old", PASSWORD + "x") is None and users.authenticate("new", PASSWORD + "x") is None
    assert users.weak() == ["old"]


def test_owasp_parameter_sets_are_accepted_and_not_weak():
    for n, p in ((2**17, 1), (2**16, 2), (2**15, 3), (2**14, 5), (2**13, 10)):
        encoded = f"scrypt${n}$8${p}$AAAAAAAAAAA=$AAAAAAAAAAAAAAAAAAAAAA=="
        assert da.parse_hash(encoded).params == (n, 8, p)
        assert n * 8 * p >= da.SCRYPT_N * da.SCRYPT_R * da.SCRYPT_P


@pytest.mark.parametrize("kinds", [(1,), (5,), (1, 5)])
def test_every_name_costs_the_same_with_any_mix_of_hashes(monkeypatch, kinds):
    """Старий хеш дешевший за новий: без вирівнювання час відповіді видав би, які імена є і в кого старий хеш."""
    users = Users({f"u{p}": UserEntry(da.hash_password(PASSWORD, params=(2**14, 8, p)), "admin") for p in kinds})
    work: list[tuple[int, int, int]] = []
    original = da._scrypt

    def counting(password, *, n, r, p, salt, length):
        work.append((n, r, p))
        return original(password, n=n, r=r, p=p, salt=salt, length=length)
    monkeypatch.setattr(da, "_scrypt", counting)
    costs = []
    for name in (*(f"u{p}" for p in kinds), "nobody"):
        work.clear()
        assert users.authenticate(name, PASSWORD) == (None if name == "nobody" else "admin")
        costs.append(list(work))
    assert all(c == costs[0] for c in costs) and costs[0] == [(2**14, 8, p) for p in kinds]


def test_weak_hash_is_logged_at_startup(caplog):
    from dronewatch.service import app
    old = da.hash_password(PASSWORD, params=(2**14, 8, 1))
    for encoded, expected in ((old, True), (FAST, False)):
        caplog.clear()
        app.build_dashboard_access(_load(LIVE.format(
            dashboard=f'dashboard: {{users: [{{name: alice, password_hash: "{encoded}", role: admin}}]}}')))
        assert any("слабші хеші" in r.message and "alice" in r.message for r in caplog.records) is expected
        assert encoded not in caplog.text


# ---------- сесії й ліміт ----------
def test_session_lifecycle():
    clock = Clock()
    store = SessionStore(60, clock=clock)
    token = store.create("alice", "admin")
    assert store.get(token).user == "alice"
    assert all(token not in key for key in store._items), "сирий токен не має лежати на сервері, лише його хеш"
    clock.now += 59
    assert store.get(token) is not None
    clock.now += 2
    assert store.get(token) is None, "сесія має скінчитися через ttl"
    token2 = store.create("bob", "admin")
    assert store.revoke(token2) is True and store.get(token2) is None and store.revoke(token2) is False
    for junk in (None, "", "x" * 1000, "не-токен"):
        assert store.get(junk) is None and store.revoke(junk) is False
    assert store.create("a", "admin") != store.create("a", "admin"), "токени унікальні"


def test_session_store_is_bounded():
    clock = Clock()
    store = SessionStore(60, clock=clock, max_sessions=5)
    tokens = []
    for i in range(12):
        clock.now += 1
        tokens.append(store.create(f"u{i}", "admin"))
    assert len(store._items) <= 5
    assert store.get(tokens[-1]) is not None and store.get(tokens[0]) is None, "витісняється найстаріша"


def test_login_limiter():
    clock = Clock()
    lim = LoginLimiter(max_failures=3, window_s=100, clock=clock)
    assert [lim.attempt("ip1") for _ in range(3)] == [0, 0, 0], "перші max_failures спроб дозволені"
    assert 99 <= lim.attempt("ip1") <= 100 and lim.attempt("ip2") == 0, "ліміт на адресу, а не глобальний"
    clock.now += 60
    assert 39 <= lim.attempt("ip1") <= 40
    clock.now += 41
    assert lim.attempt("ip1") == 0, "після вікна можна знову"
    lim.reset("ip1")
    assert [lim.attempt("ip1") for _ in range(3)] == [0, 0, 0], "успішний вхід скидає лічильник"


def test_login_limiter_memory_is_bounded():
    clock = Clock()
    lim = LoginLimiter(max_failures=3, window_s=10, clock=clock, max_keys=50)
    for i in range(500):
        clock.now += 1
        lim.attempt(f"ip{i}")
    assert len(lim._attempts) <= 60, len(lim._attempts)


def test_login_limiter_refuses_new_keys_when_full_of_fresh_ones(caplog):
    """Усі ключі свіжі (розподілений перебір з багатьох адрес): стеля не обходиться, нових адрес не приймаємо (fail-closed)."""
    clock = Clock()
    lim = LoginLimiter(max_failures=3, window_s=10, clock=clock, max_keys=50)
    results = [lim.attempt(f"ip{i}") for i in range(200)]
    assert len(lim._attempts) <= 50, len(lim._attempts)
    assert results[:50] == [0.0] * 50
    assert all(r > 0 for r in results[50:]), "нова адреса при повній таблиці: відмова з підказкою, коли повторити"
    assert lim.attempt("ip0") == 0.0, "відомі адреси далі рахуються за звичайним правилом"
    assert len([r for r in caplog.records if "таблиця лімітера" in r.getMessage()]) == 1, "у лозі один ERROR на вікно, а не на кожну спробу"
    clock.now += 11
    assert lim.attempt("ip999") == 0.0, "вікно минуло: місце звільнилось"
    for i in range(200):   # таблиця знову забита: нове вікно, нове повідомлення
        lim.attempt(f"again{i}")
    assert len([r for r in caplog.records if "таблиця лімітера" in r.getMessage()]) == 2


def test_limiter_cannot_be_bypassed_by_a_parallel_burst():
    """Регрес із перевірки безпеки: «перевірити ліміт, потім записати невдачу» дозволяло залпу з 40 запитів пройти повністю."""
    import threading
    lim = LoginLimiter(max_failures=8, window_s=300)
    go, allowed, lock = threading.Barrier(40), [], threading.Lock()

    def worker():
        go.wait()
        if lim.attempt("1.2.3.4") == 0:
            with lock:
                allowed.append(1)
    threads = [threading.Thread(target=worker) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(allowed) == 8, f"дозволено {len(allowed)} замість 8"


# ---------- веб-шар ----------
def _client(base_url="http://testserver", *, auth=True, ttl=60, max_failures=8):
    try:
        from fastapi.testclient import TestClient

        import test_health
    except ImportError as e:
        pytest.skip(f"залежності відсутні: {e}")
    app = pytest.importorskip("dronewatch.service.app")
    rt = test_health._runtime()
    rt.db_path = _temp_incidents_db()   # інакше /api/incidents створить порожній incidents.db у робочій теці
    clock = Clock()
    from dronewatch.service.dashboard_web import DashboardAccess
    app.app.state.access = (DashboardAccess(Users({"alice": UserEntry(FAST, "admin")}), SessionStore(ttl, clock=clock),
                                          LoginLimiter(max_failures=max_failures, window_s=300, clock=clock))
                          if auth else DashboardAccess())
    return TestClient(app.app, base_url=base_url, follow_redirects=False), rt, clock


LOGIN = {"username": "alice", "password": PASSWORD}
_DB_DIR = tempfile.TemporaryDirectory()


def _temp_incidents_db() -> str:
    import sqlite3
    from contextlib import closing
    path = str(Path(_DB_DIR.name, "incidents.db"))
    with closing(sqlite3.connect(path)) as db:   # `with connect()` лише комітить і лишає файл відкритим (на Windows його тоді не видалити)
        db.execute("CREATE TABLE IF NOT EXISTS incidents (id INTEGER PRIMARY KEY, ts REAL)")
        db.commit()
    return path


def _login(client, **overrides):
    return client.post("/api/login", json={**LOGIN, **overrides})


def test_everything_is_closed_without_a_session():
    made = _client()
    c, rt, _ = made
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/login").status_code == 200 and 'data-i18n="login.submit"' in c.get("/login").text
    for path in ("/api/state", "/api/config", "/api/sensors", "/api/incidents", "/api/me"):
        r = c.get(path)
        assert r.status_code == 401, path
        assert "scrypt" not in r.text and "tracks" not in r.text
    health = c.get("/api/health")
    assert health.status_code == 200 and health.json() == {"ok": True}, "анонімний health: лише ok, без подробиць"
    from starlette.websockets import WebSocketDisconnect
    try:
        with c.websocket_connect("/ws"):
            raise AssertionError("WebSocket без входу не мав відкритися")
    except WebSocketDisconnect:
        pass
    assert not rt.clients, "відхилений WebSocket не має потрапити в список розсилки"


def test_login_session_logout_flow():
    made = _client()
    c, rt, _ = made
    wrong = _login(c, password="wrong-password-123")
    unknown = _login(c, username="nobody")
    assert wrong.status_code == unknown.status_code == 401 and wrong.json() == unknown.json(), "не розкриваємо, чи існує ім'я"
    assert "set-cookie" not in wrong.headers

    ok = _login(c)
    assert ok.status_code == 200 and ok.json() == {"user": "alice"}
    cookie = ok.headers["set-cookie"].lower()
    assert "dw_session=" in cookie and "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert "secure" not in cookie, "по відкритому HTTP cookie без Secure (інакше браузер її не збереже); під HTTPS див. окремий тест"
    assert PASSWORD not in ok.text and PASSWORD not in cookie

    assert c.get("/api/state").status_code == 200
    assert c.get("/api/me").json() == {"user": "alice", "role": "admin", "auth": True}
    assert c.get("/").status_code == 200 and "Drone Watch" in c.get("/").text
    assert c.get("/login").status_code == 303, "уже увійшли: форма входу не потрібна"
    full = c.get("/api/health").json()
    assert "scan" in full and "lost_sensors" in full, "після входу health повний"

    token = c.cookies.get("dw_session")
    with c.websocket_connect("/ws", headers={"cookie": f"dw_session={token}"}) as ws:
        ws.send_text("hi")
        assert len(rt.clients) == 1 and list(rt.clients.values()) == [token]

    out = c.post("/api/logout", json={})
    assert out.status_code == 200
    assert c.get("/api/state").status_code == 401, "після виходу сесія мертва"
    assert c.cookies.get("dw_session") is None


def test_cookie_is_secure_over_https():
    made = _client("https://testserver")
    c, _, _ = made
    assert "secure" in _login(c).headers["set-cookie"].lower()


def test_session_expires():
    made = _client(ttl=60)
    c, _, clock = made
    assert _login(c).status_code == 200 and c.get("/api/state").status_code == 200
    clock.now += 61
    assert c.get("/api/state").status_code == 401
    assert c.get("/").status_code == 303


def test_expired_session_closes_its_websocket():
    app = pytest.importorskip("dronewatch.service.app")
    _, rt, clock = _client(ttl=60)

    class FakeWs:
        def __init__(self):
            self.sent, self.closed = [], None

        async def send_json(self, payload):
            self.sent.append(payload)

        async def close(self, code=1000):
            self.closed = code

    token = app.app.state.access.sessions.create("alice", "admin")
    live, ghost = FakeWs(), FakeWs()
    rt.clients.update({live: token, ghost: "виданий-колись-токен"})
    asyncio.run(app.scan_step(app.app, rt))
    assert live.sent and live.closed is None, "чинна сесія отримує стан"
    assert not ghost.sent and ghost.closed == 1008 and ghost not in rt.clients, "недійсна сесія не отримує нічого й закривається"
    clock.now += 61
    asyncio.run(app.scan_step(app.app, rt))
    assert live.closed == 1008 and not rt.clients, "сесія скінчилась: WebSocket закрито"


def test_csrf_and_origin_protection():
    made = _client()
    c, rt, _ = made
    form = c.post("/api/login", data=LOGIN)   # так відправляє форма з чужого сайту
    assert form.status_code == 415 and not c.cookies
    assert c.post("/api/login", json=LOGIN, headers={"origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/login", content=json.dumps(LOGIN), headers={"content-type": "text/plain", "origin": "http://testserver"}).status_code == 415
    assert c.post("/api/login", json=LOGIN, headers={"origin": "http://testserver"}).status_code == 200, "свій Origin проходить"
    token = c.cookies.get("dw_session")
    assert c.post("/api/logout", json={}, headers={"origin": "https://evil.example"}).status_code == 403
    assert c.get("/api/state").status_code == 200, "чужий сайт не міг вилогінити"
    from starlette.websockets import WebSocketDisconnect
    try:   # чинна cookie, але підключення з чужого сайту
        with c.websocket_connect("/ws", headers={"cookie": f"dw_session={token}", "origin": "https://evil.example"}):
            raise AssertionError("WebSocket з чужим Origin не мав відкритися")
    except WebSocketDisconnect:
        pass
    assert not rt.clients
    assert _login(c, extra="поле").status_code == 422, "зайві поля в тілі входу відхиляються"


def test_brute_force_is_limited():
    made = _client(max_failures=5)
    c, _, clock = made
    for _ in range(5):
        assert _login(c, password="wrong-password-123").status_code == 401
    blocked = _login(c, password="wrong-password-123")
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    assert _login(c).status_code == 429, "навіть правильний пароль не годиться, поки діє блокування"
    clock.now += 301
    assert _login(c).status_code == 200


def test_parallel_login_burst_cannot_exceed_the_limit():
    """Через HTTP, із повільною перевіркою пароля (як scrypt): скільки запитів дійшло до перевірки пароля."""
    made = _client(max_failures=8)
    import threading
    import time as _time
    from concurrent.futures import ThreadPoolExecutor
    c, _, _ = made
    users, checked, lock = c.app.state.access.users, [], threading.Lock()
    original = users.authenticate

    def slow(name, password):
        with lock:
            checked.append(1)
        _time.sleep(0.05)
        return original(name, password)
    users.authenticate = slow
    barrier = threading.Barrier(30)

    def hit(i):
        barrier.wait()
        return c.post("/api/login", json={"username": "alice", "password": f"wrong-guess-{i}-xxxxx"}).status_code
    with ThreadPoolExecutor(30) as pool:
        codes = list(pool.map(hit, range(30)))
    assert len(checked) <= 8, f"до перевірки пароля дійшло {len(checked)} запитів, ліміт 8"
    assert codes.count(401) <= 8 and codes.count(429) >= 22, (codes.count(401), codes.count(429))


def test_responses_carry_security_headers():
    made = _client()
    c, _, _ = made
    for r in (c.get("/login"), c.get("/api/state"), c.get("/api/health"), _login(c)):
        assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert r.headers["referrer-policy"] == "no-referrer"


def _policy(response) -> dict[str, list[str]]:
    parts = [p.split() for p in response.headers["content-security-policy"].split(";") if p.strip()]
    return {p[0]: p[1:] for p in parts}


def test_content_security_policy_allows_nothing_inline_and_nothing_foreign():
    c, rt, _ = _client()
    rt.map_file, rt.map_online = None, False
    # сторінка, її код, воркер карти (для воркера діє політика ЙОГО відповіді, а не сторінки) і відповідь API
    for path in ("/login", "/static/app/main.js", "/static/vendor/maplibre-gl-csp-worker.js", "/api/health"):
        r = c.get(path)
        policy = _policy(r)
        for directive in ("default-src", "script-src", "style-src", "font-src", "connect-src", "worker-src", "form-action"):
            assert policy[directive] == ["'self'"], (path, directive)
        assert policy["img-src"] == ["'self'", "data:", "blob:"], path
        for directive in ("object-src", "base-uri", "frame-ancestors"):
            assert policy[directive] == ["'none'"], (path, directive)
        assert "unsafe" not in r.headers["content-security-policy"], path


def test_online_tiles_open_the_policy_for_the_tile_host_only():
    c, rt, _ = _client()
    rt.map_file, rt.map_online = None, True
    policy = _policy(c.get("/login"))
    assert policy["connect-src"] == ["'self'", "https://tiles.openfreemap.org"]
    assert policy["img-src"] == ["'self'", "data:", "blob:", "https://tiles.openfreemap.org"]
    assert policy["script-src"] == ["'self'"] and policy["default-src"] == ["'self'"]
    rt.map_file = Path("paris.pmtiles")   # власний файл карти переважає дозвіл: назовні не ходимо
    assert _policy(c.get("/login"))["connect-src"] == ["'self'"]


def test_logs_never_contain_passwords_and_are_injection_safe():
    made = _client()
    c, _, _ = made
    records, handler = [], logging.Handler()
    handler.emit = records.append
    root = logging.getLogger("dronewatch")
    root.addHandler(handler)
    old = root.level
    root.setLevel(logging.INFO)
    try:
        _login(c, password="Wrong-Secret-Password-1")
        _login(c, username="evil\nINFO fake line injected")
        _login(c)
    finally:
        root.removeHandler(handler)
        root.setLevel(old)
    text = "\n".join(r.getMessage() for r in records)
    assert "Wrong-Secret-Password-1" not in text and PASSWORD not in text
    assert "fake line injected" not in text, "невідоме ім'я (там може бути пароль) у лог не потрапляє, отже запису не підробити"
    assert "\nINFO fake" not in text
    assert any("вхід: alice" in r.getMessage() for r in records) and any("невдалий вхід" in r.getMessage() for r in records)


def test_auth_disabled_gives_anonymous_viewer_only():
    """Без входу читати можна все, що й раніше, але анонім лише viewer: жодна зміна стану (рішення, AI, розкладка, журнал)."""
    made = _client(auth=False)
    c, _, _ = made
    for path in ("/", "/api/state", "/api/config", "/api/sensors", "/api/incidents"):
        assert c.get(path).status_code == 200, path
    assert c.get("/login").status_code == 303, "форми входу немає, коли входу не вимагають"
    assert c.post("/api/login", json=LOGIN).status_code == 404
    assert c.get("/api/me").json() == {"user": "(без входу)", "role": "viewer", "auth": False}
    assert "scan" in c.get("/api/health").json()
    assert c.delete("/api/layout").status_code == 403
    assert c.post("/api/incidents/1/review", json={"status": "confirmed"}).status_code == 403
    assert c.get("/api/audit").status_code == 403


def test_a_dashboard_session_does_not_grant_sensor_access():
    """Дашборд і датчики мають різні облікові дані: оператор не може слати події, датчик не може читати стан."""
    made = _client()
    c, rt, _ = made
    from test_auth import KEYS, det, make_auth
    rt.engine.auth = make_auth()
    assert _login(c).status_code == 200
    body = [{k: v for k, v in det("rf1").items() if k != "key"}]
    assert c.post("/api/events", json=body).status_code == 401, "сесія оператора не замінює ключ датчика"
    anonymous = c.__class__(c.app, base_url="http://testserver", follow_redirects=False)
    assert anonymous.post("/api/events", json=body, headers={"X-API-Key": KEYS["rf1"]}).status_code == 200
    assert anonymous.get("/api/state").status_code == 401, "ключ датчика не відкриває дашборд"


# ---------- конфіг ----------
LIVE = """
mode: live
auth: {{mode: disabled}}
{dashboard}
zones: [{{name: z, radius_m: 100, level: WARNING}}]
sensors:
  - {{id: radar1, type: radar, position: [0, 0], max_range: 1500}}
"""


def _load(text):
    from dronewatch.service import config
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "c.yaml")
        path.write_text(text, encoding="utf-8")
        return config.load(path)


def test_dashboard_config_is_fail_closed():
    try:
        from dronewatch.service import config  # noqa: F401
    except ImportError as e:
        pytest.skip(f"залежності відсутні: {e}")

    def rejects(dashboard, fragment):
        with pytest.raises(SystemExit, match=re.escape(fragment)):
            _load(LIVE.format(dashboard=dashboard))

    rejects("", "немає жодного користувача дашборда")                                    # за замовчуванням required
    rejects("dashboard: {auth: required}", "немає жодного користувача дашборда")
    rejects('dashboard: {users: [{name: a, password_hash: "scrypt$1$2", role: admin}]}', "scrypt")
    rejects('dashboard: {users: [{name: a, password_hash: "ЗАМІНІТЬ: python -m dronewatch.service.keygen", role: admin}]}', "keygen --dashboard-user")
    rejects(f'dashboard: {{users: [{{name: "a b", password_hash: "{FAST}", role: admin}}]}}', "pattern")
    rejects(f'dashboard: {{users: [{{name: a, password_hash: "{FAST}", role: admin}}, {{name: a, password_hash: "{FAST}", role: admin}}]}}', "унікальними")
    rejects(f'dashboard: {{users: [{{name: a, password_hash: "{FAST}"}}]}}', "role")
    rejects("dashboard: {auth: maybe}", "auth")
    rejects("dashboard: {auth: disabled, session_ttl_s: -5}", "session_ttl_s")

    cfg = _load(LIVE.format(dashboard=f'dashboard: {{users: [{{name: alice, password_hash: "{FAST}", role: admin}}], session_ttl_s: 600}}'))
    assert cfg.dashboard.users[0].name == "alice" and cfg.dashboard.session_ttl_s == 600
    assert _load(LIVE.format(dashboard="dashboard: {auth: disabled}")).dashboard.auth == "disabled"
    assert _load("mode: demo\n").mode == "demo", "демо без входу стартує як і раніше"


def test_build_access_follows_mode_and_config():
    try:
        from dronewatch.service import (
            app,
            config,  # noqa: F401
        )
    except ImportError as e:
        pytest.skip(f"залежності відсутні: {e}")
    assert not app.build_dashboard_access(_load("mode: demo\n")).enabled
    assert not app.build_dashboard_access(_load(LIVE.format(dashboard="dashboard: {auth: disabled}"))).enabled
    on = app.build_dashboard_access(_load(LIVE.format(dashboard=f'dashboard: {{users: [{{name: alice, password_hash: "{FAST}", role: admin}}]}}')))
    assert on.enabled and on.users.authenticate("alice", PASSWORD) == "admin" and on.sessions.ttl_s == 8 * 3600


def test_demo_stack_has_a_working_dashboard_user():
    """Пароль демо-користувача в compose відповідає хешу в deploy/config.yaml, а емулятор входить цим користувачем."""
    try:
        import yaml
    except ImportError as e:
        pytest.skip(f"залежності відсутні: {e}")
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    password = compose["emulator"]["environment"]["DRONEWATCH_DASHBOARD_PASSWORD"]
    users = yaml.safe_load((ROOT / "deploy" / "config.yaml").read_text(encoding="utf-8"))["dashboard"]["users"]
    assert [u["name"] for u in users] == ["demo"] and da.verify_password(password, users[0]["password_hash"])
    assert "--dashboard-user" in compose["emulator"]["command"] and "demo" in compose["emulator"]["command"]
    assert all("DASHBOARD_PASSWORD" not in str(c) for c in compose["emulator"]["command"]), "пароль не в аргументах (їх видно в списку процесів)"
    assert "DASHBOARD" not in " ".join(str(v) for v in compose["service"]["environment"]), "пароль оператора не потрібен самому сервісу"


# ---------- keygen ----------
def _keygen(*args, env=None):
    return subprocess.run([sys.executable, "-m", "dronewatch.service.keygen", *args], capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, **(env or {})})


def test_keygen_dashboard_user():
    out = _keygen("--dashboard-user", "operator", "--role", "operator", "--generate")
    assert out.returncode == 0
    password = next(line.rsplit(": ", 1)[1] for line in out.stdout.splitlines() if "сервер його не зберігає" in line)
    encoded = next(line.split('password_hash: "')[1].rstrip('"}') for line in out.stdout.splitlines() if "password_hash" in line)
    assert len(password) >= da.MIN_PASSWORD_LEN and da.verify_password(password, encoded) and password not in encoded

    via_env = _keygen("--dashboard-user", "ops", "--role", "viewer", "--password-env", "DASH_PW", env={"DASH_PW": "a-sufficiently-long-pass"})
    assert via_env.returncode == 0 and "a-sufficiently-long-pass" not in via_env.stdout, "пароль зі змінної не друкується"

    short = _keygen("--dashboard-user", "ops", "--role", "viewer", "--password-env", "DASH_PW", env={"DASH_PW": "short-pw"})
    assert short.returncode == 2 and "short-pw" not in short.stdout + short.stderr and "12" in short.stderr
    assert _keygen("--dashboard-user", "a b", "--role", "viewer", "--generate").returncode == 2
    assert _keygen("--dashboard-user", "ops", "--role", "viewer", "--password-env", "NO_SUCH_VAR_123").returncode == 2


# ---------- ролі ----------
def test_has_role_orders_roles_and_rejects_unknown():
    assert has_role("admin", "operator") and has_role("operator", "operator")
    assert not has_role("viewer", "operator")
    assert not has_role("root", "viewer") and not has_role(None, "viewer") and not has_role("", "viewer")


def test_authenticate_returns_role_or_none():
    users = Users({"alice": UserEntry(FAST, "operator")})
    assert users.authenticate("alice", PASSWORD) == "operator"
    assert users.authenticate("alice", "wrong-password!") is None
    assert users.authenticate("bob", PASSWORD) is None


def test_session_carries_role():
    store = SessionStore(60)
    assert store.get(store.create("alice", "viewer")).role == "viewer"


def test_config_user_without_role_is_rejected():
    from pydantic import ValidationError

    from dronewatch.service.config import DashboardUser
    with pytest.raises(ValidationError, match="role"):
        DashboardUser(name="a", password_hash=FAST)


def test_config_user_with_unknown_role_is_rejected():
    from pydantic import ValidationError

    from dronewatch.service.config import DashboardUser
    with pytest.raises(ValidationError):
        DashboardUser(name="a", password_hash=FAST, role="root")


def test_keygen_requires_role_and_prints_it(capsys, monkeypatch):
    from dronewatch.service import keygen
    monkeypatch.setenv("PW", "x" * 12)
    with pytest.raises(SystemExit) as no_role:   # без --role argparse відмовляє (код 2)
        keygen.main(["--dashboard-user", "a", "--password-env", "PW"])
    assert no_role.value.code != 0
    with pytest.raises(SystemExit):
        keygen.main(["--dashboard-user", "a", "--password-env", "PW", "--role", "root"])
    capsys.readouterr()
    assert keygen.main(["--dashboard-user", "a", "--password-env", "PW", "--role", "operator"]) == 0
    assert "role: operator" in capsys.readouterr().out


def test_shipped_configs_have_roles():
    import yaml

    from dronewatch.service import config
    config.load(str(ROOT / "deploy" / "config.yaml"))   # хеш справжній: конфіг має валідуватися повністю
    for rel in ("deploy/config.yaml", "src/dronewatch/service/config.example.yaml"):   # у прикладі хеш плейсхолдер
        users = yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))["dashboard"]["users"]
        assert users and all(u.get("role") in ("viewer", "operator", "admin") for u in users), rel


# ---------- справжній HTTPS + емулятор ----------
def test_real_https_login_cookie_and_emulator():
    for module in ("cryptography", "uvicorn", "dronewatch.service.app"):
        pytest.importorskip(module)
    try:
        from websockets.exceptions import InvalidStatus
    except ImportError as e:
        pytest.skip(f"залежності відсутні: {e}")
    import urllib.error
    import urllib.request

    from dronewatch.emulator import emulate
    from dronewatch.service.dashboard_web import DashboardAccess
    from test_https import HttpsServer, ws_session
    from test_tls import make_pki

    with tempfile.TemporaryDirectory() as d:
        ca, crt, key = make_pki(d, names=("localhost", "127.0.0.1", "service"))
        srv = HttpsServer(crt, key)
        srv.api.state.access = DashboardAccess(Users({"alice": UserEntry(FAST, "admin")}), SessionStore(300), LoginLimiter())
        try:
            base = f"https://127.0.0.1:{srv.port}"   # 127.0.0.1 (IP-SAN), не localhost: на Windows ::1 дає зайві ~2 с
            ctx = emulate.tls_context(str(ca))
            emulate.HTTPS_CONTEXT = ctx

            with pytest.raises(urllib.error.HTTPError) as exc:
                emulate.http(base + "/api/config")
            assert exc.value.code == 401, "без входу /api/config мав дати 401"

            with pytest.raises(urllib.error.HTTPError) as exc:
                emulate.http(base + "/api/login", {"username": "alice", "password": "wrong-password-123"})
            assert exc.value.code == 401, "хибний пароль мав дати 401"

            emulate.http(base + "/api/login", {"username": "alice", "password": PASSWORD})
            assert "sensors" in emulate.http(base + "/api/config"), "емулятор після входу читає конфіг"
            processor = next(h for h in emulate.opener().handlers if isinstance(h, urllib.request.HTTPCookieProcessor))
            cookies = [c for c in processor.cookiejar if c.name == "dw_session"]
            assert cookies and cookies[0].secure, "під HTTPS cookie має бути Secure"

            url = f"wss://127.0.0.1:{srv.port}/ws"
            ws_session(url, ctx, headers={"Cookie": f"dw_session={cookies[0].value}"})
            with pytest.raises(InvalidStatus) as exc:
                ws_session(url, ctx)
            assert exc.value.response.status_code == 403, "wss без cookie має відхилятися"
        finally:
            emulate.HTTPS_CONTEXT = None
            srv.stop()




def test_slow_websocket_client_is_dropped_and_does_not_stall_others(monkeypatch):
    import asyncio
    import time

    from dronewatch.service import scanning
    monkeypatch.setattr(scanning, "SEND_TIMEOUT_S", 0.2)

    class Fast:
        def __init__(self): self.sent = []
        async def send_json(self, p): self.sent.append(p)
        async def close(self, code=1000): pass

    class Slow(Fast):
        async def send_json(self, p): await asyncio.sleep(30)

    class Rt:
        clients: dict = None  # type: ignore[assignment]

    class Acc:
        def session_valid(self, token): return True

    rt, fast, slow = Rt(), Fast(), Slow()
    rt.clients = {slow: "t", fast: "t"}
    rt.sends = {}

    async def exercise():
        t0 = time.monotonic()
        await scanning.broadcast(rt, Acc(), {"x": 1})
        elapsed = time.monotonic() - t0
        print(f"broadcast {elapsed:.4f}s")
        assert elapsed < 0.15 and fast.sent == [{"x": 1}]
        await scanning.broadcast(rt, Acc(), {"x": 2})
        assert fast.sent[-1] == {"x": 2}
        await asyncio.sleep(0.3)
        assert not rt.sends

    asyncio.run(exercise())
    assert slow not in rt.clients and fast in rt.clients


def test_detached_panel_pages_need_login_and_only_known_names():
    c, _, _ = _client(auth=True)
    assert c.get("/panel/alerts", follow_redirects=False).status_code == 303   # без входу на форму входу
    c.post("/api/login", json=LOGIN)
    assert c.get("/panel/alerts").status_code == 200 and c.get("/panel/tracks").status_code == 200
    assert c.get("/panel/../etc").status_code == 404 and c.get("/panel/sensors").status_code == 404
