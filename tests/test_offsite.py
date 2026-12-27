"""Друга копія на іншій машині: джерело вважається зламаним. Передачу тут замінює копіювання з каталогу, правила справжні."""
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from dronewatch.service import backup, notify, offsite

DAY = 86400.0
NOW = 1_800_000_000.0   # 2027-01-15 UTC
FOREVER = 1e9


def name_of(i: int, suspect: bool = False) -> str:
    return f"dronewatch-20260101T{i:06d}Z{'-suspect' if suspect else ''}.dump.age"


def put(source: Path, i: int, *, flagged: bool = False, content: bytes = b"data", **changes) -> str:
    """Копія на боці джерела, як її лишає run; changes псує окремі поля опису."""
    source.mkdir(exist_ok=True)
    name = name_of(i, flagged)
    (source / name).write_bytes(content)
    manifest = {"file": name, "created": NOW - 1000 + i, "suspect": flagged, "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(), **changes}
    (source / (name + ".json")).write_text(json.dumps(manifest), encoding="utf-8")
    return name


def fetch_from(source: Path):
    def fetch(staging: Path) -> None:
        shutil.copytree(source, staging, symlinks=True, dirs_exist_ok=True)

    return fetch


@pytest.fixture
def dirs(tmp_path):
    source, out = tmp_path / "source", tmp_path / "out"
    source.mkdir()
    return source, out


def pull(dirs, *, now: float = NOW, **kw):
    source, out = dirs
    return offsite.pull(fetch_from(source), out, now=now, **kw)


def held(out: Path) -> list[str]:
    return sorted(p.name for p in out.glob("*.dump.age"))


def test_a_good_copy_is_accepted_with_a_local_received_time(dirs):
    source, out = dirs
    name = put(source, 1, received=9e12)
    assert pull(dirs) == [name]
    assert (out / name).read_bytes() == b"data"
    assert json.loads((out / (name + ".json")).read_text(encoding="utf-8"))["received"] == NOW
    assert not (out / ".staging").exists()
    assert pull(dirs) == []


def test_an_empty_source_on_the_first_pull_fails(dirs):
    with pytest.raises(backup.BackupError, match="немає"):
        pull(dirs)


HOSTILE = {
    "path_in_file": {"file": "../x"},
    "file_of_another_copy": {"file": name_of(1)},
    "wrong_hash": {"sha256": "0" * 64},
    "wrong_size": {"size": 3},
    "created_nan": {"created": "nan"},
    "created_text": {"created": "yesterday"},
    "suspect_flag_disagrees": {"suspect": True},
    "over_the_limit": {"content": b"x" * 2000},
}


def assert_only_good_was_accepted(dirs, good: str) -> None:
    out = dirs[1]
    with pytest.raises(backup.BackupError):
        pull(dirs, max_size=1000)
    assert held(out) == [good]
    assert sorted(p.name for p in out.iterdir()) == [good, good + ".json"]


@pytest.mark.parametrize("case", HOSTILE)
def test_a_hostile_manifest_is_rejected(dirs, case):
    source, _ = dirs
    good = put(source, 1)
    put(source, 2, **HOSTILE[case])
    assert_only_good_was_accepted(dirs, good)


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", "{}"])
def test_a_broken_manifest_is_rejected(dirs, text):
    source, _ = dirs
    good = put(source, 1)
    bad = put(source, 2)
    (source / (bad + ".json")).write_text(text, encoding="utf-8")
    assert_only_good_was_accepted(dirs, good)


def test_a_symlinked_data_file_is_rejected(dirs, tmp_path):
    source, _ = dirs
    good = put(source, 1)
    bad = put(source, 2)
    secret = tmp_path / "secret"
    secret.write_bytes(b"data")
    (source / bad).unlink()
    try:
        (source / bad).symlink_to(secret)
    except OSError:
        pytest.skip("тут не можна створювати символьні посилання")
    assert_only_good_was_accepted(dirs, good)


def test_other_names_and_files_without_a_manifest_are_ignored(dirs):
    source, out = dirs
    good = put(source, 1)
    (source / name_of(2)).write_bytes(b"half written")
    (source / "authorized_keys").write_text("x", encoding="utf-8")
    (source / "evil.dump.age.json").write_text("{}", encoding="utf-8")
    assert pull(dirs) == [good]
    assert sorted(p.name for p in out.iterdir()) == [good, good + ".json"]


def test_an_existing_copy_is_never_overwritten(dirs):
    source, out = dirs
    name = put(source, 1)
    pull(dirs)
    put(source, 1, content=b"ransom")
    with pytest.raises(backup.BackupError, match=name):
        pull(dirs)
    assert (out / name).read_bytes() == b"data"


def test_an_orphan_data_file_is_adopted(dirs):
    """Збій між перенесенням даних і записом опису; rsync із --compare-dest тоді надсилає вже лише опис."""
    source, out = dirs
    name = put(source, 1)
    out.mkdir()
    shutil.copy(source / name, out / name)

    def fetch(staging: Path) -> None:
        shutil.copy(source / (name + ".json"), staging / (name + ".json"))

    assert offsite.pull(fetch, out, now=NOW) == [name]
    assert offsite.check_pulled(out, 26, now=NOW)["file"] == name


def test_retention_is_by_age_since_received_not_by_count(dirs):
    source, out = dirs
    old = [put(source, i) for i in range(3)]
    bad = put(source, 3, flagged=True, created=1.0)
    pull(dirs, now=NOW)
    for i in range(10, 30):
        put(source, i)
    pull(dirs, now=NOW + DAY)
    assert set(old) <= set(held(out)) and len(held(out)) == 24   # двадцять нових нічого не витіснили
    for p in source.iterdir():
        p.unlink()
    put(source, 40)
    pull(dirs, now=NOW + 40 * DAY, keep_days=30, max_age_hours=FOREVER)
    assert held(out) == sorted([old[0], name_of(29), name_of(40), bad])   # old[0] це перша копія свого місяця


def test_a_clock_jumping_ahead_prunes_nothing_and_stays_loud_afterwards(dirs):
    source, out = dirs
    for i in range(5):
        put(source, i)
    pull(dirs)
    put(source, 5)
    with pytest.raises(backup.BackupError, match="нічого не стерто"):
        pull(dirs, now=NOW + 365 * DAY)
    assert len(held(out)) == 6 and not (out / "pruned.txt").exists()
    # годинник виправили: копія, отримана «в майбутньому», не сміє глушити тривоги
    with pytest.raises(backup.BackupError, match="годинник"):
        pull(dirs, now=NOW + 3600)
    with pytest.raises(backup.BackupError, match="годинник"):
        offsite.check_pulled(out, 26, now=NOW + 5 * DAY)


def test_after_a_jump_nothing_is_pruned_until_the_operator_confirms_the_clock(dirs):
    source, out = dirs
    for i in range(5):
        put(source, i)
    pull(dirs)
    put(source, 5)
    with pytest.raises(backup.BackupError, match="нічого не стерто"):
        pull(dirs, now=NOW + 365 * DAY)
    for hour in (1, 2):   # годинник лишився «попереду»: наступні заборони не сміють тихо стерти старе
        with pytest.raises(backup.BackupError, match="clock-hold"):
            pull(dirs, now=NOW + 365 * DAY + hour * 3600)
    with pytest.raises(backup.BackupError, match="clock-hold"):
        offsite.check_pulled(out, 26, now=NOW + 365 * DAY + 3 * 3600)
    assert len(held(out)) == 6
    (out / "clock-hold").unlink()   # оператор перевірив час
    pull(dirs, now=NOW + 365 * DAY + 4 * 3600)
    assert len(held(out)) < 6


def test_a_crash_in_the_middle_of_a_pull_after_a_gap_still_holds_pruning(dirs, monkeypatch):
    source, out = dirs
    for i in range(3):
        put(source, i)
    pull(dirs)
    put(source, 3)
    put(source, 4)
    real = offsite._accept

    def dies_on_the_last(staging, out, name, *rest):
        if name == name_of(4):
            raise RuntimeError("процес упав")
        return real(staging, out, name, *rest)

    monkeypatch.setattr(offsite, "_accept", dies_on_the_last)
    with pytest.raises(RuntimeError, match="упав"):
        pull(dirs, now=NOW + 365 * DAY)
    assert name_of(3) in held(out) and (out / "clock-hold").exists()


def test_a_gap_with_nothing_new_leaves_no_hold(dirs):
    source, out = dirs
    put(source, 1)
    pull(dirs)

    def broken(staging: Path) -> None:
        raise backup.BackupError("немає звʼязку")

    for fetch in (broken, fetch_from(source)):
        with pytest.raises(backup.BackupError):
            offsite.pull(fetch, out, now=NOW + 3 * DAY)
        assert not (out / "clock-hold").exists()


def test_a_clock_set_back_accepts_nothing(dirs):
    source, out = dirs
    put(source, 1)
    pull(dirs)
    put(source, 2)
    with pytest.raises(backup.BackupError, match="годинник"):
        pull(dirs, now=NOW - 60 * DAY)
    assert held(out) == [name_of(1)]
    assert pull(dirs, now=NOW + 3600) == [name_of(2)]


def test_a_source_sending_fakes_for_months_cannot_erase_the_older_history(dirs):
    source, out = dirs
    real = put(source, 1)
    pull(dirs)
    for day in range(1, 101):
        put(source, 100 + day, content=b"junk")
        pull(dirs, now=NOW + day * DAY)
    assert real in held(out) and len(held(out)) < 40   # перша копія кожного місяця плюс останні 30 днів
    put(source, 900)
    pull(dirs, now=NOW + 500 * DAY, max_age_hours=FOREVER)
    assert real not in held(out)   # хвіст не вічний: рік


def test_a_failed_fetch_prunes_nothing(dirs):
    source, out = dirs
    for i in range(5):
        put(source, i)
    pull(dirs)

    def broken(staging: Path) -> None:
        raise backup.BackupError("немає звʼязку")

    with pytest.raises(backup.BackupError, match="звʼязку"):
        offsite.pull(broken, out, now=NOW + 100 * DAY)
    assert len(held(out)) == 5 and not (out / ".staging").exists()


def test_stale_when_the_source_stops_producing(dirs):
    source, _ = dirs
    put(source, 1)
    pull(dirs)
    with pytest.raises(backup.BackupError, match="застаріла"):
        pull(dirs, now=NOW + 27 * 3600)


def test_a_newer_suspect_copy_is_kept_and_reported(dirs):
    source, out = dirs
    good = put(source, 1)
    pull(dirs)
    bad = put(source, 2, flagged=True)
    with pytest.raises(backup.BackupError, match="підозріл"):
        pull(dirs, now=NOW + 3600)
    assert held(out) == sorted([good, bad])


def test_check_pulled_notices_a_rotted_file(dirs):
    source, out = dirs
    name = put(source, 1)
    pull(dirs)
    (out / name).write_bytes(b"flipped")
    with pytest.raises(backup.BackupError, match="пошкоджен"):
        offsite.check_pulled(out, 26, now=NOW)


def test_changed_data_under_a_held_name_is_noticed_without_its_manifest(dirs):
    """rsync із --compare-dest надсилає лише те, що змінилось: опис міг лишитись той самий."""
    source, out = dirs
    name = put(source, 1)
    pull(dirs)

    def fetch(staging: Path) -> None:
        (staging / name).write_bytes(b"ransom")

    with pytest.raises(backup.BackupError, match=name):
        offsite.pull(fetch, out, now=NOW + 3600)
    assert (out / name).read_bytes() == b"data"


def test_a_pruned_copy_does_not_come_back_as_new(dirs):
    """Джерело перестало робити копії: видалені тут за віком не сміють повернутись «свіжими» й заглушити тривогу."""
    source, out = dirs
    for i in range(5):
        put(source, i)
    pull(dirs)
    pull(dirs, now=NOW + 100 * DAY, max_age_hours=FOREVER)
    assert held(out) == [name_of(0), name_of(3), name_of(4)]
    with pytest.raises(backup.BackupError, match="застаріла"):
        pull(dirs, now=NOW + 101 * DAY)
    assert held(out) == [name_of(0), name_of(3), name_of(4)]


# ---------- передача rsync і командний рядок ----------
def args(**kw):
    options = {"ssh_key": Path("/k/id"), "known_hosts": Path("/k/hosts"), "ssh_port": 2222, "max_size": 1000, **kw}
    return offsite.rsync_args("dwexport@10.10.0.4:", Path("/out/.staging"), Path("/out"), **options)


def test_rsync_never_deletes_follows_links_or_trusts_unknown_hosts():
    a = args()
    assert a[0] == "rsync" and {"--recursive", "--times", "--exclude=*", "--max-size=1000"} <= set(a)
    assert f"--compare-dest={Path('/out').resolve()}" in a
    assert a.index("--include=dronewatch-*.dump.age.json") < a.index("--exclude=*")
    assert not any(x in ("-a", "--archive", "-l", "--links", "-L", "--copy-links") or x.startswith("--delete") for x in a)
    ssh = a[a.index("-e") + 1]
    for part in ("-p 2222", "-i ", "StrictHostKeyChecking=yes", "BatchMode=yes", "IdentitiesOnly=yes", "UserKnownHostsFile="):
        assert part in ssh
    assert a[-2:] == ["dwexport@10.10.0.4:./", f"{Path('/out/.staging')}/"]
    assert "-e" not in args(ssh_key=None, known_hosts=None)
    assert a.index("--exclude=*/") < a.index("--include=dronewatch-*.dump.age")   # жодних тек, навіть із «правильною» назвою


def test_a_transfer_that_never_ends_is_cut_off(tmp_path, monkeypatch):
    def run(a, **kw):
        assert kw["timeout"] == offsite.FETCH_TIMEOUT_S
        raise subprocess.TimeoutExpired(a, kw["timeout"])

    monkeypatch.setattr("subprocess.run", run)
    with pytest.raises(backup.BackupError, match="тривала"):
        offsite.rsync_fetch("h:", tmp_path, ssh_key=None, known_hosts=None, ssh_port=22, max_size=1)(tmp_path)


@pytest.fixture
def calls(monkeypatch):
    made: list[tuple] = []
    monkeypatch.setattr(notify, "failed", lambda command, code: made.append(("failed", command, code)))
    monkeypatch.setattr(notify, "succeeded", lambda: made.append(("succeeded",)))
    return made


@pytest.mark.parametrize("extra", [["--from=-e", ], ["--from", "h:", "--ssh-key", "k"], ["--from", "h:", "--known-hosts", "k"],
                                   ["--from", "h:", "--keep-days", "0"]])
def test_a_bad_setup_is_a_configuration_error(tmp_path, calls, monkeypatch, extra):
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("не мало запускатись"))
    assert backup.main(["pull", "--out", str(tmp_path), *extra]) == 2
    assert calls == [("failed", "pull", 2)]


def test_unreachable_source_fails_notifies_and_prunes_nothing(dirs, calls, monkeypatch):
    source, out = dirs
    for i in range(5):
        put(source, i)
    pull(dirs, now=1000.0)   # давно: за віком уже стиралось би
    monkeypatch.setattr("subprocess.run", lambda a, **k: subprocess.CompletedProcess(a, 255, "", "ssh: no route"))
    assert backup.main(["pull", "--out", str(out), "--from", "dwexport@10.10.0.4:"]) == 1
    assert calls == [("failed", "pull", 1)] and len(held(out)) == 5


def test_a_successful_pull_and_check(dirs, calls, monkeypatch, capsys):
    source, out = dirs
    name = put(source, 1)

    def run(a, **kw):
        shutil.copytree(source, a[-1], dirs_exist_ok=True)
        return subprocess.CompletedProcess(a, 0, "", "")

    monkeypatch.setattr("subprocess.run", run)
    assert backup.main(["pull", "--out", str(out), "--from", "h:"]) == 0
    assert calls == [("succeeded",)]
    assert backup.main(["check", "--pulled", "--out", str(out)]) == 0
    assert name in capsys.readouterr().out and calls == [("succeeded",)]


@pytest.mark.skipif(not shutil.which("rsync"), reason="немає rsync")
def test_pull_between_two_local_directories(dirs):
    source, out = dirs
    name = put(source, 1)
    fetch = offsite.rsync_fetch(str(source), out, ssh_key=None, known_hosts=None, ssh_port=22, max_size=1000)
    assert offsite.pull(fetch, out, now=NOW) == [name]
    assert offsite.pull(fetch, out, now=NOW) == []


@pytest.mark.skipif(not shutil.which("rsync"), reason="немає rsync")
def test_a_pruned_copy_is_not_transferred_again(dirs, tmp_path):
    source, out = dirs
    gone, kept = put(source, 1), put(source, 2)
    out.mkdir(exist_ok=True)
    (out / offsite.PRUNED).write_text(gone + "\n*\n", encoding="utf-8")   # зайвий рядок не має стати правилом
    staging = tmp_path / "staging"
    staging.mkdir()
    offsite.rsync_fetch(str(source), out, ssh_key=None, known_hosts=None, ssh_port=22, max_size=1000)(staging)
    assert sorted(p.name for p in staging.iterdir()) == [kept, kept + ".json"]


@pytest.mark.skipif(not shutil.which("rsync"), reason="немає rsync")
def test_a_flood_of_pruned_names_does_not_break_the_pull(dirs, tmp_path):
    """Зламане джерело наслало десятки тисяч фальшивих копій, і їх стерто за віком: командний рядок має межу, забір мусить жити."""
    source, out = dirs
    gone, kept = put(source, 1), put(source, 2)
    out.mkdir(exist_ok=True)
    flood = [f"dronewatch-20250101T{i:012d}Z.dump.age" for i in range(60_000)]
    (out / offsite.PRUNED).write_text("\n".join([*flood, gone]) + "\n", encoding="utf-8")
    staging = tmp_path / "staging"
    staging.mkdir()
    offsite.rsync_fetch(str(source), out, ssh_key=None, known_hosts=None, ssh_port=22, max_size=1000)(staging)
    assert sorted(p.name for p in staging.iterdir()) == [kept, kept + ".json"]   # щойно стерте (кінець списку) не йде


# ---------- дрібниці з фінальної перевірки ----------
def test_one_unreadable_file_does_not_stop_the_others(dirs, monkeypatch):
    source, out = dirs
    bad, good = put(source, 1), put(source, 2)
    real = offsite.sha256_of

    def unreadable(path):
        if path.name == bad:
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(offsite, "sha256_of", unreadable)
    with pytest.raises(backup.BackupError, match=bad):
        pull(dirs)
    assert held(out) == [good]


def test_a_partial_transfer_keeps_what_arrived_and_prunes_nothing(dirs):
    source, out = dirs
    for i in range(4):
        put(source, i)
    pull(dirs)
    new = put(source, 9)

    def partial(staging: Path) -> None:
        fetch_from(source)(staging)
        raise offsite.PartialFetch("rsync: один файл не віддано")

    with pytest.raises(backup.BackupError, match="не віддано"):
        offsite.pull(partial, out, now=NOW + 3600, keep_days=0.001)
    assert new in held(out) and len(held(out)) == 5


@pytest.mark.parametrize(("code", "partial"), [(23, True), (24, True), (255, False), (12, False)])
def test_only_a_partial_rsync_exit_lets_the_pull_continue(tmp_path, monkeypatch, code, partial):
    monkeypatch.setattr("subprocess.run", lambda a, **k: subprocess.CompletedProcess(a, code, "", "x"))
    with pytest.raises(backup.BackupError) as e:
        offsite.rsync_fetch("h:", tmp_path, ssh_key=None, known_hosts=None, ssh_port=22, max_size=1)(tmp_path)
    assert isinstance(e.value, offsite.PartialFetch) is partial


def test_received_files_are_readable_whatever_mode_the_source_claims():
    assert "--chmod=F600" in args()


def test_text_from_the_source_cannot_forge_log_lines(tmp_path, monkeypatch):
    nasty = "boom\nOK: нових копій 1\r\x1b[2Jкінець"
    monkeypatch.setattr("subprocess.run", lambda a, **k: subprocess.CompletedProcess(a, 255, "", nasty))
    with pytest.raises(backup.BackupError) as e:
        offsite.rsync_fetch("h:", tmp_path, ssh_key=None, known_hosts=None, ssh_port=22, max_size=1)(tmp_path)
    assert str(e.value).isprintable() and "boom" in str(e.value) and "кінець" in str(e.value)


def test_manifests_are_not_reread_for_every_copy(dirs, monkeypatch):
    source = dirs[0]
    for i in range(30):
        put(source, i)
    pull(dirs)
    reads = []
    real = offsite.read_manifests
    monkeypatch.setattr(offsite, "read_manifests", lambda d: reads.append(1) or real(d))
    pull(dirs, now=NOW + 3600)
    assert len(reads) <= 6


def test_a_copy_is_flushed_to_disk_before_it_counts(dirs, monkeypatch):
    source, _ = dirs
    put(source, 1)
    flushed = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: flushed.append(1) or real(fd))
    pull(dirs)
    assert len(flushed) >= 2   # дані й опис


@pytest.mark.parametrize("damage", ["", "\x00" * 40, "{}"])
def test_a_manifest_damaged_here_does_not_block_pulls_forever(dirs, damage):
    source, out = dirs
    name = put(source, 1)
    pull(dirs)
    (out / (name + ".json")).write_text(damage, encoding="utf-8")
    with pytest.raises(backup.BackupError, match="пошкоджен"):
        pull(dirs, now=NOW + 3600)
    assert offsite.check_pulled(out, 26, now=NOW + 3600)["file"] == name and (out / name).read_bytes() == b"data"
    assert pull(dirs, now=NOW + 7200) == []


@pytest.mark.parametrize("damaged", [True, False], ids=["damaged_manifest", "no_manifest"])
def test_a_held_data_file_is_never_replaced_even_without_a_good_manifest(dirs, damaged):
    """Копія без придатного опису тут (пошкодження чи збій) не стає «невідомою»: джерело не сміє підсунути на її місце своє."""
    source, out = dirs
    name = put(source, 1)
    pull(dirs)
    if damaged:
        (out / (name + ".json")).write_text("", encoding="utf-8")
    else:
        (out / (name + ".json")).unlink()
    put(source, 1, content=b"ransom")
    with pytest.raises(backup.BackupError, match=name):
        pull(dirs, now=NOW + 3600)
    assert (out / name).read_bytes() == b"data" and not (out / (name + ".json")).exists()
