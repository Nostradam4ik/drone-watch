"""Друга копія на іншій машині: джерело вважається зламаним. Передачу тут замінює копіювання з каталогу, правила справжні."""
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from dronewatch.service import backup, offsite

DAY = 86400.0
NOW = 1_800_000_000.0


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
    pull(dirs, now=NOW + 40 * DAY, keep_days=30)
    assert held(out) == sorted([name_of(29), name_of(40), bad])


def test_a_clock_far_ahead_still_leaves_two_good_copies(dirs):
    source, out = dirs
    for i in range(5):
        put(source, i)
    pull(dirs)
    with pytest.raises(backup.BackupError, match="застаріла"):
        pull(dirs, now=NOW + 10_000 * DAY)
    assert held(out) == [name_of(3), name_of(4)]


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
    for later in (100, 101):
        with pytest.raises(backup.BackupError, match="застаріла"):
            pull(dirs, now=NOW + later * DAY)
        assert held(out) == [name_of(3), name_of(4)]
