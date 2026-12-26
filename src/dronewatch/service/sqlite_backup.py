"""Резервна копія бази SQLite, поки сервіс працює (`dronewatch-backup run --db`).

Просте копіювання файлу живої бази дає зіпсовану копію. `Connection.backup()` теж не годиться: за один крок він тримає замок
увесь час копіювання (хвилину на гігабайти), і записи сервісу падають із «database is locked», а малими кроками починає спочатку
після кожного чужого запису, тобто не закінчується ніколи. Тому тут дві частини:

1. Усе, крім записів відтворення: одна транзакція, отже один стан бази. Це малі рядки (сервіс чекав щонайбільше 1,4 с на базі
   1 ГБ); довше за SNAPSHOT_LIMIT_S замок не тримаємо, а відпускаємо й пробуємо ще раз.
2. Записи відтворення (майже весь обсяг файлу): малими шматками з паузами, лише до рядка, що був останнім у мить 1.

Далі як у PostgreSQL: перевірка копії, журнал продовжує попередній, шифрування age."""
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from dronewatch.service import backup
from dronewatch.service.backup import BackupError, Manifest
from dronewatch.service.store import SqliteStore

REQUIRED_TABLES = ("incidents", "incident_reviews", "audit_log")
BULK = "incident_replays"
SNAPSHOT_LIMIT_S = 2.0   # сервіс чекає на замок 5 с (типове для sqlite3), потім його запис падає
SNAPSHOT_TRIES = 5       # перша спроба прогріває кеш диска, наступні швидші
RETRY_PAUSE_S = 2.0
CHUNK_S = 0.05           # бажана тривалість шматка записів відтворення
RESERVE_BYTES = 200 * 2**20   # стільки місця мусить лишитись сервісу: повний диск зупинив би запис тривог


class _LockTooLong(Exception):
    pass


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _free(path: Path) -> int:
    return shutil.disk_usage(path).free


def _need_room(path: Path, need: int) -> None:
    if _free(path) < need + RESERVE_BYTES:
        raise BackupError(f"замало місця в {path}: треба {(need + RESERVE_BYTES) // 2**20} МБ")


def _open_copy(source: Path, target: Path) -> sqlite3.Connection:
    """Нова база `main` і джерело `src` лише для читання. Копія тимчасова: журнал і fsync їй не потрібні."""
    conn = sqlite3.connect(target.as_uri(), uri=True, isolation_level=None, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("ATTACH ? AS src", (f"{source.resolve().as_uri()}?mode=ro",))
    except BaseException:
        conn.close()
        raise
    return conn


def _snapshot(conn: sqlite3.Connection) -> tuple[list[str], int | None]:
    """Мить копії: усі таблиці, крім BULK, в одній транзакції. (індекси й тригери на потім, останній рядок BULK або None)."""
    started = time.monotonic()
    conn.set_progress_handler(lambda: time.monotonic() - started > SNAPSHOT_LIMIT_S, 1000)
    try:
        conn.execute("BEGIN")
        schema = conn.execute("SELECT type, name, sql FROM src.sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' "
                              "ESCAPE '\\'").fetchall()
        tables = [(name, sql) for kind, name, sql in schema if kind == "table"]
        last = None
        for name, sql in tables:
            conn.execute(sql)
            if name == BULK:
                last = conn.execute(f"SELECT max(rowid) FROM src.{_q(name)}").fetchone()[0]
            else:
                conn.execute(f"INSERT INTO main.{_q(name)} SELECT * FROM src.{_q(name)}")
        if conn.execute("SELECT 1 FROM src.sqlite_master WHERE name = 'sqlite_sequence'").fetchone():
            conn.execute("DELETE FROM main.sqlite_sequence")   # лічильники: за ними видно стертий кінець журналу
            conn.execute("INSERT INTO main.sqlite_sequence SELECT * FROM src.sqlite_sequence")
        version = int(conn.execute("PRAGMA src.user_version").fetchone()[0])
        conn.execute("COMMIT")
    except sqlite3.OperationalError as e:
        if e.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
            raise _LockTooLong from None
        raise
    finally:
        conn.set_progress_handler(None, 0)
    conn.execute(f"PRAGMA main.user_version = {version}")
    return [sql for kind, _, sql in schema if kind != "table"], last


def _copy_bulk(conn: sqlite3.Connection, table: str, last: int) -> None:
    """Рядки до `last` шматками. Кожен запит окремий, тож між ними сервіс пише вільно; стерте тим часом просто не потрапить у копію."""
    name, done, size = _q(table), None, 20
    while True:
        started = time.monotonic()
        lower = "" if done is None else f"rowid > {done} AND "
        upto = conn.execute(f"SELECT max(rowid) FROM (SELECT rowid FROM src.{name} WHERE {lower}rowid <= {last} "
                            f"ORDER BY rowid LIMIT {size})").fetchone()[0]
        if upto is None:
            return
        conn.execute(f"INSERT INTO main.{name} SELECT * FROM src.{name} WHERE {lower}rowid <= {upto}")
        done, took = upto, time.monotonic() - started
        size = max(1, size // 2) if took > CHUNK_S else min(1000, size * 2) if took < CHUNK_S / 4 else size
        time.sleep(max(0.002, took))   # щонайменше половину часу база вільна


def copy_live(source: Path, target: Path, *, replays: bool = True) -> None:
    """Узгоджена копія `source` у новий файл `target`, поки інший процес пише в `source`."""
    for attempt in range(SNAPSHOT_TRIES):
        if attempt:
            time.sleep(RETRY_PAUSE_S)
        target.unlink(missing_ok=True)
        conn = _open_copy(source, target)
        try:
            later, last = _snapshot(conn)
            if replays and last is not None:
                _copy_bulk(conn, BULK, last)
            conn.execute("DETACH src")
            for sql in later:   # після даних: так швидше, і тригери журналу не заважають його заповнити
                conn.execute(sql)
            return
        except _LockTooLong:
            continue
        finally:
            conn.close()
    raise BackupError(f"мить копії не вклалась у {SNAPSHOT_LIMIT_S:g} с за {SNAPSHOT_TRIES} спроб: далі тримати замок не можна, "
                      "бо сервіс не зможе записати тривогу. Повторіть, коли диск вільніший")


def _inspect(plain: Path, previous: Manifest | None, accept_history_change: bool) -> tuple[Manifest, str | None]:
    db = SqliteStore(str(plain)).connect(readonly=True)
    try:
        found = db.execute("PRAGMA integrity_check(1)").fetchone()[0]
        if found != "ok":
            raise BackupError(f"копія не пройшла перевірку цілісності: {found}")
        info, _ = backup.copy_facts(db, REQUIRED_TABLES)
        return info, backup.copy_problem(db, info, previous, accept_history_change)
    finally:
        db.close()


def run_sqlite_backup(source: Path, out: Path, recipient: str, *, keep: int = 14, replays: bool = True,
                      work_dir: Path | None = None, accept_history_change: bool = False) -> Manifest:
    """Робить, перевіряє, шифрує й зберігає одну копію. `work_dir`: де на час роботи лежить НЕзашифрована копія."""
    if not source.is_file():
        raise BackupError(f"файлу бази немає: {source}")
    previous = backup.begin(out, recipient, keep, "sqlite")
    created = time.time()
    try:
        with tempfile.TemporaryDirectory(prefix="dw-backup-", dir=work_dir) as tmp:   # 0700
            size = source.stat().st_size if replays else 0
            _need_room(Path(tmp), size)
            _need_room(out, size)
            plain = Path(tmp).resolve() / "copy.db"
            copy_live(source, plain, replays=replays)
            info, problem = _inspect(plain, previous, accept_history_change)
            _need_room(out, plain.stat().st_size)
            manifest = backup.save_copy(plain, out, recipient, created, "sqlite", {**info, "replays": replays}, problem)
    except sqlite3.Error as e:
        raise BackupError(f"не вдалося скопіювати базу: {e}") from e
    except OSError as e:
        raise BackupError(f"не вдалося записати копію: {e.strerror or type(e).__name__}") from e
    backup.prune(out, keep)
    return manifest
