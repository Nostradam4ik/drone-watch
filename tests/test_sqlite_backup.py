"""Резервні копії SQLite: копія живої бази не заважає сервісу, зараховується лише після перевірки, журнал продовжує попередній.

Справжнє шифрування перевіряє останній тест (потрібні age й age-keygen, DW_REQUIRE_BACKUP=1 робить пропуск збоєм); решта бере
підставну програму замість age, тож працює і на Windows."""
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

from dronewatch.service import backup, sqlite_backup
from dronewatch.service.audit import AuditEntry, AuditLog
from dronewatch.service.schema import ensure_replay_schema, ensure_schema
from dronewatch.service.store import as_db

E = AuditEntry(user="alice", role="admin", action="layout_save", target="sensors=3", result="ok", ip="127.0.0.1")
RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"   # приклад із документації age


class Source:
    def __init__(self, tmp_path: Path) -> None:
        self.path, self.out, self.work = tmp_path / "incidents.db", tmp_path / "copies", tmp_path / "work"
        self.work.mkdir()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.db = as_db(self.conn)
        ensure_schema(self.db)
        ensure_replay_schema(self.db)
        self.log = AuditLog(self.db, threading.Lock())
        for _ in range(3):
            self.log.append(E)
        for _ in range(5):
            self.alert()

    def alert(self, size: int = 2000) -> int:
        n = self.conn.execute("INSERT INTO incidents (ts, level, zone) VALUES (?, 'CRITICAL', 'z')", (time.time(),)).lastrowid
        self.conn.execute("INSERT INTO incident_replays VALUES (?, ?, 1, ?)", (n, time.time(), os.urandom(size)))
        self.conn.commit()
        return int(n or 0)

    def run(self, **kw):
        kw = {"keep": 3, "work_dir": self.work, **kw}
        return sqlite_backup.run_sqlite_backup(self.path, self.out, RECIPIENT, **kw)

    def tamper(self, *statements: str) -> None:
        """Зловмисник із доступом до файлу: знімає тригери, міняє журнал, вертає тригери."""
        triggers = self.conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall()
        for name, _ in triggers:
            self.conn.execute(f"DROP TRIGGER {name}")
        for s in statements:
            self.conn.execute(s)
        for _, sql in triggers:
            self.conn.execute(sql)
        self.conn.commit()


@pytest.fixture
def src(tmp_path, monkeypatch):
    def fake_tool(args, password=None):
        assert args[0] == "age" and args[args.index("--recipient") + 1] == RECIPIENT
        target = next(a for a in args if a.startswith("--output=")).removeprefix("--output=")
        shutil.copyfile(args[-1], target)

    monkeypatch.setattr(backup, "_tool", fake_tool)
    source = Source(tmp_path)
    yield source
    source.conn.close()


def leftovers(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if not p.is_dir()]


def dump(conn: sqlite3.Connection) -> list[str]:
    return list(conn.iterdump())


def opened(src: Source, manifest) -> sqlite3.Connection:
    return sqlite3.connect(src.out / manifest["file"])


def test_the_copy_holds_everything_the_database_holds(src):
    src.conn.execute("CREATE INDEX extra ON incidents (ts)")
    src.conn.execute("DELETE FROM incidents WHERE id = 5")   # лічильник AUTOINCREMENT памʼятає більше, ніж є рядків
    src.conn.execute("PRAGMA user_version = 7")
    src.conn.commit()
    m = src.run()
    copy = opened(src, m)
    assert sorted(dump(copy)) == sorted(dump(src.conn))
    everything = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
    assert copy.execute(everything).fetchall() == src.conn.execute(everything).fetchall()
    assert copy.execute("SELECT * FROM sqlite_sequence ORDER BY name").fetchall() == \
        src.conn.execute("SELECT * FROM sqlite_sequence ORDER BY name").fetchall()
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 7
    with pytest.raises(sqlite3.Error):   # незмінність журналу є і в копії
        copy.execute("DELETE FROM audit_log")
    copy.close()
    assert not m["suspect"] and m["engine"] == "sqlite" and m["audit_rows"] == 3 and m["rows"]["incidents"] == 4
    assert backup.check_fresh(src.out, 1)["file"] == m["file"]


def test_nothing_readable_is_left_behind(src):
    src.run()
    assert leftovers(src.work) == []
    assert sorted(p.suffix for p in src.out.iterdir()) == [".age", ".json"]


def test_a_service_writing_all_the_time_is_never_blocked_for_long(src):
    """Сервіс пише без упину: копія мусить і закінчитись, і не тримати його."""
    for _ in range(400):
        src.alert(12000)
    waits, stop, failed = [], threading.Event(), []

    def service() -> None:
        conn = sqlite3.connect(src.path, timeout=5)
        while not stop.is_set():
            t = time.perf_counter()
            try:
                conn.execute("INSERT INTO incidents (ts, level, zone) VALUES (1, 'WARNING', 'live')")
                conn.commit()
            except sqlite3.Error as e:
                failed.append(e)
            waits.append(time.perf_counter() - t)
            time.sleep(0.002)
        conn.close()

    t = threading.Thread(target=service)
    t.start()
    try:
        m = src.run()
    finally:
        stop.set()
        t.join()
    assert not failed and max(waits) < 2.0 and not m["suspect"]
    copy = opened(src, m)
    assert copy.execute("SELECT count(*) FROM incident_replays").fetchone()[0] == 405
    copy.close()


def between_phases(monkeypatch, action) -> None:
    """Робить `action` після миті копії, але до копіювання записів відтворення."""
    real = sqlite_backup._copy_bulk

    def later(*args, **kw):
        action()
        return real(*args, **kw)

    monkeypatch.setattr(sqlite_backup, "_copy_bulk", later)


def test_alerts_raised_during_the_copy_are_not_half_in_it(src, monkeypatch):
    """Тривога, що зʼявилась після миті копії, не лишає в копії запису відтворення без самої тривоги."""
    between_phases(monkeypatch, src.alert)
    copy = opened(src, src.run())
    assert copy.execute("SELECT count(*) FROM incidents").fetchone()[0] == 5
    assert copy.execute("SELECT count(*) FROM incident_replays").fetchone()[0] == 5
    copy.close()


def test_a_reused_row_number_does_not_bring_a_foreign_replay(src, monkeypatch):
    """Застарілі записи стерто, і новий запис дістав звільнений rowid. Після відновлення номер його тривоги дістанеться іншій."""
    def purge_then_alert() -> None:
        src.conn.execute("DELETE FROM incident_replays")
        src.conn.commit()
        assert src.alert() == 6

    between_phases(monkeypatch, purge_then_alert)
    copy = opened(src, src.run())
    assert copy.execute("SELECT count(*) FROM incident_replays").fetchone()[0] == 0
    copy.close()


def test_replays_of_deleted_alerts_stay_as_evidence(src):
    src.conn.execute("DELETE FROM incidents WHERE id = 5")
    src.conn.commit()
    copy = opened(src, src.run())
    assert copy.execute("SELECT count(*) FROM incident_replays").fetchone()[0] == 5
    copy.close()


def test_a_table_the_service_cannot_write_to_gives_no_copy(src):
    src.conn.execute("ALTER TABLE incidents RENAME COLUMN ts TO bad_ts")
    src.conn.commit()
    with pytest.raises(backup.BackupError, match="incidents"):
        src.run()
    assert [m["suspect"] for m in backup.read_manifests(src.out)] == [True]   # стан лишається як доказ, але не як добра копія


def test_a_broken_table_does_not_hide_a_forged_journal(src):
    """Хто підробив журнал, міг би ще й зламати таблицю, щоб доказ не зберігся."""
    src.run()
    src.tamper("UPDATE audit_log SET target = 'sensors=0' WHERE id = 2")
    src.conn.execute("ALTER TABLE incidents RENAME COLUMN ts TO bad_ts")
    src.conn.commit()
    with pytest.raises(backup.BackupError, match="ланцюжок"):
        src.run()
    assert len(list(src.out.glob("*-suspect.dump.age"))) == 1


RUN = "run-0123456789abcdef"


def work_area(src: Source) -> Path:
    src.run()
    return src.work / sqlite_backup.WORK_AREA


def abandoned(area: Path, run: str = RUN) -> tuple[Path, Path]:
    copy, lock = area / f"{run}.db", area / f"{run}.lock"
    copy.write_text("secret")
    lock.write_bytes(sqlite_backup.LOCK_MARK)
    return copy, lock


def test_an_abandoned_run_is_removed(src):
    copy, lock = abandoned(work_area(src))
    src.run()
    assert not copy.exists() and not lock.exists()


def test_cleanup_never_touches_what_is_not_an_abandoned_run(src):
    """Файли без замка, з чужим замком чи з іншою назвою можуть бути чиїмись: стирати їх не можна."""
    area = work_area(src)
    no_lock = area / "run-aaaaaaaaaaaaaaaa.db"
    no_lock.write_text("x")
    foreign, foreign_lock = abandoned(area, "run-bbbbbbbbbbbbbbbb")
    foreign_lock.write_bytes(b"not ours")
    named = abandoned(area, "run-exports")
    outside = abandoned(src.work)
    folder = area / RUN
    folder.mkdir()
    (folder / "keep.txt").write_text("x")
    src.run()
    assert all(f.exists() for f in (no_lock, foreign, foreign_lock, *named, *outside, folder / "keep.txt"))


def link_folder(link: Path, target: Path) -> None:
    """Посилання на каталог; на Windows junction, бо для нього не треба особливих прав."""
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target)


def test_a_link_never_leads_cleanup_to_other_files(src, tmp_path):
    area = work_area(src)
    victim = tmp_path / "victim"
    victim.mkdir()
    victims = [victim / "copy.db", *abandoned(victim)]
    victims[0].write_text("x")
    abandoned(area)[0].unlink()
    link_folder(area / f"{RUN}.db", victim)   # замість копії
    link_folder(area / RUN, victim)           # каталог запуску, як у попередній версії
    src.run()
    assert all(f.exists() for f in victims)
    for f in area.iterdir():
        f.rmdir() if sys.platform == "win32" and f.is_junction() else f.unlink()
    area.rmdir()
    link_folder(area, victim)                 # замість усього робочого каталогу
    with pytest.raises(backup.BackupError, match="робочий каталог"):
        src.run()
    assert all(f.exists() for f in victims)


@pytest.mark.skipif(sys.platform == "win32", reason="символьні посилання потребують прав на Windows")
def test_a_linked_lock_is_not_opened(src, tmp_path):
    area = work_area(src)
    copy, lock = abandoned(area)
    lock.replace(tmp_path / "elsewhere")
    lock.symlink_to(tmp_path / "elsewhere")
    src.run()
    assert copy.exists() and (tmp_path / "elsewhere").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="права POSIX")
def test_a_work_folder_open_to_others_is_refused(src):
    area = work_area(src)
    area.chmod(0o750)
    with pytest.raises(backup.BackupError, match="робочий каталог"):
        src.run()
    area.chmod(0o700)
    src.work.chmod(0o777)
    with pytest.raises(backup.BackupError, match="можуть писати інші"):
        src.run()
    src.work.chmod(0o770)   # запис для групи: так само чужий
    with pytest.raises(backup.BackupError, match="можуть писати інші"):
        src.run()
    src.work.chmod(0o1777)   # як /tmp: чуже там не перейменувати
    src.run()


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() != 0, reason="змінити власника може лише root")
def test_a_sticky_folder_of_another_user_is_refused(src):
    """Липкий біт не стримує власника каталогу: той перейменує в ньому будь-що."""
    src.work.chmod(0o1777)
    os.chown(src.work, 12345, -1)
    with pytest.raises(backup.BackupError, match="можуть писати інші"):
        src.run()


@pytest.mark.skipif(sys.platform == "win32", reason="права POSIX")
def test_folders_above_the_work_folder_are_checked_too(src, tmp_path):
    """Хто може перейменувати будь-який каталог на шляху, той підсуне свій файл під назвою нашої копії."""
    outer = tmp_path / "outer"
    src.work = outer / "middle" / "work"
    src.work.mkdir(parents=True)
    src.run()
    outer.chmod(0o777)
    with pytest.raises(backup.BackupError, match=f"{outer} "):
        src.run()
    outer.chmod(0o1777)
    src.run()


@pytest.mark.skipif(sys.platform == "win32", reason="права POSIX")
def test_a_link_planted_after_the_path_was_resolved_is_refused(src, tmp_path, monkeypatch):
    real = Path.resolve

    def then_swap(self, *args, **kw):
        path = real(self, *args, **kw)
        if self == src.work and not src.work.is_symlink():
            src.work.rename(tmp_path / "moved")
            src.work.symlink_to(tmp_path / "moved")
        return path

    monkeypatch.setattr(Path, "resolve", then_swap)
    with pytest.raises(backup.BackupError, match="можуть писати інші"):
        src.run()


def test_a_copy_that_could_not_be_removed_is_removed_next_time(src, monkeypatch):
    """Windows не дає стерти файл, поки його хтось читає (антивірус). Без замка цей залишок уже ніхто б не впізнав."""
    area = work_area(src)
    real = os.unlink

    def busy(path, *args, **kw):
        if str(path).endswith(".db"):
            raise PermissionError(13, "зайнято")
        real(path, *args, **kw)

    monkeypatch.setattr(sqlite_backup, "UNLINK_PAUSE_S", 0.0)
    with monkeypatch.context() as m:
        m.setattr(os, "unlink", busy)
        with pytest.raises(backup.BackupError, match="незашифрован"):   # мовчати про відкриту копію не можна
            src.run()
    assert sorted(p.suffix for p in area.iterdir()) == [".db", ".lock"]
    src.run()
    assert list(area.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="відкритий файл не стирається лише у Windows")
def test_an_open_handle_does_not_leave_the_copy_forever(src, monkeypatch):
    monkeypatch.setattr(sqlite_backup, "UNLINK_PAUSE_S", 0.0)
    held = []

    def leave_open() -> None:
        with sqlite_backup._workspace(src.work) as copy:
            copy.write_text("secret")
            held.append((copy, copy.open("rb")))

    with pytest.raises(backup.BackupError, match="незашифрован"):
        leave_open()
    copy, handle = held[0]
    handle.close()
    assert copy.exists()
    with sqlite_backup._workspace(src.work):
        assert not copy.exists()


def test_an_old_copy_that_cannot_be_removed_fails_the_run(src, monkeypatch):
    """Нова копія добра й лишається, але «успіх» сховав би, що стара незашифрована копія й далі лежить."""
    copy, lock = abandoned(work_area(src))
    real = os.unlink

    def busy(path, *args, **kw):
        if Path(path).name == copy.name:
            raise PermissionError(13, "зайнято")
        real(path, *args, **kw)

    monkeypatch.setattr(sqlite_backup, "UNLINK_PAUSE_S", 0.0)
    with monkeypatch.context() as m:
        m.setattr(os, "unlink", busy)
        before = len(backup.read_manifests(src.out))
        with pytest.raises(backup.BackupError, match=copy.name):
            src.run()
        assert len(backup.read_manifests(src.out)) == before + 1
        for _ in range(4):   # старі добрі копії прибираються й тоді, інакше диск заповнився б
            with pytest.raises(backup.BackupError):
                src.run()
        assert len(backup.read_manifests(src.out)) == 3
    assert copy.exists() and lock.exists()
    src.run()
    assert not copy.exists() and not lock.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows не дає перейменувати каталог з відкритим файлом")
@pytest.mark.parametrize("step", ["_take_snapshot", "_inspect"])
def test_a_replaced_work_folder_leaves_no_copy_behind(src, monkeypatch, step):
    area = work_area(src)
    real = getattr(sqlite_backup, step)

    def swap(*args, **kw):
        result = real(*args, **kw)
        area.rename(src.work / "previous")
        area.mkdir(0o700)
        return result

    monkeypatch.setattr(sqlite_backup, step, swap)
    if step == "_inspect":   # підставна програма замість age читає копію за шляхом, як і справжня
        monkeypatch.setattr(backup, "_tool", lambda args, password=None: Path(args[-1]).read_bytes())
    with pytest.raises(backup.BackupError):
        src.run()
    assert leftovers(src.work) == []


def test_the_reason_of_a_failure_is_not_hidden_by_a_failed_cleanup(src, monkeypatch, capsys):
    monkeypatch.setattr(sqlite_backup, "UNLINK_PAUSE_S", 0.0)
    monkeypatch.setattr(sqlite_backup, "_unlink", lambda *_: (_ for _ in ()).throw(PermissionError(13, "зайнято")))
    with pytest.raises(backup.BackupError, match="перша причина"), sqlite_backup._workspace(src.work):
        raise backup.BackupError("перша причина")
    assert "незашифрован" in capsys.readouterr().err


def test_a_name_collision_does_not_delete_the_other_lock(src, monkeypatch):
    area = work_area(src)
    lock = area / f"{RUN}.lock"
    lock.write_bytes(b"somebody else")
    monkeypatch.setattr(sqlite_backup.secrets, "token_hex", lambda _n: RUN.removeprefix("run-"))
    with pytest.raises(backup.BackupError):
        src.run()
    assert lock.read_bytes() == b"somebody else"
    lock.unlink()
    copy = area / f"{RUN}.db"
    copy.write_text("somebody else")
    with pytest.raises(backup.BackupError):
        src.run()
    assert copy.read_text() == "somebody else" and not lock.exists()


def test_copies_may_lie_next_to_the_work_folder(src):
    src.out = src.work / "dw-sqlite-exports"
    first = src.run()
    src.run()
    assert (src.out / first["file"]).exists()


@pytest.mark.parametrize("key", ["BIGINT PRIMARY KEY NOT NULL", "BIGINT PRIMARY KEY", "INTEGER PRIMARY KEY"])
@pytest.mark.parametrize("table", ["incidents", "incident_reviews"])
def test_a_table_that_does_not_number_its_rows_is_suspect(src, table, key):
    """Сервіс номера не передає: його дає база, і номер стертої тривоги не має повернутись (AUTOINCREMENT)."""
    sql = src.conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
    changed = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", key).replace(f"TABLE {table}", "TABLE fresh")
    assert changed.count(key) == 1
    src.conn.execute(changed)
    src.conn.execute(f"INSERT INTO fresh SELECT * FROM {table}")
    src.conn.execute(f"DROP TABLE {table}")
    src.conn.execute(f"ALTER TABLE fresh RENAME TO {table}")
    src.conn.commit()
    with pytest.raises(backup.BackupError, match=table):
        src.run()


def test_a_table_that_refuses_a_critical_alert_is_suspect(src):
    src.conn.execute("CREATE TRIGGER mute BEFORE INSERT ON incidents WHEN NEW.level = 'CRITICAL' BEGIN SELECT RAISE(ABORT, 'no'); END")
    src.conn.commit()
    with pytest.raises(backup.BackupError, match="incidents"):
        src.run()


def test_a_journal_that_refuses_new_entries_is_suspect(src):
    src.conn.execute("CREATE TRIGGER mute BEFORE INSERT ON audit_log BEGIN SELECT RAISE(ABORT, 'no'); END")
    src.conn.commit()
    with pytest.raises(backup.BackupError, match="журнал дій"):
        src.run()
    assert [m["suspect"] for m in backup.read_manifests(src.out)] == [True]


def test_a_database_from_an_older_version_is_accepted(src):
    """Нових колонок ще нема: сервіс додасть їх сам, коли стартує на відновленій базі."""
    src.conn.execute("ALTER TABLE incidents DROP COLUMN failover")
    src.conn.commit()
    assert not src.run()["suspect"]


def test_plaintext_of_a_killed_run_is_removed_but_a_running_one_is_kept(src):
    code = ("import sys, time; from pathlib import Path; from dronewatch.service import sqlite_backup as b\n"
            "with b._workspace(Path(sys.argv[1])) as d:\n"
            "    d.write_text('secret'); print(d, flush=True); time.sleep(120)")
    runs = [subprocess.Popen([sys.executable, "-c", code, str(src.work)], stdout=subprocess.PIPE, text=True) for _ in range(2)]
    try:
        killed, alive = [Path(p.stdout.readline().strip()) for p in runs]
        runs[0].kill()
        runs[0].wait()
        assert killed.exists()
        src.run()
        assert not killed.exists() and alive.exists()
    finally:
        for p in runs:
            p.kill()
            p.wait()
            p.stdout.close()


def test_a_slow_backup_disk_does_not_keep_the_database_locked(src, monkeypatch):
    """Поки копія пишеться на свій диск, база вже вільна: інакше повільний диск копій зупиняв би запис тривог."""
    seen = []

    def write_now(*_args) -> None:
        conn = sqlite3.connect(src.path, timeout=0)
        conn.execute("INSERT INTO incidents (ts, level, zone) VALUES (1, 'WARNING', 'live')")
        conn.commit()
        conn.close()
        seen.append(1)

    monkeypatch.setattr(sqlite_backup, "_before_write", write_now)
    src.run()
    assert len(seen) >= 2   # і мить копії, і шматки записів відтворення


def test_the_lock_is_given_up_when_the_snapshot_takes_too_long(src, monkeypatch):
    for _ in range(300):
        src.conn.execute("INSERT INTO incidents (ts) SELECT ts FROM incidents LIMIT 100")
    src.conn.commit()
    monkeypatch.setattr(sqlite_backup, "SNAPSHOT_LIMIT_S", 0.0)
    monkeypatch.setattr(sqlite_backup, "RETRY_PAUSE_S", 0.0)
    with pytest.raises(backup.BackupError, match="замок"):
        src.run()
    assert leftovers(src.work) == [] and backup.read_manifests(src.out) == []
    src.alert()   # замка не лишилось


def test_without_replays_keeps_the_table_but_not_its_rows(src):
    m = src.run(replays=False)
    copy = opened(src, m)
    assert m["replays"] is False and copy.execute("SELECT count(*) FROM incident_replays").fetchone()[0] == 0
    assert copy.execute("SELECT count(*) FROM incidents").fetchone()[0] == 5
    copy.close()


def test_a_broken_journal_chain_is_kept_as_evidence_and_old_copies_survive(src):
    good = [src.run(keep=2), src.run(keep=2)]
    src.tamper("UPDATE audit_log SET target = 'sensors=0' WHERE id = 2")
    with pytest.raises(backup.BackupError, match="ланцюжок"):
        src.run(keep=2)
    with pytest.raises(backup.BackupError, match="ланцюжок"):   # зламаний ланцюжок прийняти не можна
        src.run(keep=2, accept_history_change=True)
    assert all((src.out / m["file"]).exists() for m in good)
    assert len(list(src.out.glob("*-suspect.dump.age"))) == 2


def test_a_journal_truncated_consistently_is_caught_against_the_previous_copy(src):
    src.run()
    src.tamper("DELETE FROM audit_log WHERE id = 3", "UPDATE sqlite_sequence SET seq = 2 WHERE name = 'audit_log'")
    assert src.log.verify().ok
    for _ in range(2):
        with pytest.raises(backup.BackupError, match="попередньої копії"):
            src.run()
    with pytest.raises(backup.BackupError, match="підозріл"):
        backup.check_fresh(src.out, 24)
    assert not src.run(accept_history_change=True)["suspect"]


def test_lost_alerts_are_caught_against_the_previous_copy(src):
    src.run()
    src.conn.execute("DELETE FROM incidents WHERE id > 2")
    src.conn.commit()
    with pytest.raises(backup.BackupError, match="incidents"):
        src.run()


def test_a_damaged_database_gives_no_copy(src):
    for _ in range(50):
        src.alert(9000)
    good = src.run()
    src.conn.close()
    data = bytearray(src.path.read_bytes())
    data[8192:len(data) // 2] = b"\xff" * (len(data) // 2 - 8192)
    src.path.write_bytes(data)
    with pytest.raises(backup.BackupError):
        src.run()
    assert [m["file"] for m in backup.read_manifests(src.out)] == [good["file"]] and leftovers(src.work) == []


def test_a_file_that_is_not_the_service_database_is_refused(src, tmp_path):
    other = tmp_path / "other.db"
    c = sqlite3.connect(other)
    c.execute("CREATE TABLE t (x)")
    c.close()
    with pytest.raises(backup.BackupError, match="немає таблиць"):
        sqlite_backup.run_sqlite_backup(other, src.out, RECIPIENT, work_dir=src.work)
    with pytest.raises(backup.BackupError, match="немає"):
        sqlite_backup.run_sqlite_backup(tmp_path / "absent.db", src.out, RECIPIENT, work_dir=src.work)
    assert not (tmp_path / "absent.db").exists()


def test_a_nearly_full_disk_stops_the_copy_before_the_service_runs_out(src, monkeypatch):
    monkeypatch.setattr(sqlite_backup, "_free", lambda path: sqlite_backup.RESERVE_BYTES)
    with pytest.raises(backup.BackupError, match="місця"):
        src.run()
    assert leftovers(src.work) == []


def test_room_is_checked_without_replays_too(src, monkeypatch):
    """Навіть малу копію не пишемо, якщо місця лишилось лише сервісу."""
    written = []
    monkeypatch.setattr(sqlite_backup, "_free", lambda path: sqlite_backup.RESERVE_BYTES + 1024)
    monkeypatch.setattr(sqlite_backup, "_before_write", lambda *_: written.append(1))
    with pytest.raises(backup.BackupError, match="місця"):
        src.run(replays=False)
    assert written == [] and leftovers(src.work) == []


def test_copying_stops_when_the_disk_fills_up_meanwhile(src, monkeypatch):
    room = iter([10**12] * 3)
    monkeypatch.setattr(sqlite_backup, "_free", lambda path: next(room, 0))
    with pytest.raises(backup.BackupError, match="місця"):
        src.run()
    assert leftovers(src.work) == [] and backup.read_manifests(src.out) == []


def test_a_big_chunk_does_not_eat_the_reserve(src, monkeypatch):
    """Місце рахується разом зі шматком, який зараз запишемо, а не після нього."""
    src.alert(2**20)
    sizes = []
    room = {"total": 10**12}

    def written() -> int:
        return sum(p.stat().st_size for p in src.work.rglob("run-*.db"))

    def free(path: Path) -> int:
        sizes.append(written())
        return room["total"] - written()

    def squeeze() -> None:   # поки ми читали, диск зайняв хтось інший
        room["total"] = sqlite_backup.RESERVE_BYTES + 65536 + written()

    monkeypatch.setattr(sqlite_backup, "_free", free)
    between_phases(monkeypatch, squeeze)
    with pytest.raises(backup.BackupError, match="місця"):
        src.run()
    assert max(sizes) < 2**20 and leftovers(src.work) == []


def test_copies_of_two_kinds_do_not_share_a_folder(src):
    m = src.run()
    meta = src.out / (m["file"] + ".json")
    meta.write_text(meta.read_text(encoding="utf-8").replace('"sqlite"', '"postgres"'), encoding="utf-8")
    with pytest.raises(backup.BackupError, match="окремий каталог"):
        src.run()


def test_failed_encryption_leaves_no_copy(src, monkeypatch):
    def broken(args, password=None):
        raise backup.BackupError("age завершився з кодом 1")

    monkeypatch.setattr(backup, "_tool", broken)
    with pytest.raises(backup.BackupError, match="age"):
        src.run()
    assert list(src.out.iterdir()) == [] and leftovers(src.work) == []


def test_command_line(src, capsys, monkeypatch):
    common = ["--out", str(src.out), "--recipient", RECIPIENT]
    assert backup.main(["run", "--db", str(src.path), "--work-dir", str(src.work), *common]) == 0
    assert "OK" in capsys.readouterr().out
    assert backup.main(["check", "--out", str(src.out)]) == 0
    assert backup.main(["run", "--db", str(src.path) + ".no", *common]) == 1
    capsys.readouterr()
    for wrong in (["--db", str(src.path), "--scratch-dsn", "postgresql:///x"],              # опція іншого виду копій
                  ["--dsn", "postgresql://u@h/d?sslmode=verify-full"],                      # без --scratch-dsn
                  ["--dsn", "postgresql://u@h/d?sslmode=verify-full", "--scratch-dsn", "x", "--without-replays"]):
        assert backup.main(["run", *wrong, *common]) == 2
        assert "Помилка налаштування" in capsys.readouterr().out
    assert backup.main(["run", "--db", str(src.path), "--out", str(src.out), "--recipient", "AGE-SECRET-KEY-1ABC"]) == 2
    assert "SECRET" not in capsys.readouterr().out


def test_the_backup_container_cannot_touch_the_live_database():
    root = Path(__file__).resolve().parent.parent
    services = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    box = services["db-backup"]
    assert box["profiles"] == ["backup"] and box["build"]["target"] == "backup" and "ports" not in box
    assert "incidents:/data:ro" in box["volumes"] and box["cap_drop"] == ["ALL"] and box["read_only"] is True
    stages = [line for line in (root / "docker" / "service.Dockerfile").read_text(encoding="utf-8").splitlines() if line.startswith("FROM")]
    assert stages[-1] == "FROM service", "без --target має збиратись сервіс, а не контейнер копій"


def test_a_real_encrypted_copy_restores(tmp_path):
    if missing := [t for t in ("age", "age-keygen") if not shutil.which(t)]:
        if os.environ.get("DW_REQUIRE_BACKUP") == "1":
            pytest.fail(f"немає програм: {missing}")
        pytest.skip(f"немає програм: {missing}")
    src = Source(tmp_path)
    key = tmp_path / "key"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    public = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()
    m = sqlite_backup.run_sqlite_backup(src.path, src.out, public, work_dir=src.work)
    copy = src.out / m["file"]
    assert copy.read_bytes().startswith(b"age-encryption.org/") and b"layout_save" not in copy.read_bytes()
    plain = tmp_path / "restored.db"
    subprocess.run(["age", "-d", "-i", str(key), "-o", str(plain), str(copy)], check=True, capture_output=True)
    db = sqlite3.connect(plain)
    log = AuditLog(db, threading.Lock())
    assert log.verify().ok and log.verify().head == m["audit_head"]
    log.append(E)   # сервіс веде журнал далі з того самого місця
    assert log.verify().ok and log.verify().rows == 4
    db.close()
    src.conn.close()
