"""Безперервний архів WAL: закриті сегменти шифруються age, пропуски й підміна видно в перевірці.

Потрібні програми age й age-keygen (без бази). DW_REQUIRE_BACKUP=1 (CI) перетворює пропуск на збій."""
import gzip
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from dronewatch.service import backup, walarchive


@pytest.fixture
def env(tmp_path):
    missing = [t for t in ("age", "age-keygen") if not shutil.which(t)]
    if missing:
        why = f"немає програм: {', '.join(missing)}"
        if os.environ.get("DW_REQUIRE_BACKUP") == "1":
            pytest.fail(why)
        pytest.skip(why)
    key = tmp_path / "key.txt"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    recipient = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()

    class Env:
        pass

    e = Env()
    e.inp, e.out, e.key, e.recipient = tmp_path / "in", tmp_path / "wal", key, recipient
    e.inp.mkdir()
    e.put = lambda name, data=b"wal-bytes": (e.inp / name).write_bytes(data)
    e.ship = lambda: walarchive.ship_closed(e.inp, e.out, recipient)
    e.status = lambda max_age=300.0, now=None: walarchive.wal_status(e.out, max_age, now)
    return e


def seg(timeline: int, n: int) -> str:
    return f"{timeline:08X}{n // 256:08X}{n % 256:08X}"


def decrypt(env, path: Path) -> bytes:
    """Вміст файлу архіву: age, а всередині gzip."""
    packed = subprocess.run(["age", "--decrypt", "-i", str(env.key), str(path)], check=True, capture_output=True).stdout
    return gzip.decompress(packed)


def test_idle_segment_takes_little_space(env):
    """archive_timeout закриває сегмент щохвилини, майже весь із нулів: без стискання це ~23 ГБ на добу."""
    env.put(seg(1, 3), b"record" + bytes(16 * 1024 * 1024 - 6))
    env.ship()
    assert (env.out / "00000001" / (seg(1, 3) + ".age")).stat().st_size < 200_000
    assert not list(env.inp.iterdir())   # і проміжного стиснутого файлу не лишається


def test_closed_segment_is_encrypted_and_plaintext_removed(env):
    env.put(seg(1, 3), b"secret wal")
    assert env.ship() == [seg(1, 3)]
    enc = env.out / "00000001" / (seg(1, 3) + ".age")
    assert enc.read_bytes().startswith(b"age-encryption.org/") and b"secret wal" not in enc.read_bytes()
    assert not (env.inp / seg(1, 3)).exists()
    meta = json.loads((env.out / "00000001" / (seg(1, 3) + ".age.json")).read_text())
    assert meta["size"] == enc.stat().st_size and meta["sha256"] == backup.sha256_of(enc)


def test_decrypted_segment_equals_original(env):
    env.put(seg(1, 3), b"\x00\x01payload" * 1000)
    env.ship()
    assert decrypt(env, env.out / "00000001" / (seg(1, 3) + ".age")) == b"\x00\x01payload" * 1000


def test_partial_without_newer_timeline_is_left_alone(env):
    env.put(seg(1, 4) + ".partial")
    assert env.ship() == []
    assert (env.inp / (seg(1, 4) + ".partial")).exists() and not list(env.out.glob("*/*"))


def test_partial_is_shipped_when_a_newer_timeline_covers_it(env):
    env.put(seg(1, 4) + ".partial", b"old timeline tail")
    env.put(seg(2, 4), b"new timeline")
    env.put("00000002.history", b"1\t0/4006750\tno recovery target specified\n")
    shipped = env.ship()
    assert sorted(shipped) == sorted([seg(1, 4) + ".partial", seg(2, 4), "00000002.history"])
    assert decrypt(env, env.out / "00000001" / (seg(1, 4) + ".partial.age")) == b"old timeline tail"
    assert not (env.inp / (seg(1, 4) + ".partial")).exists()


def test_history_file_is_shipped(env):
    env.put("00000002.history", b"history")
    assert env.ship() == ["00000002.history"]
    assert decrypt(env, env.out / "00000002" / "00000002.history.age") == b"history"


def test_shipping_twice_is_a_noop(env):
    env.put(seg(1, 3))
    env.ship()
    before = (env.out / "00000001" / (seg(1, 3) + ".age")).read_bytes()
    assert env.ship() == []
    assert (env.out / "00000001" / (seg(1, 3) + ".age")).read_bytes() == before


def test_unrelated_files_are_ignored(env):
    env.put("notes.txt")
    env.put("0000000100000000000000G1")
    assert env.ship() == []
    assert (env.inp / "notes.txt").exists()


def test_contiguous_archive_is_ok(env):
    for n in range(5, 9):
        env.put(seg(1, n))
    env.ship()
    s = env.status()
    assert s["segments"] == 4 and s["newest"] == seg(1, 8) and s["gaps"] == []


def test_gap_is_reported(env):
    for n in (5, 6, 8):
        env.put(seg(1, n))
    env.ship()
    with pytest.raises(backup.BackupError, match=seg(1, 7)):
        env.status()


def test_gap_across_a_log_boundary_is_reported(env):
    for n in (254, 255, 257):   # 0xFE, 0xFF, 0x101: нема 0x100
        env.put(seg(1, n))
    env.ship()
    with pytest.raises(backup.BackupError, match=seg(1, 256)):
        env.status()


def test_new_timeline_without_history_file_is_reported(env):
    env.put(seg(1, 4) + ".partial")
    env.put(seg(2, 4))
    env.ship()
    with pytest.raises(backup.BackupError, match=r"00000002\.history"):
        env.status()


def test_failover_archive_is_ok(env):
    env.put(seg(1, 3))
    env.put(seg(1, 4) + ".partial")
    env.put(seg(2, 4))
    env.put(seg(2, 5))
    env.put("00000002.history")
    env.ship()
    assert env.status()["gaps"] == []


def test_tampered_newest_file_is_reported(env):
    env.put(seg(1, 3))
    env.ship()
    path = env.out / "00000001" / (seg(1, 3) + ".age")
    path.write_bytes(path.read_bytes()[:-1] + b"X")
    with pytest.raises(backup.BackupError, match="пошкоджен"):
        env.status()


def test_truncated_old_file_is_reported(env):
    for n in (3, 4, 5):
        env.put(seg(1, n))
    env.ship()
    old = env.out / "00000001" / (seg(1, 3) + ".age")
    old.write_bytes(old.read_bytes()[:-5])
    with pytest.raises(backup.BackupError, match=seg(1, 3)):
        env.status()


def test_stale_archive_is_reported(env):
    env.put(seg(1, 3))
    env.ship()
    with pytest.raises(backup.BackupError, match="застарів"):
        env.status(max_age=300.0, now=__import__("time").time() + 3600)


def test_empty_archive_is_reported(env):
    with pytest.raises(backup.BackupError, match="архіву WAL немає"):
        env.status()


# ---------- командний рядок ----------
def test_wal_ship_once_ships_and_exits_zero(env, capsys):
    env.put(seg(1, 3))
    assert backup.main(["wal-ship", "--in", str(env.inp), "--out", str(env.out), "--recipient", env.recipient, "--once"]) == 0
    assert (env.out / "00000001" / (seg(1, 3) + ".age")).is_file()
    assert seg(1, 3) in capsys.readouterr().out


def test_wal_ship_rejects_a_private_key_as_recipient(env, tmp_path):
    secret = env.key.read_text().splitlines()[-1]   # AGE-SECRET-KEY-...
    assert backup.main(["wal-ship", "--in", str(env.inp), "--out", str(env.out), "--recipient", secret, "--once"]) == 2


def test_check_wal_only_ok_and_stale(env, capsys):
    env.put(seg(1, 3))
    env.ship()
    assert backup.main(["check", "--out", str(env.out.parent), "--wal-only"]) == 0
    assert "архів WAL" in capsys.readouterr().out
    assert backup.main(["check", "--out", str(env.out.parent), "--wal-only", "--wal-max-age-s", "0.000001"]) == 1
    assert "застарів" in capsys.readouterr().err


def test_check_wal_only_without_archive_fails(env, capsys):
    assert backup.main(["check", "--out", str(env.out.parent), "--wal-only"]) == 1
    assert "архіву WAL немає" in capsys.readouterr().err


def test_check_without_wal_directory_keeps_the_dump_message(env, capsys):
    assert backup.main(["check", "--out", str(env.out.parent)]) == 1
    assert "копій немає" in capsys.readouterr().err


# ---------- те саме імʼя, інший вміст ----------
def test_same_name_with_other_content_is_not_silently_dropped(env):
    """Кластер переініціалізували, том копій лишився: імена сегментів повторюються, а вміст інший."""
    env.put(seg(1, 3), b"old cluster")
    env.ship()
    env.put(seg(1, 3), b"new cluster")
    env.put(seg(1, 4), b"next")
    with pytest.raises(backup.BackupError, match=seg(1, 3)):
        env.ship()
    assert (env.inp / seg(1, 3)).read_bytes() == b"new cluster"   # єдина копія нового WAL не стерта
    assert decrypt(env, env.out / "00000001" / (seg(1, 3) + ".age")) == b"old cluster"
    assert (env.out / "00000001" / (seg(1, 4) + ".age")).is_file()   # решта все одно збережена


def test_same_segment_received_again_is_removed_quietly(env):
    env.put(seg(1, 3), b"same")
    env.ship()
    env.put(seg(1, 3), b"same")
    assert env.ship() == []
    assert not (env.inp / seg(1, 3)).exists()


def test_archive_is_flushed_to_disk_before_the_plaintext_goes(env, monkeypatch):
    events = []
    real_fsync, real_unlink = os.fsync, Path.unlink

    def fsync(fd):
        events.append(("fsync", Path(f"/proc/self/fd/{fd}").readlink().name))
        real_fsync(fd)

    def unlink(self, *args, **kwargs):
        if self == env.inp / seg(1, 3):
            events.append(("unlink", self.name))
        real_unlink(self, *args, **kwargs)

    if not Path("/proc/self/fd").is_dir():
        pytest.skip("потрібен /proc")
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(Path, "unlink", unlink)
    env.put(seg(1, 3))
    env.ship()
    before = [name for kind, name in events[:events.index(("unlink", seg(1, 3)))] if kind == "fsync"]
    assert f".{seg(1, 3)}.age.tmp" in before and f".{seg(1, 3)}.json.tmp" in before
    assert "00000001" in before   # і сам каталог, інакше перейменування може не пережити вимкнення


# ---------- пропуски ----------
def test_gap_between_timelines_is_reported(env):
    env.put(seg(1, 9))
    env.put(seg(1, 10))
    env.put(seg(2, 15))
    env.put("00000002.history")
    env.ship()
    with pytest.raises(backup.BackupError, match=seg(2, 11)):
        env.status()


def test_gap_older_than_the_needed_segment_is_only_a_warning(env):
    for n in (5, 7, 8, 9):
        env.put(seg(1, n))
    env.ship()
    s = walarchive.wal_status(env.out, 300.0, since=8)
    assert s["gaps"] == [(seg(1, 6), seg(1, 6))]
    with pytest.raises(backup.BackupError, match=seg(1, 6)):
        walarchive.wal_status(env.out, 300.0, since=6)


def test_check_passes_once_a_new_base_backup_is_past_the_hole(env, capsys):
    for n in (5, 7, 8, 9):
        env.put(seg(1, n))
    env.ship()
    out = env.out.parent
    assert backup.main(["check", "--out", str(out), "--wal-only"]) == 1
    capsys.readouterr()
    base = out / "base" / "20261201T000000000Z"
    base.mkdir(parents=True)
    (base / "manifest.json").write_text(json.dumps({"label": base.name, "file": "base.tar.age", "created": 1.0, "suspect": False,
                                                    "start_lsn": "0/8000000", "timeline": 1}))
    assert backup.main(["check", "--out", str(out), "--wal-only"]) == 0
    assert seg(1, 6) in capsys.readouterr().out   # про стару дірку все одно сказано


# ---------- дірка на межі часових ліній (без age: файли архіву кладуться напряму) ----------
HISTORY_11 = "1\t0/B000123\tno recovery target specified\n"   # перемикання в сегменті 11


def put_archived(out: Path, name: str, **extra) -> None:
    d = out / name[:8]
    d.mkdir(parents=True, exist_ok=True)
    (d / (name + ".age")).write_bytes(b"x")
    (d / (name + ".age.json")).write_text(json.dumps({"file": name + ".age", "created": 1000.0, "size": 1,
                                                      "sha256": backup.sha256_of(d / (name + ".age")), **extra}))


def switched(out: Path, old: range, new: range, **extra) -> Path:
    for n in old:
        put_archived(out, seg(1, n))
    for n in new:
        put_archived(out, seg(2, n))
    put_archived(out, "00000002.history", **extra)
    return out


def test_gap_after_the_switch_is_seen_when_the_old_leader_wrote_on(tmp_path):
    out = switched(tmp_path, range(5, 14), range(13, 15), history=[[1, "0/B000123"]])
    with pytest.raises(backup.BackupError, match=seg(2, 11)):
        walarchive.wal_status(out, 300, now=1000.0)


def test_old_leader_that_wrote_on_is_no_gap_when_the_new_line_is_complete(tmp_path):
    out = switched(tmp_path, range(5, 14), range(11, 15), history=[[1, "0/B000123"]])
    assert walarchive.wal_status(out, 300, now=1000.0)["gaps"] == []


def test_gap_after_the_switch_does_not_matter_after_a_later_base(tmp_path):
    out = switched(tmp_path, range(5, 14), range(13, 15), history=[[1, "0/B000123"]])
    assert walarchive.wal_status(out, 300, now=1000.0, since=13)["gaps"] == [(seg(2, 11), seg(2, 12))]


def test_missing_tail_of_the_old_line_is_still_a_gap(tmp_path):
    out = switched(tmp_path, range(5, 9), range(11, 15), history=[[1, "0/B000123"]])
    with pytest.raises(backup.BackupError, match="пропуск"):
        walarchive.wal_status(out, 300, now=1000.0)


def test_archive_that_starts_on_the_new_line_has_no_gap(tmp_path):
    out = switched(tmp_path, range(0), range(40, 45), history=[[1, "0/B000123"]])
    assert walarchive.wal_status(out, 300, now=1000.0)["gaps"] == []


def test_segments_removed_by_retention_are_not_a_gap(tmp_path):
    """Очищення лишило обидві лінії з 13-го сегмента: 11 і 12 стерто навмисно, хоч точка перемикання й раніша."""
    out = switched(tmp_path, range(13, 15), range(13, 16), history=[[1, "0/B000123"]])
    assert walarchive.wal_status(out, 300, now=1000.0)["gaps"] == []


def test_a_whole_missing_timeline_in_the_middle_is_a_gap(tmp_path):
    """Два перемикання (сегменти 11 і 14), від другої лінії не лишилось нічого, а старий лідер писав далі."""
    out = switched(tmp_path, range(5, 16), range(0), history=[[1, "0/B000123"]])
    put_archived(out, "00000003.history", history=[[1, "0/B000123"], [2, "0/E000123"]])
    for n in range(14, 17):
        put_archived(out, seg(3, n))
    with pytest.raises(backup.BackupError, match=seg(2, 11)):
        walarchive.wal_status(out, 300, now=1000.0, since=5)
    assert walarchive.wal_status(out, 300, now=1000.0, since=14)["gaps"] == [(seg(2, 11), seg(2, 13))]
    for n in range(11, 14):
        put_archived(out, seg(2, n))
    assert walarchive.wal_status(out, 300, now=1000.0, since=5)["gaps"] == []


def test_a_sibling_timeline_is_not_part_of_the_chain(tmp_path):
    """Третя лінія відгалузилась від першої, тож друга (з дірками й без спільних сегментів) для відновлення не потрібна."""
    out = switched(tmp_path, range(5, 12), [11, 15], history=[[1, "0/B000123"]])
    put_archived(out, "00000003.history", history=[[1, "0/C000123"]])
    for n in range(12, 15):
        put_archived(out, seg(3, n))
    assert walarchive.wal_status(out, 300, now=1000.0)["gaps"] == []


def test_a_hole_inside_the_newest_timeline_is_still_seen(tmp_path):
    out = switched(tmp_path, range(5, 11), [11, 12, 14], history=[[1, "0/B000123"]])
    with pytest.raises(backup.BackupError, match=seg(2, 13)):
        walarchive.wal_status(out, 300, now=1000.0)


@pytest.mark.parametrize("extra", [{"history": [[1, "0/B000123"]]}, {}])   # {}: архів старішої версії, родоводу немає
def test_wal_missing_from_the_start_of_the_needed_base_is_a_gap(tmp_path, extra):
    """Базова копія починається в сегменті 10, а найстаріший в архіві 13: очищення такого не стирає."""
    out = switched(tmp_path, range(0), range(13, 16), **extra)
    with pytest.raises(backup.BackupError, match="пропуск"):
        walarchive.wal_status(out, 300, now=1000.0, since=10)
    assert walarchive.wal_status(out, 300, now=1000.0, since=13)["gaps"] == []
    assert walarchive.wal_status(out, 300, now=1000.0)["gaps"] == []   # доброї базової копії ще немає: початок невідомий


@pytest.mark.parametrize("extra", [{"history": [[1, "0/B000123"]]}, {}])
def test_archive_that_ends_before_the_needed_base_is_a_failure(tmp_path, capsys, extra):
    out = switched(tmp_path / "wal", range(5, 11), range(11, 15), **extra)
    assert walarchive.wal_status(out, 300, now=1000.0, since=14)["gaps"] == []   # рівно на межі: сегмент є
    put_archived(out, seg(1, 15))   # старий лідер дописав саме цей номер, але на своїй лінії
    with pytest.raises(backup.BackupError, match=seg(2, 15)):
        walarchive.wal_status(out, 300, now=1000.0, since=15)
    label = "20261201T000000000Z"
    base = tmp_path / "base" / label
    base.mkdir(parents=True)
    (base / "manifest.json").write_text(json.dumps({"label": label, "created": 1.0, "suspect": False, "start_lsn": "0/F000000",
                                                    "timeline": 2}))
    assert backup.main(["check", "--out", str(tmp_path), "--wal-only", "--wal-max-age-s", "1e12"]) == 1
    assert seg(2, 15) in capsys.readouterr().err


def test_old_leader_activity_does_not_hide_a_stalled_new_timeline(tmp_path):
    out = switched(tmp_path, range(5, 14), range(11, 15), history=[[1, "0/B000123"]])
    put_archived(out, seg(1, 14), created=1500.0)
    with pytest.raises(backup.BackupError, match="застарів"):
        walarchive.wal_status(out, 300, now=1500.0, since=5)


def test_a_new_timeline_without_any_segment_goes_stale(tmp_path):
    """Файл історії прийшов, а сегментів нової лінії немає: свіжі сегменти старої лінії цього не ховають."""
    out = switched(tmp_path, range(5, 12), range(0), history=[[1, "0/B000123"]])
    assert walarchive.wal_status(out, 300, now=1200.0)["gaps"] == []   # щойно перемкнулись: ще є час
    put_archived(out, seg(1, 12), created=1500.0)
    with pytest.raises(backup.BackupError, match="застарів"):
        walarchive.wal_status(out, 300, now=1500.0)


def test_history_without_the_switch_point_is_judged_as_before(tmp_path):
    """Архів, зібраний до цієї зміни: точки перемикання в описі немає."""
    assert walarchive.wal_status(switched(tmp_path, range(5, 11), range(11, 15)), 300, now=1000.0)["gaps"] == []


@pytest.mark.parametrize("bad", [None, "", [], 5, [[1]], [["1", "0/B000123"]], [[True, "0/B000123"]], [[1, "0/xyz"]], [[1, 5]],
                                 [[2, "0/B000123"]], [[0, "0/B000123"]], [[1, "0/B000123"], [1, "0/C000123"]]])
def test_damaged_switch_point_is_reported(tmp_path, bad):
    with pytest.raises(backup.BackupError, match="пошкоджений опис"):
        walarchive.wal_status(switched(tmp_path, range(5, 11), range(11, 15), history=bad), 300, now=1000.0)


@pytest.mark.parametrize(("content", "expected"), [
    (HISTORY_11, [[1, "0/B000123"]]),
    ("1\t0/5000000\tfirst\n\n# note\n2\t1/B000123\tsecond\n", [[1, "0/5000000"], [2, "1/B000123"]]),
    ("history", None), ("", None), ("1\tnonsense\tx\n", None), ("1\t0/5000000\tx\nbroken\n", None), ("3\t0/5000000\tx\n", None)])
def test_ancestry_comes_from_the_history_file(tmp_path, content, expected):
    path = tmp_path / "00000003.history"
    path.write_text(content)
    assert walarchive.ancestry_of(path) == expected


def test_shipped_history_records_its_ancestry(env):
    env.put("00000002.history", HISTORY_11.encode())
    env.put("00000003.history", b"history")   # нерозбірливий файл теж зберігається: втратити його гірше
    env.ship()
    meta = lambda tl: json.loads((env.out / tl / f"{tl}.history.age.json").read_text())   # noqa: E731
    assert meta("00000002")["history"] == [[1, "0/B000123"]] and "history" not in meta("00000003")


# ---------- базова копія поза шляхом відновлення ----------
def base_at(lsn: str, line: int = 1, last: int | None = None, **exact) -> dict:
    return {"label": "20261201T000000000Z", "start_lsn": lsn, "timeline": line,
            "last_wal": None if last is None else seg(line, last), **exact}


@pytest.mark.parametrize("base", [
    base_at("0/C000028"),            # почата старим лідером уже після перемикання (сегмент 11)
    base_at("0/B000124"),            # у тому самому сегменті, але після точки перемикання
    base_at("0/B000123", last=11),   # рівно на ній: стара лінія кінчається ПЕРЕД точкою перемикання
    base_at("0/B000028", last=11, checkpoint_lsn="0/B000123", end_lsn="0/B000123"),   # контрольна точка вже не на старій лінії
    base_at("0/B000028", last=11, checkpoint_lsn="0/B000180", end_lsn="0/B000200"),
    base_at("0/B000028", last=11, checkpoint_lsn="0/B000060", end_lsn="0/B000124"),   # кінець копії після перемикання
    base_at("0/A000028", last=12)])  # почата до перемикання, а скінчилась на старій лінії після нього
def test_base_from_a_stale_leader_after_the_switch_is_a_failure(tmp_path, base):
    out = switched(tmp_path, range(5, 14), range(11, 15), history=[[1, "0/B000123"]])
    with pytest.raises(backup.BackupError, match="поза шляхом відновлення"):
        walarchive.wal_status(out, 300, now=1000.0, base=base)


@pytest.mark.parametrize("base", [base_at("0/A000028", last=11), base_at("0/B000122"), base_at("0/C000028", 2, 13),
                                  # кінець рівно на точці перемикання придатний: сам запис із цієї точки копії вже не потрібен
                                  base_at("0/B000028", last=11, checkpoint_lsn="0/B000060", end_lsn="0/B000123"),
                                  # точний кінець відомий, тож сегмент із запасом (last_wal) не судить
                                  base_at("0/B000028", last=12, checkpoint_lsn="0/B000060", end_lsn="0/B000100")])
def test_base_on_the_recovery_path_is_accepted(tmp_path, base):
    out = switched(tmp_path, range(5, 14), range(11, 15), history=[[1, "0/B000123"]])
    assert walarchive.wal_status(out, 300, now=1000.0, base=base)["gaps"] == []


def test_base_on_a_timeline_the_newest_one_does_not_descend_from_is_a_failure(tmp_path):
    out = switched(tmp_path, range(5, 12), [11, 12], history=[[1, "0/B000123"]])
    put_archived(out, "00000003.history", history=[[1, "0/B000123"]])
    for n in range(11, 15):
        put_archived(out, seg(3, n))
    with pytest.raises(backup.BackupError, match="поза шляхом відновлення"):
        walarchive.wal_status(out, 300, now=1000.0, base=base_at("0/B000200", 2))


def test_stale_base_is_seen_as_soon_as_the_history_file_arrives(tmp_path):
    """Сегментів нової лінії ще немає, але відновлення на «latest» уже піде на неї."""
    out = switched(tmp_path, range(5, 14), range(0), history=[[1, "0/B000123"]])
    with pytest.raises(backup.BackupError, match="поза шляхом відновлення"):
        walarchive.wal_status(out, 300, now=1000.0, base=base_at("0/C000028"))


def test_base_on_a_timeline_missing_from_the_archive_is_a_failure(tmp_path):
    for n in range(5, 14):
        put_archived(tmp_path, seg(1, n))
    with pytest.raises(backup.BackupError, match="немає"):
        walarchive.wal_status(tmp_path, 300, now=1000.0, base=base_at("0/B000200", 2))


def test_check_command_reports_a_base_off_the_recovery_path(tmp_path, capsys):
    switched(tmp_path / "wal", range(5, 14), range(11, 15), history=[[1, "0/B000123"]])
    folder = tmp_path / "base" / "20261201T000000000Z"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({**base_at("0/C000028"), "created": 1.0, "suspect": False}))
    assert backup.main(["check", "--out", str(tmp_path), "--wal-only", "--wal-max-age-s", "1e12"]) == 1
    assert "поза шляхом відновлення" in capsys.readouterr().err
