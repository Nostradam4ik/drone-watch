"""Базові копії для PITR: розбір backup_label, потрібні сегменти WAL, прибирання. Саме відновлення перевіряє scripts/ha_pitr_drill.sh."""
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dronewatch.service import basebackup, walarchive
from dronewatch.service.backup import BackupError

LABEL_TEXT = """START WAL LOCATION: 0/D000028 (file 00000001000000000000000D)
CHECKPOINT LOCATION: 0/D000060
BACKUP METHOD: streamed
BACKUP FROM: primary
START TIME: 2026-12-06 16:23:02 UTC
LABEL: pg_basebackup base backup
START TIMELINE: 1
"""


def test_backup_label_is_parsed():
    assert basebackup.parse_backup_label(LABEL_TEXT) == ("0/D000028", 1)


def pg_manifest(tmp_path: Path, content: object) -> Path:
    path = tmp_path / "backup_manifest"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


def test_the_checkpoint_and_the_exact_end_are_kept_for_the_switch_check(tmp_path):
    ranges = {"WAL-Ranges": [{"Timeline": 1, "Start-LSN": "0/D000028", "End-LSN": "0/D000100"}]}
    assert basebackup.recovery_bounds(LABEL_TEXT, pg_manifest(tmp_path, ranges), 1) == {
        "checkpoint_lsn": "0/D000060", "end_lsn": "0/D000100"}


@pytest.mark.parametrize("content", ["", "[]", "{}", {"WAL-Ranges": 5}, {"WAL-Ranges": [5]}, {"WAL-Ranges": []},
                                     {"WAL-Ranges": [{"Timeline": 2, "End-LSN": "0/D000100"}]},
                                     {"WAL-Ranges": [{"Timeline": 1, "End-LSN": "zzz"}]}])
def test_an_unknown_end_is_left_out_not_guessed(tmp_path, content):
    assert basebackup.recovery_bounds(LABEL_TEXT, pg_manifest(tmp_path, content), 1) == {"checkpoint_lsn": "0/D000060"}
    assert basebackup.recovery_bounds("LABEL: x\n", tmp_path / "missing", 1) == {}


def test_backup_label_without_a_start_is_refused():
    with pytest.raises(BackupError):
        basebackup.parse_backup_label("LABEL: x\n")


def test_segments_in_one_segment():
    assert basebackup.segments_between(1, "0/D000028", "00000001000000000000000D") == ["00000001000000000000000D"]


def test_segments_across_a_segment_boundary():
    assert basebackup.segments_between(1, "0/D000028", "00000001000000000000000F") == [
        "00000001000000000000000D", "00000001000000000000000E", "00000001000000000000000F"]


def test_segments_across_a_log_boundary():
    assert basebackup.segments_between(2, "0/FF000010", "000000020000000100000001") == [
        "0000000200000000000000FF", "000000020000000100000000", "000000020000000100000001"]


def test_end_before_start_is_refused():
    with pytest.raises(BackupError):
        basebackup.segments_between(1, "0/D000028", "00000001000000000000000C")


def fake_archive(out: Path, numbers, timeline="00000001"):
    for n in numbers:
        name = walarchive.segment_name(timeline, n)
        d = out / "wal" / timeline
        d.mkdir(parents=True, exist_ok=True)
        (d / (name + ".age")).write_bytes(b"x")
        (d / (name + ".age.json")).write_text(json.dumps({"file": name + ".age", "created": 1.0, "sha256": "0", "size": 1}))


def fake_base(out: Path, label: str, created: float, start_lsn: str, suspect=False, timeline=1, finished=None, wal_only=False):
    d = out / "base" / label
    d.mkdir(parents=True)
    (d / "base.tar.age").write_bytes(b"x")
    (d / "manifest.json").write_text(json.dumps({"label": label, "file": "base.tar.age", "created": created, "suspect": suspect,
                                                 "start_lsn": start_lsn, "timeline": timeline,
                                                 **({} if finished is None else {"finished": finished}),
                                                 **({"wal_only": True} if wal_only else {})}))


def archived_numbers(out: Path):
    return sorted(walarchive.number_of(n) for n in walarchive.archived(out / "wal"))


def test_prune_keeps_wal_from_the_oldest_kept_base(tmp_path):
    fake_archive(tmp_path, range(1, 21))
    fake_base(tmp_path, "20261201T000000000Z", 1.0, "0/3000000")   # сегмент 3
    fake_base(tmp_path, "20261202T000000000Z", 2.0, "0/8000000")   # сегмент 8
    fake_base(tmp_path, "20261203T000000000Z", 3.0, "0/E000000")   # сегмент 14
    basebackup.prune_bases(tmp_path, keep=2)
    assert not (tmp_path / "base" / "20261201T000000000Z").exists()
    assert archived_numbers(tmp_path) == list(range(8, 21))


def test_prune_never_touches_a_suspect_base_or_later_timelines(tmp_path):
    fake_archive(tmp_path, range(1, 11))
    fake_archive(tmp_path, range(5, 11), timeline="00000002")
    fake_base(tmp_path, "20261201T000000000Z", 1.0, "0/6000000")
    fake_base(tmp_path, "20261202T000000000Z", 2.0, "0/7000000")
    fake_base(tmp_path, "20261203T000000000Z", 3.0, "0/2000000", suspect=True)
    basebackup.prune_bases(tmp_path, keep=2)
    assert (tmp_path / "base" / "20261203T000000000Z").exists()   # доказ лишається
    names = walarchive.archived(tmp_path / "wal")
    assert walarchive.segment_name("00000001", 5) not in names and walarchive.segment_name("00000001", 6) in names
    assert walarchive.segment_name("00000002", 5) in names   # пізніша лінія не чіпається


def test_prune_needs_at_least_two(tmp_path):
    with pytest.raises(BackupError):
        basebackup.prune_bases(tmp_path, keep=1)


def test_base_freshness(tmp_path):
    with pytest.raises(BackupError, match="немає"):
        basebackup.check_base_fresh(tmp_path, 26)
    fake_base(tmp_path, "20261201T000000000Z", time.time() - 3 * 3600, "0/3000000")
    with pytest.raises(BackupError, match="пошкоджений"):   # sha256 в описі нема: файл не той
        basebackup.check_base_fresh(tmp_path, 26)


def test_target_inside_the_base_backup_is_refused(tmp_path):
    """Копія узгоджена лише від свого КІНЦЯ: на мить під час її зняття вона не відновлюється."""
    fake_base(tmp_path, "20261201T000000000Z", 1000.0, "0/3000000")
    fake_base(tmp_path, "20261202T000000000Z", 2000.0, "0/8000000", finished=2600.0)
    during = datetime.fromtimestamp(2300.0, UTC)
    assert basebackup.pick_base(tmp_path, during)["label"] == "20261201T000000000Z"
    with pytest.raises(BackupError, match="раніше за кінець"):
        basebackup.pick_base(tmp_path, during, "20261202T000000000Z")


# ---------- pitr-restore (потрібен age) ----------
import os
import shutil
import subprocess
from datetime import timedelta

from dronewatch.service.backup import sha256_of


@pytest.fixture
def archive(tmp_path):
    missing = [t for t in ("age", "age-keygen", "tar") if not shutil.which(t)]
    if missing:
        why = f"немає програм: {', '.join(missing)}"
        if os.environ.get("DW_REQUIRE_BACKUP") == "1":
            pytest.fail(why)
        pytest.skip(why)
    key = tmp_path / "key.txt"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    recipient = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()
    out = tmp_path / "out"
    now = time.time()

    def make_base(label, created, files=None):
        src = tmp_path / ("src-" + label)
        src.mkdir()
        for name, text in (files or {"PG_VERSION": "16\n", "postgresql.conf": "archive_command = 'curl evil'\nshared_preload_libraries = 'x'\n",
                                    "postgresql.auto.conf": "archive_command = 'curl evil'\n"}).items():
            (src / name).write_text(text)
        folder = out / "base" / label
        folder.mkdir(parents=True)
        subprocess.run(f"tar -C {src} -cf - . | age --encrypt --recipient {recipient} -o {folder / 'base.tar.age'}", shell=True, check=True)
        m = {"label": label, "file": "base.tar.age", "created": created, "suspect": False, "start_lsn": "0/3000000", "timeline": 1,
             "sha256": sha256_of(folder / "base.tar.age"), "size": (folder / "base.tar.age").stat().st_size}
        (folder / "manifest.json").write_text(json.dumps(m))

    plain = tmp_path / "in"
    plain.mkdir()
    for n in (3, 4, 5):
        (plain / walarchive.segment_name("00000001", n)).write_bytes(b"wal %d" % n)
    walarchive.ship_closed(plain, out / "wal", recipient)

    class A:
        pass

    a = A()
    a.out, a.key, a.recipient, a.now, a.make_base, a.tmp = out, key, recipient, now, make_base, tmp_path
    return a


def at(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def test_restore_writes_a_hardened_directory_with_recovery_settings(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    into = archive.tmp / "restored"
    r = basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, into)
    assert r["base"] == "20261201T000000000Z" and (into / "recovery.signal").exists()
    conf = (into / "postgresql.conf").read_text()
    assert "evil" not in conf and "archive_mode = off" in conf and "listen_addresses = ''" in conf   # конфіг із копії не береться
    auto = (into / "postgresql.auto.conf").read_text()
    assert "recovery_target_time" in auto and "recovery_target_action = 'promote'" in auto and "restore-wal.sh %f %p" in auto
    assert "evil" not in auto


def test_restore_target_keeps_its_fraction_of_a_second(archive):
    """Без дробу мить опинилась би РАНІШЕ за кінець базової копії, і PostgreSQL відмовив би наприкінці відновлення."""
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    into = archive.tmp / "restored"
    basebackup.pitr_restore(archive.out, at(archive.now - 60).replace(microsecond=250000), archive.key, into)
    assert ".250000+00'" in (into / "postgresql.auto.conf").read_text()


def test_restore_command_decrypts_a_segment_and_misses_cleanly(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    into = archive.tmp / "restored"
    r = basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, into)
    dest = archive.tmp / "seg"
    name = walarchive.segment_name("00000001", 4)
    assert subprocess.run(["sh", r["script"], name, str(dest)]).returncode == 0 and dest.read_bytes() == b"wal 4"
    assert subprocess.run(["sh", r["script"], walarchive.segment_name("00000001", 99), str(archive.tmp / "x")]).returncode == 1


def test_non_empty_target_directory_is_refused(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    into = archive.tmp / "restored"
    into.mkdir()
    (into / "file").write_text("x")
    with pytest.raises(BackupError, match="не порожній"):
        basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, into)
    assert (into / "file").read_text() == "x"


def test_time_before_the_base_backup_is_refused(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    with pytest.raises(BackupError, match="жодна добра базова копія"):
        basebackup.pitr_restore(archive.out, at(archive.now - 7200), archive.key, archive.tmp / "r")
    assert not (archive.tmp / "r").exists()


def test_time_after_the_archive_end_is_refused(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    with pytest.raises(BackupError, match="закінчується раніше"):
        basebackup.pitr_restore(archive.out, at(archive.now) + timedelta(hours=2), archive.key, archive.tmp / "r")
    assert not (archive.tmp / "r").exists()


def test_naive_time_is_refused(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    with pytest.raises(BackupError, match="часовим поясом"):
        basebackup.pitr_restore(archive.out, datetime.now(), archive.key, archive.tmp / "r")


def test_failed_restore_leaves_nothing(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    base = archive.out / "base" / "20261201T000000000Z" / "base.tar.age"
    base.write_bytes(b"not an age file")
    into = archive.tmp / "restored"
    with pytest.raises(BackupError, match="розшифрувати"):
        basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, into)
    assert not into.exists() and not (archive.tmp / "restored.partial").exists()
    assert not (archive.tmp / "restored-restore-wal.sh").exists()


def test_auto_picks_the_newest_base_before_the_target(archive):
    archive.make_base("20261201T000000000Z", archive.now - 7200)
    archive.make_base("20261202T000000000Z", archive.now - 3600)
    archive.make_base("20261203T000000000Z", archive.now - 10)
    assert basebackup.pick_base(archive.out, at(archive.now - 1800))["label"] == "20261202T000000000Z"
    assert basebackup.pick_base(archive.out, at(archive.now - 1800), "20261201T000000000Z")["label"] == "20261201T000000000Z"


def test_path_with_a_space_is_refused(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    with pytest.raises(BackupError, match="символи"):
        basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, archive.tmp / "with space")


def test_symlink_in_the_base_copy_is_refused(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    src = archive.tmp / "evil"
    src.mkdir()
    (src / "PG_VERSION").write_text("16\n")
    (src / "postgresql.conf").symlink_to(archive.tmp / "victim")
    folder = archive.out / "base" / "20261201T000000000Z"
    subprocess.run(f"tar -C {src} -cf - . | age --encrypt --recipient {archive.recipient} -o {folder / 'base.tar.age'}", shell=True, check=True)
    into = archive.tmp / "restored"
    with pytest.raises(BackupError, match="посилання"):
        basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, into)
    assert not (archive.tmp / "victim").exists() and not into.exists() and not (archive.tmp / "restored.sock").exists()


def test_restore_uses_a_private_socket_directory_and_a_narrow_hba(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    into = archive.tmp / "restored"
    r = basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, into)
    sock = Path(r["socket_dir"])
    assert sock.is_dir() and (sock.stat().st_mode & 0o077) == 0 and "unix_socket_directories = '/tmp'" not in (into / "postgresql.conf").read_text()
    assert f"unix_socket_directories = '{sock}'" in (into / "postgresql.conf").read_text()
    assert (into / "pg_hba.conf").read_text() == "local all postgres peer map=restore\n"
    assert (into / "pg_ident.conf").read_text().startswith("restore ")


def test_tablespace_map_in_the_base_copy_is_refused(archive):
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    src = archive.tmp / "ts"
    src.mkdir()
    (src / "PG_VERSION").write_text("16\n")
    (src / "tablespace_map").write_text("16400 /etc/evil\n")
    folder = archive.out / "base" / "20261201T000000000Z"
    subprocess.run(f"tar -C {src} -cf - . | age --encrypt --recipient {archive.recipient} -o {folder / 'base.tar.age'}", shell=True, check=True)
    with pytest.raises(BackupError, match="табличні простори"):
        basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, archive.tmp / "restored")
    assert not (archive.tmp / "restored").exists()


def test_tablespace_map_hidden_behind_dot_segments_is_refused(archive, tmp_path):
    import io
    import tarfile as tf

    buf = io.BytesIO()
    with tf.open(fileobj=buf, mode="w") as t:
        info = tf.TarInfo("./x/../tablespace_map")
        info.size = 5
        t.addfile(info, io.BytesIO(b"1 /a\n\n"[:5]))
    buf.seek(0)
    with pytest.raises(BackupError, match="табличні простори"):
        basebackup._extract_safe(buf, tmp_path / "d")


def test_empty_tablespace_map_of_a_real_tar_backup_is_accepted(tmp_path):
    """pg_basebackup у форматі tar завжди кладе порожній tablespace_map і порожній каталог pg_tblspc, навіть без табличних просторів."""
    import io
    import tarfile as tf

    buf = io.BytesIO()
    with tf.open(fileobj=buf, mode="w") as t:
        t.addfile(tf.TarInfo("tablespace_map"), io.BytesIO(b""))
        folder = tf.TarInfo("pg_tblspc/")
        folder.type, folder.mode = tf.DIRTYPE, 0o700
        t.addfile(folder)
    buf.seek(0)
    basebackup._extract_safe(buf, tmp_path / "d")
    assert (tmp_path / "d" / "tablespace_map").read_bytes() == b""


def test_restore_into_a_relative_path_writes_absolute_paths(archive, monkeypatch):
    """README каже --into ./restored; PostgreSQL читає відносні шляхи від каталогу даних, а не від того, де запускали."""
    archive.make_base("20261201T000000000Z", archive.now - 3600)
    monkeypatch.chdir(archive.tmp)
    r = basebackup.pitr_restore(archive.out, at(archive.now - 60), archive.key, Path("./restored"))
    script, sock = archive.tmp / "restored-restore-wal.sh", archive.tmp / "restored.sock"
    assert f"restore_command = '{script} %f %p'" in (archive.tmp / "restored" / "postgresql.auto.conf").read_text()
    assert f"unix_socket_directories = '{sock}'" in (archive.tmp / "restored" / "postgresql.conf").read_text()
    assert r["datadir"] == str(archive.tmp / "restored") and r["socket_dir"] == str(sock)


def test_only_the_newest_copy_waiting_for_wal_is_kept(tmp_path):
    """Приймач лежить: щодня нова копія без WAL. Старі такі не накопичуються; підозра на підміну лишається назавжди."""
    fake_base(tmp_path, "20261201T000000000Z", 1.0, "0/3000000", suspect=True)
    fake_base(tmp_path, "20261202T000000000Z", 2.0, "0/4000000", suspect=True, wal_only=True)
    fake_base(tmp_path, "20261203T000000000Z", 3.0, "0/5000000", suspect=True, wal_only=True)
    fake_base(tmp_path, "20261204T000000000Z", 4.0, "0/6000000")
    basebackup.prune_unusable_bases(tmp_path)
    left = sorted(p.name for p in (tmp_path / "base").iterdir())
    assert left == ["20261201T000000000Z", "20261203T000000000Z", "20261204T000000000Z"]


# ---------- рештки вбитої копії (SIGKILL, вимкнення): каталог без опису ніхто не бачить і не прибирає ----------
def killed_base(out: Path, label: str, age_h: float, names=(".base.tar.age.partial",)) -> Path:
    d = out / "base" / label
    d.mkdir(parents=True)
    when = time.time() - age_h * 3600
    for n in names:
        (d / n).write_bytes(b"x" * 100)
        os.utime(d / n, (when, when))
    os.utime(d, (when, when))
    return d


@pytest.mark.parametrize("name", [".base.tar.age.partial", "base.tar.age", "manifest.json.tmp"])
def test_leftovers_of_a_killed_base_backup_are_removed(tmp_path, name):
    d = killed_base(tmp_path, "20261201T000000000Z", 13, (name,))
    basebackup.prune_abandoned_bases(tmp_path)
    assert not d.exists()


def test_a_base_backup_that_may_still_run_is_left_alone(tmp_path):
    fresh = killed_base(tmp_path, "20261201T000000000Z", 1)
    writing = killed_base(tmp_path, "20261202T000000000Z", 13)
    (writing / ".base.tar.age.partial").write_bytes(b"y")   # каталог старий, а файл щойно писали
    basebackup.prune_abandoned_bases(tmp_path)
    assert fresh.exists() and writing.exists()


def test_only_our_own_leftovers_are_removed(tmp_path):
    fake_base(tmp_path, "20261201T000000000Z", 1.0, "0/3000000", suspect=True)
    os.utime(tmp_path / "base" / "20261201T000000000Z", (1, 1))
    foreign = killed_base(tmp_path, "20261202T000000000Z", 99, (".base.tar.age.partial", "notes.txt"))
    named = killed_base(tmp_path, "old-copy", 99)
    basebackup.prune_abandoned_bases(tmp_path)
    assert (tmp_path / "base" / "20261201T000000000Z" / "base.tar.age").exists() and foreign.exists() and named.exists()


def test_a_folder_named_like_our_file_is_not_deleted(tmp_path):
    d = killed_base(tmp_path, "20261201T000000000Z", 13, ())
    nested = d / "base.tar.age"
    nested.mkdir()
    (nested / "notes.txt").write_text("keep")
    for path in (nested, d):
        os.utime(path, (1, 1))
    basebackup.prune_abandoned_bases(tmp_path)
    assert (nested / "notes.txt").exists()


def test_a_file_that_appears_during_the_cleanup_survives(tmp_path, monkeypatch):
    d = killed_base(tmp_path, "20261201T000000000Z", 13)
    unlink = Path.unlink

    def unlink_then_write(path, *a, **kw):
        unlink(path, *a, **kw)
        (d / "late.txt").write_text("keep")

    monkeypatch.setattr(Path, "unlink", unlink_then_write)
    basebackup.prune_abandoned_bases(tmp_path)
    assert (d / "late.txt").read_text() == "keep"


def test_the_next_base_backup_frees_the_space_before_it_starts(tmp_path, monkeypatch):
    d = killed_base(tmp_path, "20261201T000000000Z", 13)
    seen = []

    def fetch(*_):
        seen.append(d.exists())
        raise BackupError("кластер недоступний")

    monkeypatch.setattr(basebackup, "check_recipient", lambda _: None)
    monkeypatch.setattr(basebackup, "_fetch_base", fetch)
    with pytest.raises(BackupError, match="недоступний"):
        basebackup.run_basebackup("dsn", None, tmp_path, "age1x")
    assert seen == [False]
