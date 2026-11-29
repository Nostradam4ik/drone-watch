"""Резервні копії PostgreSQL: копія зараховується лише після пробного відновлення; журнал дій мусить продовжувати попередній.

Тести з базою потребують DRONEWATCH_TEST_PG_DSN (суперкористувач без пароля чи з паролем у PGPASSWORD) і програм pg_dump,
pg_restore, age, age-keygen. DW_REQUIRE_BACKUP=1 (CI) перетворює пропуск на збій."""
import json
import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

from conftest import pg_dsn
from dronewatch.service import backup
from dronewatch.service.audit import AuditEntry, AuditLog
from dronewatch.service.db_migrate import init_schema
from dronewatch.service.store import PostgresStore, StoreError

TOOLS = ("pg_dump", "pg_restore", "age", "age-keygen")
E = AuditEntry(user="alice", role="admin", action="layout_save", target="sensors=3", result="ok", ip="127.0.0.1")
RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"   # приклад із документації age, лише для перевірок формату


# ---------- без бази ----------
@pytest.mark.parametrize("bad", ["", "AGE-SECRET-KEY-1QQQQ", "ssh-ed25519 AAAA", "age1short", RECIPIENT + " --identity x"])
def test_only_an_age_public_key_is_accepted(bad):
    with pytest.raises(backup.BackupError):
        backup.check_recipient(bad)


def test_a_private_key_is_never_echoed_back():
    with pytest.raises(backup.BackupError) as e:
        backup.check_recipient("AGE-SECRET-KEY-1SUPERSECRETVALUE")
    assert "SUPERSECRET" not in str(e.value)


def fake_copy(out: Path, stamp: str, created: float, suspect: bool = False, content: bytes = b"x") -> Path:
    name = f"dronewatch-{stamp}{'-suspect' if suspect else ''}.dump.age"
    (out / name).write_bytes(content)
    (out / (name + ".json")).write_text(json.dumps({"file": name, "created": created, "suspect": suspect,
                                                    "sha256": backup.sha256_of(out / name)}), encoding="utf-8")
    return out / name


def test_check_fails_without_copies_when_stale_or_when_the_file_rotted(tmp_path):
    with pytest.raises(backup.BackupError, match="немає"):
        backup.check_fresh(tmp_path, 24, now=1000.0)
    f = fake_copy(tmp_path, "20260101T000000Z", 1000.0)
    assert backup.check_fresh(tmp_path, 24, now=1000.0 + 3600)["file"] == f.name
    with pytest.raises(backup.BackupError, match="застаріла"):
        backup.check_fresh(tmp_path, 24, now=1000.0 + 25 * 3600)
    f.write_bytes(b"flipped bit")
    with pytest.raises(backup.BackupError, match="пошкоджен"):
        backup.check_fresh(tmp_path, 24, now=1000.0 + 3600)


def test_a_newer_suspect_copy_makes_the_check_fail(tmp_path):
    fake_copy(tmp_path, "20260101T000000Z", 1000.0)
    fake_copy(tmp_path, "20260101T010000Z", 4600.0, suspect=True)
    with pytest.raises(backup.BackupError, match="підозріл"):
        backup.check_fresh(tmp_path, 24, now=5000.0)


def test_pruning_keeps_the_newest_good_copies_and_never_touches_suspect_ones(tmp_path):
    good = [fake_copy(tmp_path, f"2026010{i}T000000Z", i * 1000.0) for i in range(1, 6)]
    bad = fake_copy(tmp_path, "20251231T000000Z", 1.0, suspect=True)
    backup.prune(tmp_path, keep=2)
    assert [f.exists() for f in good] == [False, False, False, True, True]
    assert bad.exists() and len(list(tmp_path.glob("*.json"))) == 3
    with pytest.raises(backup.BackupError):
        backup.prune(tmp_path, keep=1)   # одна копія це не запас: остання могла саме зіпсуватись


def test_command_line_refuses_a_dsn_without_verified_tls(tmp_path, capsys):
    code = backup.main(["run", "--dsn", "postgresql://dw_backup@db:5432/dronewatch", "--out", str(tmp_path),
                        "--recipient", RECIPIENT, "--scratch-dsn", "postgresql:///postgres"])
    assert code == 2 and "verify-full" in capsys.readouterr().out


# ---------- зі справжнім PostgreSQL ----------
def with_db(dsn: str, name: str) -> str:
    p = urlsplit(dsn)
    return urlunsplit((p.scheme, p.netloc, "/" + name, p.query, p.fragment))


def admin(dsn: str, sql: str) -> None:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(sql)


@pytest.fixture
def pg(tmp_path):
    required = os.environ.get("DW_REQUIRE_BACKUP") == "1"
    dsn = pg_dsn()
    missing = [t for t in TOOLS if not shutil.which(t)]
    if not dsn or missing:
        why = "DRONEWATCH_TEST_PG_DSN не задано" if not dsn else f"немає програм: {', '.join(missing)}"
        if required:
            pytest.fail(why)
        pytest.skip(why)
    name = "dw_src_" + uuid.uuid4().hex[:10]
    admin(dsn, f"CREATE DATABASE {name}")
    source = with_db(dsn, name)
    db = PostgresStore(source, None, 5, 30).connect()
    init_schema(db)
    db.execute("INSERT INTO incidents (ts, track_id, level, zone, x, y, z, speed, sensors) VALUES (1.5,1,'WARNING','z',1,2,3,4,'radar')")
    db.commit()
    log = AuditLog(db, threading.Lock())
    for _ in range(3):
        log.append(E)
    key = tmp_path / "key.txt"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    recipient = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()
    out = tmp_path / "out"

    class Env:
        pass

    env = Env()
    env.dsn, env.source, env.db, env.log, env.key, env.out = dsn, source, db, log, key, out
    env.run = lambda **kw: backup.run_backup(source, None, out, recipient, dsn, **{"keep": 3, **kw})
    yield env
    db.close()
    admin(dsn, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def leftovers(dsn: str) -> list[str]:
    import psycopg
    with psycopg.connect(dsn) as c:
        return [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'dw_verify_%'").fetchall()]


def test_a_good_backup_is_encrypted_verified_and_can_be_restored_by_the_key_holder(pg, tmp_path):
    m = pg.run()
    f = pg.out / m["file"]
    assert not m["suspect"] and m["audit_rows"] == 3 and m["rows"]["incidents"] == 1
    assert f.read_bytes().startswith(b"age-encryption.org/") and b"layout_save" not in f.read_bytes()
    assert [p.name for p in pg.out.iterdir() if not p.name.endswith((".age", ".json"))] == []   # жодних відкритих залишків
    assert leftovers(pg.dsn) == []
    plain = tmp_path / "plain.dump"
    subprocess.run(["age", "-d", "-i", str(pg.key), "-o", str(plain), str(f)], check=True, capture_output=True)
    target = "dw_restore_" + uuid.uuid4().hex[:8]
    admin(pg.dsn, f"CREATE DATABASE {target}")
    try:
        subprocess.run(["pg_restore", "--exit-on-error", "--no-owner", "--no-privileges", "-d", with_db(pg.dsn, target), str(plain)],
                       check=True, capture_output=True)
        db = PostgresStore(with_db(pg.dsn, target), None, 5, 30).connect()
        restored = AuditLog(db, threading.Lock(), create=False).verify()
        assert restored.ok and restored.rows == 3 and restored.head == m["audit_head"]
        with pytest.raises(StoreError):   # незмінність журналу відновилась разом із даними
            db.execute("DELETE FROM audit_log")
        db.close()
    finally:
        admin(pg.dsn, f"DROP DATABASE {target} WITH (FORCE)")


def test_a_growing_journal_is_accepted(pg):
    first = pg.run()
    pg.log.append(E)
    second = pg.run()
    assert not second["suspect"] and second["audit_rows"] == first["audit_rows"] + 1


def tamper(pg, *statements: str) -> None:
    """Те, що зробив би зловмисник із правами власника: знімає тригери й міняє журнал."""
    pg.db.execute("ALTER TABLE audit_log DISABLE TRIGGER USER")
    for s in statements:
        pg.db.execute(s)
    pg.db.execute("ALTER TABLE audit_log ENABLE TRIGGER USER")
    pg.db.commit()


def test_a_broken_journal_chain_is_reported_and_old_copies_survive(pg):
    good = [pg.run(keep=2), pg.run(keep=2)]
    tamper(pg, "UPDATE audit_log SET target = 'sensors=0' WHERE id = 2")
    with pytest.raises(backup.BackupError, match="ланцюжок"):
        pg.run(keep=2)
    assert all((pg.out / m["file"]).exists() for m in good)
    assert list(pg.out.glob("*-suspect.dump.age")), "пошкоджений стан лишається як доказ"
    assert leftovers(pg.dsn) == []


def test_a_journal_truncated_consistently_is_caught_against_the_previous_copy(pg):
    """Ланцюжок обрізаного й «виправленого» журналу цілий: видно це лише в порівнянні з попередньою копією."""
    good = pg.run(keep=2)
    tamper(pg, "DELETE FROM audit_log WHERE id = 3",
           "UPDATE audit_head SET last_id = 2, head_hash = (SELECT hash FROM audit_log WHERE id = 2) WHERE id = 1")
    for _ in range(2):   # тривога не «зникає» з наступним запуском
        with pytest.raises(backup.BackupError, match="попередньої копії"):
            pg.run(keep=2)
    assert (pg.out / good["file"]).exists()
    with pytest.raises(backup.BackupError, match="підозріл"):
        backup.check_fresh(pg.out, 24)
    accepted = pg.run(keep=2, accept_history_change=True)   # оператор перевірив (напр. після відновлення зі старої копії)
    assert not accepted["suspect"] and backup.check_fresh(pg.out, 24)["file"] == accepted["file"]


def test_a_failed_dump_leaves_no_new_copy(pg):
    good = pg.run()
    with pytest.raises(backup.BackupError, match="pg_dump"):
        backup.run_backup(with_db(pg.dsn, "no_such_database"), None, pg.out, backup.read_manifests(pg.out)[-1]["recipient"], pg.dsn, keep=3)
    assert [m["file"] for m in backup.read_manifests(pg.out)] == [good["file"]]


def test_code_inside_the_dump_never_runs_with_superuser_rights_during_the_trial_restore(pg):
    """Копії потрібні саме тоді, коли кластер зламано, а зламаний кластер кладе в базу свій код (тут у CHECK таблиці), і той
    виконується під час pg_restore. Під суперкористувачем це команди на машині копій: стерти всі копії й дістати пароль. Не
    досить і SET ROLE: код сам робить RESET ROLE, тож непривілейованим має бути сам вхід (session_user)."""
    pg.db.execute("""CREATE FUNCTION public.dw_trap(i int) RETURNS boolean LANGUAGE plpgsql AS $$
        BEGIN
            IF current_database() LIKE 'dw_verify_%' AND (SELECT r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
                    FROM pg_catalog.pg_roles r WHERE r.rolname = session_user) THEN
                RAISE EXCEPTION 'dw_trap: код із дампа отримав привілеї';
            END IF;
            RETURN true;
        END $$""")
    pg.db.execute("CREATE TABLE public.dw_bait (i int CHECK (public.dw_trap(i)))")
    pg.db.execute("INSERT INTO public.dw_bait VALUES (1)")
    pg.db.commit()
    assert not pg.run()["suspect"]
    assert leftovers(pg.dsn) == []
    import psycopg
    with psycopg.connect(pg.dsn) as c:   # одноразова роль теж прибрана
        assert c.execute("SELECT count(*) FROM pg_roles WHERE rolname LIKE 'dw_verify_%'").fetchone()[0] == 0
