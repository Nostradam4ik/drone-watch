"""Фізичні базові копії для PITR: pg_basebackup -> шифрування age -> пробне відновлення на одноразовому сервері.

Копія зараховується лише так: pg_basebackup (формат plain, WAL із копії, тож без архіву й ключа) -> tar | age у <копії>/base/<мітка>/
(відкритий текст лише в tmpfs) -> сервер PostgreSQL на розпакованій копії лише з unix-сокетом і НАШИМИ конфігами -> перевірка таблиць
і ланцюжка журналу дій тим самим кодом, що для дампів, під роллю без привілеїв -> в архіві WAL уже є сегменти від початку копії
до її кінця. Каталог даних недовіренний так само, як дамп: хто зламав кластер, міг покласти в нього postgresql.conf чи
postgresql.auto.conf із archive_command, shared_preload_libraries тощо, тож конфіги НЕ беруться з копії, а пишуться заново."""
import contextlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dronewatch.service import walarchive
from dronewatch.service.backup import (
    STATEMENT_TIMEOUT_S,
    BackupError,
    Manifest,
    _history_problem,
    _tool,
    _verify_restored,
    check_recipient,
    sha256_of,
)

SEGMENT_BYTES = 16 * 1024 * 1024
LABEL = re.compile(r"\d{8}T\d{9}Z")
VERIFY_ROLE = "dw_verify"


def lsn_to_int(lsn: str) -> int:
    hi, lo = lsn.split("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def parse_backup_label(text: str) -> tuple[str, int]:
    """(початкова позиція WAL, часова лінія) з файлу backup_label."""
    start = re.search(r"^START WAL LOCATION: ([0-9A-F]+/[0-9A-F]+)", text, re.M)
    timeline = re.search(r"^START TIMELINE: (\d+)", text, re.M)
    if not start or not timeline:
        raise BackupError("у копії немає початкової позиції WAL (backup_label)")
    return start.group(1), int(timeline.group(1))


def segments_between(timeline: int, start_lsn: str, end_segment: str) -> list[str]:
    """Імена сегментів від того, що містить start_lsn, до end_segment включно."""
    first = lsn_to_int(start_lsn) // SEGMENT_BYTES
    last = walarchive.number_of(end_segment)
    if last < first:
        raise BackupError("кінець копії раніше за її початок")
    return [walarchive.segment_name(f"{timeline:08X}", n) for n in range(first, last + 1)]


def read_base_manifests(out: Path) -> list[Manifest]:
    found = []
    for path in (out / "base").glob("*/manifest.json"):
        try:
            m = json.loads(path.read_text(encoding="utf-8"))
            m["created"], m["label"], m["suspect"] = float(m["created"]), str(m["label"]), bool(m["suspect"])
            if not LABEL.fullmatch(m["label"]) or path.parent.name != m["label"]:
                raise ValueError("мітка")
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise BackupError(f"пошкоджений опис базової копії {path.parent.name}") from e
        found.append(m)
    return sorted(found, key=lambda m: m["created"])


def prune_bases(out: Path, keep: int) -> None:
    """Лишає keep найновіших добрих базових копій і WAL, потрібний найстарішій із них. Підозрілі копії не чіпає."""
    if keep < 2:
        raise BackupError("keep: щонайменше 2 базові копії")
    good = [m for m in read_base_manifests(out) if not m["suspect"]]
    for m in good[:-keep]:
        shutil.rmtree(out / "base" / m["label"], ignore_errors=True)
    kept = good[-keep:]
    if kept:
        prune_wal(out, kept[0])


def prune_wal(out: Path, oldest: Manifest) -> None:
    """Видаляє з архіву сегменти, старіші за початок найстарішої збереженої копії (на її й ранішій часових лініях).
    Пізніші лінії й файли історії лишаються: вони потрібні для відновлення через перемикання."""
    first = lsn_to_int(oldest["start_lsn"]) // SEGMENT_BYTES
    timeline = f"{int(oldest['timeline']):08X}"
    for meta in (out / "wal").glob("*/*.age.json"):
        name = meta.name[:-len(".age.json")]
        stem = name.removesuffix(".partial")
        if not walarchive.SEGMENT.fullmatch(stem) or walarchive.timeline_of(stem) > timeline:
            continue
        if walarchive.number_of(stem) < first:
            meta.unlink(missing_ok=True)
            (meta.parent / (name + ".age")).unlink(missing_ok=True)


def _clean_env() -> dict[str, str]:
    """Середовище сервера з недовіреною копією: без паролів і ключів, що є в середовищі контейнера."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C"}


def _run(args: list[str], env: dict[str, str]) -> None:
    try:
        done = subprocess.run(args, env=env, capture_output=True, text=True, errors="replace")
    except OSError as e:
        raise BackupError(f"не вдалося запустити {args[0]}: {e.strerror}") from e
    if done.returncode != 0:
        raise BackupError(f"{args[0]} завершився з кодом {done.returncode}: {done.stderr.strip()[-500:]}")


@contextlib.contextmanager
def scratch_server(datadir: Path, work: Path, database: str = "dronewatch") -> Iterator[tuple[str, str]]:
    """Запускає PostgreSQL на розпакованій копії (лише unix-сокет, конфіги наші) і дає (conninfo, пароль) ролі без привілеїв."""
    import psycopg

    sock = work / "sock"
    sock.mkdir(mode=0o700)
    for stale in ("recovery.signal", "standby.signal", "recovery.conf", "postmaster.pid", "postmaster.opts"):
        (datadir / stale).unlink(missing_ok=True)
    (datadir / "postgresql.conf").write_text(
        f"listen_addresses = ''\nunix_socket_directories = '{sock}'\nunix_socket_permissions = 0700\nssl = off\narchive_mode = off\n"
        "shared_preload_libraries = ''\nfsync = off\nsynchronous_commit = off\nfull_page_writes = off\n"
        f"max_connections = 20\nstatement_timeout = '{STATEMENT_TIMEOUT_S}s'\n", encoding="utf-8")
    (datadir / "postgresql.auto.conf").write_text("", encoding="utf-8")
    (datadir / "pg_ident.conf").write_text("", encoding="utf-8")
    (datadir / "pg_hba.conf").write_text(f"local all postgres peer\nlocal all {VERIFY_ROLE} scram-sha-256\n", encoding="utf-8")
    datadir.chmod(0o700)
    log = work / "server.log"
    env = _clean_env()
    password = secrets.token_hex(24)
    try:
        _run(["pg_ctl", "-D", str(datadir), "-w", "-t", "300", "-l", str(log), "start"], env)
        try:
            with psycopg.connect(host=str(sock), user="postgres", dbname="postgres", autocommit=True) as admin:
                admin.execute(f"CREATE ROLE {VERIFY_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '{password}'")
                admin.execute(f"GRANT pg_read_all_data TO {VERIFY_ROLE}")
                admin.execute(f"ALTER ROLE {VERIFY_ROLE} SET statement_timeout = '{STATEMENT_TIMEOUT_S}s'")
            with psycopg.connect(host=str(sock), user="postgres", dbname=database, autocommit=True) as admin:
                admin.execute(f"GRANT CONNECT ON DATABASE {database} TO {VERIFY_ROLE}")
        except psycopg.Error as e:
            raise BackupError(f"копія не відновилась у працюючу базу ({type(e).__name__})") from None
        yield f"host={sock} dbname={database} user={VERIFY_ROLE}", password
    finally:
        with contextlib.suppress(BackupError):
            _run(["pg_ctl", "-D", str(datadir), "-m", "immediate", "-w", "stop"], env)


def _encrypt_tree(src: Path, dest: Path, recipient: str) -> None:
    """tar | age: відкритий текст лише в каналі між процесами."""
    tar = subprocess.Popen(["tar", "-C", str(src), "-cf", "-", "."], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    age = subprocess.Popen(["age", "--encrypt", "--recipient", recipient, f"--output={dest}"], stdin=tar.stdout,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert tar.stdout is not None
    tar.stdout.close()
    _, age_err = age.communicate()
    tar_err = tar.stderr.read() if tar.stderr else b""
    if tar.wait() != 0 or age.returncode != 0:
        raise BackupError(f"шифрування базової копії не вдалось: {(tar_err + age_err).decode(errors='replace').strip()[-300:]}")


def _archive_has(out: Path, names: list[str]) -> list[str]:
    have = walarchive.archived(out / "wal")
    return [n for n in names if n not in have]


def run_basebackup(dsn: str, password: str | None, out: Path, recipient: str, *, keep: int = 14, accept_history_change: bool = False,
                   wal_wait_s: float = 90.0, sleep: Callable[[float], None] = time.sleep) -> Manifest:
    """Робить, перевіряє й зберігає одну базову копію. BackupError, якщо доброї копії не вийшло."""
    import psycopg

    check_recipient(recipient)
    if keep < 2:
        raise BackupError("keep: щонайменше 2 базові копії")
    previous = next((m for m in reversed(read_base_manifests(out)) if not m["suspect"]), None)
    created = time.time()
    label = datetime.fromtimestamp(created, UTC).strftime("%Y%m%dT%H%M%S") + f"{int((created % 1) * 1000):03d}Z"
    folder = out / "base" / label
    folder.mkdir(parents=True)
    try:
        with tempfile.TemporaryDirectory(prefix="dw-base-") as tmp:
            work = Path(tmp)
            data = work / "data"
            _tool(["pg_basebackup", f"--dbname={dsn}", "-D", str(data), "-Fp", "-X", "fetch", "-c", "fast", "--no-password"], password)
            start_lsn, timeline = parse_backup_label((data / "backup_label").read_text(encoding="utf-8"))
            last_wal = max((p.name for p in (data / "pg_wal").iterdir() if walarchive.SEGMENT.fullmatch(p.name)), default=None)
            if last_wal is None:
                raise BackupError("у базовій копії немає сегментів WAL")
            needed = segments_between(timeline, start_lsn, last_wal)
            enc = folder / ".base.tar.age.partial"
            _encrypt_tree(data, enc, recipient)   # ДО запуску сервера: той дописує в каталог
            enc.chmod(0o600)
            problem: str | None = None
            try:
                with scratch_server(data, work) as (conninfo, scratch_password):
                    info, _, db = _verify_restored(conninfo, scratch_password)
                    try:
                        if not info["chain_ok"]:
                            problem = f"ланцюжок журналу дій зламаний на записі {info['chain_broken_at']}"
                        elif previous is not None and not accept_history_change:
                            problem = _history_problem(db, info, previous)
                    finally:
                        db.close()
            except (psycopg.Error, OSError) as e:
                raise BackupError(f"пробне відновлення не вдалося ({type(e).__name__})") from None
        waited = 0.0
        missing = _archive_has(out, needed)
        while missing and waited < wal_wait_s:   # архів дописується приймачем: сегмент закривається щонайбільше за archive_timeout
            sleep(5.0)
            waited += 5.0
            missing = _archive_has(out, needed)
        if missing and not problem:
            problem = f"в архіві WAL ще немає сегментів {missing[0]}..{missing[-1]}: копія без них не відновлюється"
        name = "base.tar.age"
        enc.replace(folder / name)
        manifest: Manifest = {"label": label, "file": name, "created": created, "suspect": problem is not None, "problem": problem,
                              "sha256": sha256_of(folder / name), "size": (folder / name).stat().st_size, "recipient": recipient,
                              "start_lsn": start_lsn, "timeline": timeline, "last_wal": last_wal,
                              "audit_rows": info["audit_rows"], "audit_head": info["audit_head"], "rows": info["rows"]}
        (folder / "manifest.json.tmp").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        (folder / "manifest.json.tmp").replace(folder / "manifest.json")
    except BaseException:
        if not (folder / "manifest.json").exists():
            shutil.rmtree(folder, ignore_errors=True)   # недописана копія не лишається в каталозі
        raise
    if problem:
        raise BackupError(f"{problem}. Стан збережено як base/{label}; старі копії не видалено")
    prune_bases(out, keep)
    return manifest


def check_base_fresh(out: Path, max_age_hours: float, now: float | None = None) -> Manifest:
    """Для моніторингу: найновіша базова копія добра, не застаріла, файл цілий."""
    manifests = read_base_manifests(out)
    if not manifests:
        raise BackupError("базових копій немає")
    latest = manifests[-1]
    if latest["suspect"]:
        raise BackupError(f"найновіша базова копія підозріла: {latest.get('problem') or latest['label']}")
    age = ((time.time() if now is None else now) - latest["created"]) / 3600
    if age > max_age_hours:
        raise BackupError(f"найновіша базова копія застаріла: їй {age:.1f} год, межа {max_age_hours:g}")
    path = out / "base" / latest["label"] / latest["file"]
    if not path.is_file() or sha256_of(path) != latest.get("sha256"):
        raise BackupError(f"файл базової копії {latest['label']} відсутній або пошкоджений")
    return latest


def describe(m: dict[str, Any]) -> str:
    return f"base/{m['label']} (з {m['start_lsn']}, лінія {m['timeline']}, {m['size']} байт), записів журналу дій {m['audit_rows']}"
