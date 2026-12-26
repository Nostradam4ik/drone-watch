#!/usr/bin/env python3
"""dronewatch-backup: зашифровані резервні копії PostgreSQL або SQLite, кожна з пробним відновленням.

    dronewatch-backup run   --dsn ... --out КАТАЛОГ --recipient age1... --scratch-dsn ... [--keep 14]
    dronewatch-backup run   --db ФАЙЛ --out КАТАЛОГ --recipient age1... [--keep 14] [--without-replays]   # SQLite, sqlite_backup.py
    dronewatch-backup check --out КАТАЛОГ [--max-age-hours 26] [--pulled]
    dronewatch-backup pull --from ДЖЕРЕЛО --out КАТАЛОГ [--ssh-key ФАЙЛ --known-hosts ФАЙЛ] [--keep-days 30]   # на ДРУГІЙ машині

Копія зараховується лише так: pg_dump -> відновлення в тимчасову БД на ОКРЕМОМУ одноразовому сервері (--scratch-dsn) -> перевірка
таблиць і ланцюжка хешів журналу дій -> журнал продовжує той, що був у попередній копії -> шифрування age відкритим ключем.
Приватного ключа на цій машині немає: з копій тут нічого не прочитати, а відновлює той, у кого він є (офлайн).

Якщо ланцюжок зламаний чи журнал не продовжує попередній (записи зникли або переписані), стан зберігається як `-suspect` (доказ),
команда падає, старі копії не видаляються, і порівняння далі йде з останньою доброю копією, тож тривога не зникає сама. Якщо зміна
законна (відновили базу зі старішої копії), оператор один раз запускає з --accept-history-change.

Відкритий дамп і відновлені дані живуть лише в тимчасовому каталозі (у контейнері це tmpfs, див. deploy/ha-cluster/backup).
Коди виходу: 0 успіх, 1 копія не вдалась чи перевірка не пройшла, 2 помилка налаштування."""
import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dronewatch.service import notify
from dronewatch.service.audit import AuditLog
from dronewatch.service.store import PostgresStore, StoreError, check_pg_dsn

REQUIRED_TABLES = ("incidents", "incident_reviews", "audit_log", "audit_head", "ha_epoch")
COUNTED = ("incidents", "incident_reviews")
RECIPIENT = re.compile(r"age1[02-9ac-hj-np-z]{58}")
STATEMENT_TIMEOUT_S = 600
Manifest = dict[str, Any]


class BackupError(Exception):
    """Копії немає або вона не пройшла перевірку. Повідомлення безпечне для логу: без паролів і ключів."""


def check_recipient(recipient: str) -> str:
    if not RECIPIENT.fullmatch(recipient or ""):   # значення не друкуємо: сюди могли помилково вставити приватний ключ
        raise BackupError("отримувач: потрібен відкритий ключ age (age1..., його показує age-keygen -y); приватний ключ сюди не кладуть")
    return recipient


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_manifests(out: Path) -> list[Manifest]:
    """Описи копій, від найстарішої. Зіпсований опис це помилка, а не «копії не було»."""
    found = []
    for path in out.glob("dronewatch-*.dump.age.json"):
        try:
            m = json.loads(path.read_text(encoding="utf-8"))
            m["created"], m["file"], m["suspect"] = float(m["created"]), str(m["file"]), bool(m["suspect"])
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise BackupError(f"пошкоджений опис копії {path.name}") from e
        found.append(m)
    return sorted(found, key=lambda m: m["created"])


def _tool(args: list[str], password: str | None = None) -> None:
    env = {**os.environ, "PGPASSWORD": password} if password else None
    try:
        done = subprocess.run(args, env=env, capture_output=True, text=True, errors="replace")
    except OSError as e:
        raise BackupError(f"не вдалося запустити {args[0]}: {e.strerror}") from e
    if done.returncode != 0:
        raise BackupError(f"{args[0]} завершився з кодом {done.returncode}: {done.stderr.strip()[-500:]}")


@contextlib.contextmanager
def _scratch_database(scratch_dsn: str) -> Iterator[tuple[str, str]]:
    """Порожня БД на одноразовому сервері й одноразовий вхід БЕЗ ЖОДНИХ привілеїв, що нею володіє: (conninfo без пароля, пароль).

    Дамп це недовірений код: хто зламав кластер, той кладе в базу функції, а вони виконуються під час pg_restore й перевірочних
    запитів. Під суперкористувачем це команди на машині копій. Тому і відновлення, і перевірка ВХОДЯТЬ під цією роллю; SET ROLE
    чи pg_restore --role не годяться: такий код сам робить RESET ROLE. Під суперкористувачем лише створення й прибирання."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    name, password = "dw_verify_" + uuid.uuid4().hex[:12], secrets.token_hex(24)
    with psycopg.connect(scratch_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '{password}'")
    try:
        with psycopg.connect(scratch_dsn, autocommit=True) as admin:
            admin.execute(f"ALTER ROLE {name} SET statement_timeout = '{STATEMENT_TIMEOUT_S}s'")
            admin.execute(f"CREATE DATABASE {name} OWNER {name}")
        params: dict[str, Any] = {k: v for k, v in conninfo_to_dict(scratch_dsn).items() if k not in ("password", "passfile")}
        yield make_conninfo(**{**params, "user": name, "dbname": name}), password
    finally:
        with psycopg.connect(scratch_dsn, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            with contextlib.suppress(psycopg.Error):   # сервер одноразовий: роль, яку щось тримає, зникне разом із ним
                admin.execute(f"DROP ROLE {name}")


def copy_facts(db: Any, required: tuple[str, ...]) -> tuple[Manifest, "AuditLog"]:
    """Що є у відновленій копії: ланцюжок журналу дій і лічильники. Спільне для PostgreSQL і SQLite."""
    missing = [t for t in required if not db.columns(t)]
    if missing:
        raise BackupError(f"у відновленій копії немає таблиць: {', '.join(missing)}")
    log = AuditLog(db, threading.Lock(), create=False)
    chain = log.verify()
    return {"audit_rows": chain.rows, "audit_head": chain.head, "chain_ok": chain.ok, "chain_broken_at": chain.broken_at,
            "rows": {t: int(db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]) for t in COUNTED}}, log


def _verify_restored(conninfo: str, password: str) -> tuple[Manifest, "AuditLog", Any]:
    db = PostgresStore(conninfo, password, 10, STATEMENT_TIMEOUT_S).connect(readonly=True)
    try:
        info, log = copy_facts(db, REQUIRED_TABLES)
    except BaseException:
        db.close()
        raise
    return info, log, db


def copy_problem(db: Any, info: Manifest, previous: Manifest | None, accept_history_change: bool) -> str | None:
    """Чому копія підозріла, або None. Зламаний ланцюжок прийняти не можна."""
    if not info["chain_ok"]:
        return f"ланцюжок журналу дій зламаний на записі {info['chain_broken_at']}"
    if previous is not None and not accept_history_change:
        return _history_problem(db, info, previous)
    return None


def _history_problem(db: Any, info: Manifest, previous: Manifest) -> str | None:
    """Чи продовжує журнал той, що був у попередній добрій копії. Обрізаний і перерахований ланцюжок сам по собі виглядає цілим."""
    rows = int(previous["audit_rows"])
    if info["audit_rows"] < rows:
        return f"у журналі дій {info['audit_rows']} записів, а в попередньої копії було {rows}"
    if rows:
        found = db.execute("SELECT hash FROM audit_log WHERE id = ?", (rows,)).fetchone()
        if found is None or found[0] != previous["audit_head"]:
            return f"запис {rows} журналу дій не той, що в попередньої копії: історію переписано"
    for table in COUNTED:
        before = int(previous["rows"][table])
        if info["rows"][table] < before:
            return f"у таблиці {table} {info['rows'][table]} рядків, а в попередньої копії було {before}"
    return None


def prune(out: Path, keep: int) -> None:
    """Лишає keep найновіших добрих копій. Підозрілі (доказ) не чіпає."""
    if keep < 2:
        raise BackupError("keep: щонайменше 2 копії (найновіша могла саме зафіксувати пошкодження)")
    good = [m for m in read_manifests(out) if not m["suspect"]]
    for m in good[:-keep]:
        name = Path(m["file"]).name   # лише імʼя: опис не може вказати файл поза каталогом копій
        (out / name).unlink(missing_ok=True)
        (out / (name + ".json")).unlink(missing_ok=True)


def begin(out: Path, recipient: str, keep: int, engine: str) -> Manifest | None:
    """Перевірки перед копією. Повертає попередню добру копію, яку має продовжити нова."""
    check_recipient(recipient)
    if keep < 2:
        raise BackupError("keep: щонайменше 2 копії")
    out.mkdir(parents=True, exist_ok=True)
    manifests = read_manifests(out)
    if any(m.get("engine", "postgres") != engine for m in manifests):   # описи без engine зробила версія, що знала лише PostgreSQL
        raise BackupError("у цьому каталозі копії іншого виду бази: потрібен окремий каталог")
    return next((m for m in reversed(manifests) if not m["suspect"]), None)


def save_copy(plain: Path, out: Path, recipient: str, created: float, engine: str, info: Manifest,
              problem: str | None) -> Manifest:
    """Шифрує перевірену копію й кладе її в каталог разом з описом. З `problem` зберігає як доказ і кидає BackupError."""
    stamp = datetime.fromtimestamp(created, UTC).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"dronewatch-{stamp}{'-suspect' if problem else ''}.dump.age"
    partial = out / f".{name}.partial"
    try:
        _tool(["age", "--encrypt", "--recipient", recipient, f"--output={partial}", str(plain)])
        partial.chmod(0o600)
        manifest: Manifest = {"file": name, "created": created, "suspect": problem is not None, "problem": problem,
                              "sha256": sha256_of(partial), "size": partial.stat().st_size, "recipient": recipient,
                              "engine": engine, "audit_rows": info["audit_rows"], "audit_head": info["audit_head"], "rows": info["rows"]}
        if "replays" in info:   # лише SQLite: чи є в копії записи відтворення
            manifest["replays"] = info["replays"]
        partial.replace(out / name)
    finally:
        partial.unlink(missing_ok=True)
    meta = out / (name + ".json")
    meta.with_suffix(".tmp").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    meta.with_suffix(".tmp").replace(meta)
    if problem:
        raise BackupError(f"{problem}. Стан збережено як {name}; старі копії не видалено")
    return manifest


def run_backup(dsn: str, password: str | None, out: Path, recipient: str, scratch_dsn: str, *, keep: int = 14,
               accept_history_change: bool = False) -> Manifest:
    """Робить, перевіряє й зберігає одну копію. BackupError, якщо доброї копії не вийшло."""
    import psycopg

    previous = begin(out, recipient, keep, "postgres")
    created = time.time()
    with tempfile.TemporaryDirectory(prefix="dw-backup-") as tmp:
        plain = Path(tmp) / "db.dump"
        _tool(["pg_dump", "--format=custom", "--no-password", f"--file={plain}", f"--dbname={dsn}"], password)
        try:
            with _scratch_database(scratch_dsn) as (conninfo, scratch_password):
                _tool(["pg_restore", "--exit-on-error", "--no-owner", "--no-privileges", f"--dbname={conninfo}", str(plain)],
                      scratch_password)
                info, _, db = _verify_restored(conninfo, scratch_password)
                try:
                    problem = copy_problem(db, info, previous, accept_history_change)
                finally:
                    db.close()
        except (psycopg.Error, StoreError) as e:   # тексту драйвера не виводимо: у ньому адреси й імена
            raise BackupError(f"пробне відновлення не вдалося ({type(e).__name__})") from None
        manifest = save_copy(plain, out, recipient, created, "postgres", info, problem)
    prune(out, keep)
    return manifest


def check_fresh(out: Path, max_age_hours: float, now: float | None = None) -> Manifest:
    """Для моніторингу: найновіша копія добра, не застаріла й файл не пошкоджений."""
    manifests = read_manifests(out)
    if not manifests:
        raise BackupError("копій немає")
    latest = manifests[-1]
    if latest["suspect"]:
        raise BackupError(f"найновіша копія підозріла: {latest.get('problem') or latest['file']}")
    age = ((time.time() if now is None else now) - latest["created"]) / 3600
    if age > max_age_hours:
        raise BackupError(f"найновіша копія застаріла: їй {age:.1f} год, межа {max_age_hours:g}")
    path = out / Path(latest["file"]).name
    if not path.is_file() or sha256_of(path) != latest.get("sha256"):
        raise BackupError(f"файл копії {path.name} відсутній або пошкоджений")
    return latest


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="dronewatch-backup", description="Зашифровані резервні копії PostgreSQL або SQLite, кожна перевірена")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="зробити й перевірити одну копію")
    origin = run.add_mutually_exclusive_group(required=True)
    origin.add_argument("--db", type=Path, help="файл бази SQLite; сервіс може працювати далі")
    origin.add_argument("--dsn", help="DSN кластера під роллю dw_backup (пароль у DRONEWATCH_PG_PASSWORD)")
    run.add_argument("--recipient", required=True, help="відкритий ключ age (age1...)")
    run.add_argument("--scratch-dsn", help="для --dsn: одноразовий локальний PostgreSQL для пробного відновлення (не кластер)")
    run.add_argument("--work-dir", type=Path, help="для --db: де на час роботи лежить НЕзашифрована копія (типово системний tmp)")
    run.add_argument("--without-replays", action="store_true", help="для --db: без записів відтворення (майже весь обсяг бази)")
    run.add_argument("--keep", type=int, default=14, help="скільки добрих копій зберігати")
    run.add_argument("--accept-history-change", action="store_true",
                     help="одноразово: журнал законно не продовжує попередню копію (базу відновили зі старішої)")
    chk = sub.add_parser("check", help="чи є свіжа добра копія (для моніторингу)")
    chk.add_argument("--max-age-hours", type=float, default=26.0)
    chk.add_argument("--pulled", action="store_true", help="каталог другої машини: вік рахувати від отримання")
    chk.add_argument("--wal-max-age-s", type=float, default=300.0,
                     help="якщо в каталозі є wal/: найновіший сегмент не старший за це (archive_timeout 60 с)")
    chk.add_argument("--base-max-age-hours", type=float, default=26.0, help="якщо в каталозі є base/: найновіша базова копія не старша")
    chk.add_argument("--wal-only", action="store_true", help="перевіряти лише архів WAL (для сервісу-приймача)")
    bb = sub.add_parser("basebackup", help="зробити й перевірити фізичну базову копію для PITR")
    bb.add_argument("--dsn", required=True, help="DSN кластера під роллю dw_walrecv (пароль у DW_WALRECV_PASSWORD)")
    bb.add_argument("--recipient", required=True, help="відкритий ключ age (age1...)")
    bb.add_argument("--keep", type=int, default=14, help="скільки добрих базових копій зберігати")
    bb.add_argument("--accept-history-change", action="store_true", help="одноразово: журнал законно не продовжує попередню копію")
    bb.add_argument("--wal-wait-s", type=float, default=90.0, help="скільки чекати, поки приймач допише сегменти копії в архів")
    pr = sub.add_parser("pitr-restore", help="зібрати каталог даних для відновлення на задану мить (де є приватний ключ age)")
    pr.add_argument("--target-time", required=True, help="мить ISO з поясом, напр. 2026-12-06T16:30:00Z")
    pr.add_argument("--key-file", type=Path, required=True, help="приватний ключ age (лише на офлайн-машині)")
    pr.add_argument("--into", type=Path, required=True, help="новий порожній каталог даних")
    pr.add_argument("--base", default="auto", help="мітка базової копії або auto (найновіша до цієї миті)")
    ws = sub.add_parser("wal-ship", help="шифрувати закриті сегменти WAL з вхідної теки в архів (цикл, або --once)")
    ws.add_argument("--in", dest="source", type=Path, required=True, help="тека pg_receivewal (tmpfs)")
    ws.add_argument("--out", type=Path, required=True, help="архів WAL (зазвичай /backups/wal)")
    ws.add_argument("--recipient", required=True, help="відкритий ключ age (age1...)")
    ws.add_argument("--interval", type=float, default=5.0, help="пауза між проходами, с")
    ws.add_argument("--once", action="store_true", help="один прохід і вихід")
    pul = sub.add_parser("pull", help="забрати копії з машини копій (на другій машині)")
    pul.add_argument("--from", dest="source", required=True, help="джерело rsync, напр. dwexport@10.10.0.4:")
    pul.add_argument("--ssh-key", type=Path, help="приватний ключ SSH для забирання (разом із --known-hosts)")
    pul.add_argument("--known-hosts", type=Path, help="відомий ключ машини копій")
    pul.add_argument("--ssh-port", type=int, default=2222)
    pul.add_argument("--keep-days", type=float, default=30.0, help="скільки днів від отримання зберігати добрі копії")
    pul.add_argument("--max-age-hours", type=float, default=26.0)
    pul.add_argument("--max-size-mb", type=int, default=10240, help="більший файл не приймається")
    pul.add_argument("--pitr", action="store_true", help="забирати ще wal/ і base/ (для відновлення на мить на другій машині)")
    pul.add_argument("--pitr-keep-days", type=float, default=14.0,
                     help="скільки днів від отримання зберігати базові копії й потрібний їм WAL (не менше, ніж на машині копій)")
    pul.add_argument("--base-max-age-hours", type=float, default=26.0, help="з --pitr: найновіша базова копія не старша")
    for s in (run, chk, pul, bb, pr):
        s.add_argument("--out", type=Path, required=True, help="каталог копій")
    a = p.parse_args(argv)
    if a.command == "check":   # healthcheck кожні кілька хвилин: нічого не надсилає
        return _check(a)
    if a.command == "pitr-restore":
        return _pitr_restore(a)
    if a.command == "wal-ship":   # довгий цикл: збій одного проходу не зупиняє його, видно в логу й у перевірці архіву
        return _wal_ship(a)
    try:
        code = {"run": _run, "pull": _pull, "basebackup": _basebackup}[a.command](a)
    except Exception:
        notify.failed(a.command, 1)
        raise
    if code:
        notify.failed(a.command, code)
    else:
        notify.succeeded()
    return code


def _check(a: argparse.Namespace) -> int:
    from dronewatch.service.basebackup import check_base_fresh, describe, first_needed_segment
    from dronewatch.service.offsite import check_pulled  # тут, бо offsite сам імпортує цей модуль
    from dronewatch.service.walarchive import wal_status

    try:
        if not a.wal_only:
            m = (check_pulled if a.pulled else check_fresh)(a.out, a.max_age_hours)
            print(f"OK: {m['file']}, записів журналу дій {m.get('audit_rows')}")
        if a.pulled and (a.out / "base").is_dir():   # друга машина забирає ще й PITR (pull --pitr)
            from dronewatch.service.offsite_pitr import check_pitr

            p = check_pitr(a.out, a.max_age_hours, a.base_max_age_hours)
            print(f"OK: PITR, базова копія {p['base']}, WAL {p['segments']} сегментів, останній {p['newest_wal']}")
        if not a.pulled and not a.wal_only and (a.out / "base").is_dir():
            b = check_base_fresh(a.out, a.base_max_age_hours)
            print(f"OK: {describe(b)}")
        wal = a.out / "wal"
        if not a.pulled and (a.wal_only or wal.is_dir()):
            w = wal_status(wal, a.wal_max_age_s, since=first_needed_segment(a.out))
            for first, last in w["gaps"]:
                print(f"увага: стара дірка в архіві WAL {first}..{last}, на миті в ній відновитись не можна")
            print(f"OK: архів WAL, сегментів {w['segments']}, останній {w['newest']} ({w['age_s']:.0f} с тому)")
    except BackupError as e:
        print(f"ЗБІЙ КОПІЇ: {e}", file=sys.stderr)
        return 1
    return 0


def _basebackup(a: argparse.Namespace) -> int:
    from dronewatch.service.basebackup import describe, run_basebackup

    try:
        try:
            check_recipient(a.recipient)
        except BackupError as e:
            print(f"Помилка налаштування: {e}")
            return 2
        m = run_basebackup(a.dsn, os.environ.get("DW_WALRECV_PASSWORD"), a.out, a.recipient, keep=a.keep,
                           accept_history_change=a.accept_history_change, wal_wait_s=a.wal_wait_s)
    except BackupError as e:
        print(f"ЗБІЙ КОПІЇ: {e}", file=sys.stderr)
        return 1
    print(f"OK: {describe(m)}, пробне відновлення пройшло")
    return 0


def _pitr_restore(a: argparse.Namespace) -> int:
    from datetime import datetime

    from dronewatch.service.basebackup import pitr_restore

    try:
        try:
            target = datetime.fromisoformat(a.target_time)
        except ValueError:
            print("Помилка налаштування: --target-time має вигляд 2026-12-06T16:30:00Z")
            return 2
        r = pitr_restore(a.out, target, a.key_file, a.into, base=a.base)
    except BackupError as e:
        print(f"ЗБІЙ ВІДНОВЛЕННЯ: {e}", file=sys.stderr)
        return 1
    print(f"OK: каталог даних {r['datadir']} з копії {r['base']}, відновлення до {r['target']} UTC")
    print(f"Далі: {r['start']}  (сервер слухає лише локальний сокет; перевірте дані, зробіть pg_dump потрібного)")
    return 0


def _wal_ship(a: argparse.Namespace) -> int:
    from dronewatch.service.walarchive import ship_closed

    try:
        check_recipient(a.recipient)
    except BackupError as e:
        print(f"Помилка налаштування: {e}")
        return 2
    if not a.interval > 0:
        print("Помилка налаштування: --interval має бути додатним")
        return 2
    while True:
        try:
            done = ship_closed(a.source, a.out, a.recipient)
            if done:
                print(f"wal-ship: збережено {len(done)}: {done[-1]}", flush=True)
        except (BackupError, OSError) as e:   # шифрування чи диск: наступний прохід спробує знову
            print(f"wal-ship: прохід не вдався: {e}", file=sys.stderr, flush=True)
            if a.once:
                return 1
        if a.once:
            return 0
        time.sleep(a.interval)


def _pull(a: argparse.Namespace) -> int:
    from dronewatch.service.offsite import pull, pull_lock, rsync_fetch

    problem = None
    if a.source.startswith("-"):
        problem = "--from не може починатися з дефіса"
    elif (a.ssh_key is None) != (a.known_hosts is None):
        problem = "--ssh-key і --known-hosts задаються лише разом"
    elif not (a.keep_days > 0 and a.max_age_hours > 0 and a.max_size_mb > 0):
        problem = "--keep-days, --max-age-hours і --max-size-mb мають бути додатними"
    elif a.pitr and not all(math.isfinite(v) and v > 0 for v in (a.pitr_keep_days, a.base_max_age_hours, a.max_age_hours)):
        problem = "--pitr-keep-days, --base-max-age-hours і --max-age-hours мають бути скінченними й додатними"
    if problem:
        print(f"Помилка налаштування: {problem}")
        return 2
    max_size = a.max_size_mb * 2**20
    failures: list[str] = []
    accepted: list[str] = []
    pitr_accepted: list[str] = []
    try:
        with pull_lock(a.out):   # один забір на каталог: розклад і ручний запуск не стирають передачу одне одного
            fetch = rsync_fetch(a.source, a.out, ssh_key=a.ssh_key, known_hosts=a.known_hosts, ssh_port=a.ssh_port, max_size=max_size)
            try:
                accepted = pull(fetch, a.out, keep_days=a.keep_days, max_age_hours=a.max_age_hours, max_size=max_size)
            except BackupError as e:
                failures.append(str(e))
            if a.pitr:   # збій дампів не відміняє забір WAL і навпаки: кожен веде свій облік
                from dronewatch.service.offsite_pitr import pull_pitr, rsync_fetch_pitr

                pitr_fetch = rsync_fetch_pitr(a.source, a.out, ssh_key=a.ssh_key, known_hosts=a.known_hosts, ssh_port=a.ssh_port,
                                              max_size=max_size)
                try:
                    pitr_accepted = pull_pitr(pitr_fetch, a.out, keep_days=a.pitr_keep_days, max_age_hours=a.max_age_hours,
                                              base_max_age_hours=a.base_max_age_hours, max_size=max_size)
                except BackupError as e:
                    failures.append(f"PITR: {e}")
    except BackupError as e:   # замок: інший забір ще триває
        failures.append(str(e))
    if failures:
        print(f"ЗБІЙ КОПІЇ: {'; '.join(failures)}", file=sys.stderr)
        return 1
    print(f"OK: нових копій {len(accepted)}: {', '.join(accepted) or '-'}")
    if a.pitr:
        print(f"OK: PITR, нових файлів {len(pitr_accepted)}")
    return 0


def _run_problem(a: argparse.Namespace) -> str | None:
    if a.db is not None:
        return "--scratch-dsn лише для --dsn" if a.scratch_dsn is not None else None
    if a.scratch_dsn is None:
        return "до --dsn потрібен --scratch-dsn"
    if a.work_dir is not None or a.without_replays:
        return "--work-dir і --without-replays лише для --db"
    return None


def _run(a: argparse.Namespace) -> int:
    problem = _run_problem(a)
    if problem:
        print(f"Помилка налаштування: {problem}")
        return 2
    try:
        try:
            if a.dsn is not None:
                check_pg_dsn(a.dsn)
            check_recipient(a.recipient)
        except (ValueError, BackupError) as e:
            print(f"Помилка налаштування: {e}")
            return 2
        if a.db is not None:
            from dronewatch.service.sqlite_backup import run_sqlite_backup  # тут, бо sqlite_backup сам імпортує цей модуль

            m = run_sqlite_backup(a.db, a.out, a.recipient, keep=a.keep, replays=not a.without_replays, work_dir=a.work_dir,
                                  accept_history_change=a.accept_history_change)
        else:
            m = run_backup(a.dsn, os.environ.get("DRONEWATCH_PG_PASSWORD"), a.out, a.recipient, a.scratch_dsn, keep=a.keep,
                           accept_history_change=a.accept_history_change)
    except BackupError as e:
        print(f"ЗБІЙ КОПІЇ: {e}", file=sys.stderr)
        return 1
    print(f"OK: {m['file']} ({m['size']} байт), перевірку пройдено, записів журналу дій {m['audit_rows']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
