#!/usr/bin/env python3
"""dronewatch-backup: зашифровані резервні копії PostgreSQL, кожна з пробним відновленням.

    dronewatch-backup run   --dsn ... --out КАТАЛОГ --recipient age1... --scratch-dsn ... [--keep 14]
    dronewatch-backup check --out КАТАЛОГ [--max-age-hours 26]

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


def _verify_restored(conninfo: str, password: str) -> tuple[Manifest, "AuditLog", Any]:
    db = PostgresStore(conninfo, password, 10, STATEMENT_TIMEOUT_S).connect(readonly=True)
    missing = [t for t in REQUIRED_TABLES if not db.columns(t)]
    if missing:
        db.close()
        raise BackupError(f"у відновленій копії немає таблиць: {', '.join(missing)}")
    log = AuditLog(db, threading.Lock(), create=False)
    chain = log.verify()
    info: Manifest = {"audit_rows": chain.rows, "audit_head": chain.head, "chain_ok": chain.ok, "chain_broken_at": chain.broken_at,
                      "rows": {t: int(db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]) for t in COUNTED}}
    return info, log, db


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


def run_backup(dsn: str, password: str | None, out: Path, recipient: str, scratch_dsn: str, *, keep: int = 14,
               accept_history_change: bool = False) -> Manifest:
    """Робить, перевіряє й зберігає одну копію. BackupError, якщо доброї копії не вийшло."""
    import psycopg

    check_recipient(recipient)
    if keep < 2:
        raise BackupError("keep: щонайменше 2 копії")
    out.mkdir(parents=True, exist_ok=True)
    previous = next((m for m in reversed(read_manifests(out)) if not m["suspect"]), None)
    created = time.time()
    stamp = datetime.fromtimestamp(created, UTC).strftime("%Y%m%dT%H%M%S%fZ")
    with tempfile.TemporaryDirectory(prefix="dw-backup-") as tmp:
        plain = Path(tmp) / "db.dump"
        _tool(["pg_dump", "--format=custom", "--no-password", f"--file={plain}", f"--dbname={dsn}"], password)
        problem: str | None = None
        try:
            with _scratch_database(scratch_dsn) as (conninfo, scratch_password):
                _tool(["pg_restore", "--exit-on-error", "--no-owner", "--no-privileges", f"--dbname={conninfo}", str(plain)],
                      scratch_password)
                info, _, db = _verify_restored(conninfo, scratch_password)
                try:
                    if not info["chain_ok"]:
                        problem = f"ланцюжок журналу дій зламаний на записі {info['chain_broken_at']}"
                    elif previous is not None and not accept_history_change:
                        problem = _history_problem(db, info, previous)
                finally:
                    db.close()
        except (psycopg.Error, StoreError) as e:   # тексту драйвера не виводимо: у ньому адреси й імена
            raise BackupError(f"пробне відновлення не вдалося ({type(e).__name__})") from None

        name = f"dronewatch-{stamp}{'-suspect' if problem else ''}.dump.age"
        partial = out / f".{name}.partial"
        try:
            _tool(["age", "--encrypt", "--recipient", recipient, f"--output={partial}", str(plain)])
            partial.chmod(0o600)
            manifest: Manifest = {"file": name, "created": created, "suspect": problem is not None, "problem": problem,
                                  "sha256": sha256_of(partial), "size": partial.stat().st_size, "recipient": recipient,
                                  "audit_rows": info["audit_rows"], "audit_head": info["audit_head"], "rows": info["rows"]}
            partial.replace(out / name)
        finally:
            partial.unlink(missing_ok=True)
    meta = out / (name + ".json")
    meta.with_suffix(".tmp").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    meta.with_suffix(".tmp").replace(meta)
    if problem:
        raise BackupError(f"{problem}. Стан збережено як {name}; старі копії не видалено")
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
    p = argparse.ArgumentParser(prog="dronewatch-backup", description="Зашифровані резервні копії PostgreSQL із пробним відновленням")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="зробити й перевірити одну копію")
    run.add_argument("--dsn", required=True, help="DSN кластера під роллю dw_backup (пароль у DRONEWATCH_PG_PASSWORD)")
    run.add_argument("--recipient", required=True, help="відкритий ключ age (age1...)")
    run.add_argument("--scratch-dsn", required=True, help="одноразовий локальний PostgreSQL для пробного відновлення (не кластер)")
    run.add_argument("--keep", type=int, default=14, help="скільки добрих копій зберігати")
    run.add_argument("--accept-history-change", action="store_true",
                     help="одноразово: журнал законно не продовжує попередню копію (базу відновили зі старішої)")
    chk = sub.add_parser("check", help="чи є свіжа добра копія (для моніторингу)")
    chk.add_argument("--max-age-hours", type=float, default=26.0)
    for s in (run, chk):
        s.add_argument("--out", type=Path, required=True, help="каталог копій")
    a = p.parse_args(argv)
    if a.command == "check":   # healthcheck кожні кілька хвилин: нічого не надсилає
        return _check(a)
    try:
        code = _run(a)
    except Exception:
        notify.failed(a.command, 1)
        raise
    if code:
        notify.failed(a.command, code)
    else:
        notify.succeeded()
    return code


def _check(a: argparse.Namespace) -> int:
    try:
        m = check_fresh(a.out, a.max_age_hours)
    except BackupError as e:
        print(f"ЗБІЙ КОПІЇ: {e}", file=sys.stderr)
        return 1
    print(f"OK: {m['file']}, записів журналу дій {m.get('audit_rows')}")
    return 0


def _run(a: argparse.Namespace) -> int:
    try:
        try:
            check_pg_dsn(a.dsn)
            check_recipient(a.recipient)
        except (ValueError, BackupError) as e:
            print(f"Помилка налаштування: {e}")
            return 2
        m = run_backup(a.dsn, os.environ.get("DRONEWATCH_PG_PASSWORD"), a.out, a.recipient, a.scratch_dsn, keep=a.keep,
                       accept_history_change=a.accept_history_change)
    except BackupError as e:
        print(f"ЗБІЙ КОПІЇ: {e}", file=sys.stderr)
        return 1
    print(f"OK: {m['file']} ({m['size']} байт), пробне відновлення пройшло, записів журналу дій {m['audit_rows']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
