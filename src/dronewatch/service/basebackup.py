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


def _run(args: list[str], env: dict[str, str], stdin: str | None = None) -> None:
    try:
        done = subprocess.run(args, env=env, input=stdin, capture_output=True, text=True, errors="replace")
    except OSError as e:
        raise BackupError(f"не вдалося запустити {args[0]}: {e.strerror}") from e
    if done.returncode != 0:
        raise BackupError(f"{args[0]} завершився з кодом {done.returncode}: {done.stderr.strip()[-500:]}")


@contextlib.contextmanager
def scratch_server(datadir: Path, work: Path, database: str = "dronewatch") -> Iterator[tuple[str, str]]:
    """Запускає PostgreSQL на розпакованій копії (лише unix-сокет, конфіги наші) і дає (conninfo, пароль) ролі без привілеїв."""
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
        # Роль і право входу створюються в однокористувацькому режимі на template0: суперкористувач НЕ підключається до баз із копії
        # (подієві тригери, налаштування ролей і функції з копії виконувались би з його правами). Каталоги ролей спільні для всіх баз.
        setup = "\n".join([
            f"CREATE ROLE {VERIFY_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '{password}';",
            f"GRANT pg_read_all_data TO {VERIFY_ROLE};",
            f"ALTER ROLE {VERIFY_ROLE} SET statement_timeout = '{STATEMENT_TIMEOUT_S}s';",
            f"GRANT CONNECT ON DATABASE {database} TO {VERIFY_ROLE};", ""])
        _run(["postgres", "--single", "-D", str(datadir), "template0"], env, stdin=setup)
        _run(["pg_ctl", "-D", str(datadir), "-w", "-t", "300", "-l", str(log), "start"], env)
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


def _fetch_base(dsn: str, password: str | None, work: Path) -> Path:
    """pg_basebackup у форматі tar, а не plain: plain кладе табличні простори за їхніми абсолютними шляхами з джерела, тобто будь-де
    на машині копій. У tar вони лежать окремими файлами <oid>.tar у нашому каталозі; такі копії не підтримуються й відхиляються."""
    tars = work / "tar"
    _tool(["pg_basebackup", f"--dbname={dsn}", "-D", str(tars), "-Ft", "-X", "fetch", "-c", "fast", "--no-password"], password)
    extra = sorted(p.name for p in tars.iterdir() if p.name not in ("base.tar", "backup_manifest"))
    if extra or not (tars / "base.tar").is_file():
        what = ", ".join(extra) or "немає base.tar"
        raise BackupError(f"у кластері є власні табличні простори або незвична копія ({what}): не підтримується")
    data = work / "data"
    data.mkdir(mode=0o700)
    _run(["tar", "-xf", str(tars / "base.tar"), "-C", str(data), "--no-same-owner", "--no-same-permissions"], _clean_env())
    (tars / "base.tar").unlink()   # з -X fetch WAL лежить усередині base.tar
    return data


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
            data = _fetch_base(dsn, password, work)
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


SAFE_PATH = re.compile(r"[A-Za-z0-9_./:\\-]+")
RESTORE_SCRIPT = """#!/bin/sh
# restore_command для PITR: розшифровує сегмент WAL (чи файл історії) з архіву. Використання: restore-wal.sh %f %p
f="$1"; p="$2"; tl="$(printf '%s' "$f" | cut -c1-8)"
src="{archive}/$tl/$f.age"
[ -f "$src" ] || src="{archive}/$tl/$f.partial.age"   # відкритий сегмент старої часової лінії, що лишився після перемикання
[ -f "$src" ] || exit 1
exec age --decrypt -i "{key}" -o "$p" "$src"
"""


def _wal_end(out: Path) -> float:
    ends = []
    for meta in (out / "wal").glob("*/*.age.json"):
        try:
            ends.append(float(json.loads(meta.read_text(encoding="utf-8"))["created"]))
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise BackupError(f"пошкоджений опис файлу архіву WAL {meta.name}") from e
    if not ends:
        raise BackupError("архіву WAL немає")
    return max(ends)


def pick_base(out: Path, target: datetime, label: str = "auto") -> Manifest:
    """Базова копія для відновлення на мить target: за міткою, або (auto) найновіша добра, зроблена до цієї миті."""
    good = [m for m in read_base_manifests(out) if not m["suspect"]]
    if label != "auto":
        found = next((m for m in good if m["label"] == label), None)
        if found is None:
            raise BackupError(f"доброї базової копії {label} немає")
        chosen = found
    else:
        earlier = [m for m in good if m["created"] <= target.timestamp()]
        if not earlier:
            raise BackupError("жодна добра базова копія не зроблена до цієї миті")
        chosen = earlier[-1]
    if target.timestamp() < chosen["created"]:
        raise BackupError(f"мить {target.isoformat()} раніше за кінець базової копії {chosen['label']}")
    return chosen


def pitr_restore(out: Path, target: datetime, key_file: Path, into: Path, *, base: str = "auto") -> dict[str, Any]:
    """Збирає каталог даних для відновлення на мить target. Нічого не запускає й не чіпає працюючий кластер.
    Запускати там, де є приватний ключ age (офлайн-машина). Недописаний результат не лишається."""
    if target.tzinfo is None:
        raise BackupError("мить відновлення потрібна з часовим поясом, напр. 2026-12-06T16:30:00Z")
    for p in (out, key_file, into):
        if not SAFE_PATH.fullmatch(str(p.resolve())):
            raise BackupError(f"шлях {p} має символи, яких тут не приймаємо (пробіли, лапки): оберіть простіший")
    if into.exists() and (not into.is_dir() or any(into.iterdir())):
        raise BackupError(f"{into} уже існує й не порожній")
    if not key_file.is_file():
        raise BackupError("файл приватного ключа age не знайдено")
    chosen = pick_base(out, target, base)
    if target.timestamp() > _wal_end(out):
        raise BackupError(f"архів WAL закінчується раніше за {target.isoformat()}: відновити на цю мить неможливо")
    archive = (out / "wal").resolve()
    work = into.with_name(into.name + ".partial")
    if work.exists():
        raise BackupError(f"{work} лишився від попередньої спроби: приберіть його")
    try:
        work.mkdir(parents=True, mode=0o700)
        tar = subprocess.Popen(["tar", "-C", str(work), "-xf", "-"], stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        age = subprocess.Popen(["age", "--decrypt", "-i", str(key_file), str(out / "base" / chosen["label"] / chosen["file"])],
                               stdout=tar.stdin, stderr=subprocess.PIPE)
        assert tar.stdin is not None
        tar.stdin.close()
        age_err = age.communicate()[1]
        tar_err = tar.stderr.read() if tar.stderr else b""
        if age.returncode != 0 or tar.wait() != 0:
            raise BackupError(f"розшифрувати базову копію не вдалось: {(age_err + tar_err).decode(errors='replace').strip()[-300:]}")
        script = into.with_name(into.name + "-restore-wal.sh")
        script.write_text(RESTORE_SCRIPT.format(archive=archive, key=key_file.resolve()), encoding="utf-8")
        script.chmod(0o700)
        for stale in ("postgresql.conf", "postgresql.auto.conf", "pg_hba.conf", "pg_ident.conf", "postmaster.pid", "standby.signal"):
            (work / stale).unlink(missing_ok=True)
        (work / "postgresql.conf").write_text(
            "listen_addresses = ''\nunix_socket_directories = '/tmp'\nssl = off\narchive_mode = off\nshared_preload_libraries = ''\n"
            "hot_standby = off\n", encoding="utf-8")
        when = target.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S+00")
        (work / "postgresql.auto.conf").write_text(
            f"restore_command = '{script} %f %p'\nrecovery_target_time = '{when}'\nrecovery_target_action = 'promote'\n"
            "recovery_target_timeline = 'latest'\n", encoding="utf-8")
        (work / "pg_hba.conf").write_text("local all all peer\n", encoding="utf-8")
        (work / "pg_ident.conf").write_text("", encoding="utf-8")
        (work / "recovery.signal").write_text("", encoding="utf-8")
        work.chmod(0o700)
        work.rename(into)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        if "script" in locals():
            script.unlink(missing_ok=True)
        raise
    return {"base": chosen["label"], "target": when, "datadir": str(into), "script": str(script),
            "start": f"pg_ctl -D {into} -o \"-c unix_socket_directories=/tmp\" -w start"}
