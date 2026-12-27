"""Друга копія для PITR (wal/ і base/): джерело вважається зламаним. Передачу тут замінює копіювання з каталогу."""
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from dronewatch.service import offsite, offsite_pitr, walarchive
from dronewatch.service.backup import BackupError

DAY = 86400.0
NOW = 1_800_000_000.0
TL = "00000001"
LONG = 24 * 90   # тести з великим стрибком часу: інакше перерва сама ставить clock-hold


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def put_wal(source: Path, number: int, *, content: bytes | None = None, flaw: dict | None = None, tl: str = TL) -> str:
    name = walarchive.segment_name(tl, number) + ".age"
    data = content if content is not None else f"segment {number}".encode()
    folder = source / "wal" / tl
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)
    meta = {"file": name, "created": NOW - 100 + number, "sha256": digest(data), "size": len(data), "plain_sha256": digest(b"p")}
    (folder / (name + ".json")).write_text(json.dumps({**meta, **(flaw or {})}), encoding="utf-8")
    return name


def put_base(source: Path, label: str, *, start_segment: int = 2, suspect: bool = False, content: bytes = b"base",
             flaw: dict | None = None) -> None:
    folder = source / "base" / label
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "base.tar.age").write_bytes(content)
    manifest = {"label": label, "file": "base.tar.age", "created": NOW - 500, "finished": NOW - 490, "suspect": suspect,
                "problem": "x" if suspect else None, "wal_only": False, "sha256": digest(content), "size": len(content),
                "start_lsn": f"0/{start_segment:X}000000", "timeline": 1, "last_wal": walarchive.segment_name(TL, start_segment + 1)}
    (folder / "manifest.json").write_text(json.dumps({**manifest, **(flaw or {})}), encoding="utf-8")


def put_dump(source: Path, i: int) -> str:
    """Дамп на боці джерела, як його лишає run."""
    name = f"dronewatch-20260101T{i:06d}Z.dump.age"
    (source / name).write_bytes(b"data")
    (source / (name + ".json")).write_text(json.dumps(
        {"file": name, "created": NOW - 1000 + i, "suspect": False, "size": 4, "sha256": digest(b"data")}), encoding="utf-8")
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
    return offsite_pitr.pull_pitr(fetch_from(source), out, now=now, **kw)


def fill(source: Path, *, label: str = "20261231T000000000Z", first: int = 2, last: int = 5) -> None:
    put_base(source, label, start_segment=first)
    for n in range(first, last + 1):
        put_wal(source, n)


def test_base_and_wal_are_accepted_with_a_local_received_time(dirs):
    source, out = dirs
    fill(source)
    got = pull(dirs)
    assert "base/20261231T000000000Z" in got and len(got) == 5
    local = json.loads((out / "base" / "20261231T000000000Z" / "manifest.json").read_text())
    assert local["received"] == NOW
    assert (out / "wal" / TL / (walarchive.segment_name(TL, 2) + ".age")).read_bytes() == b"segment 2"
    assert offsite_pitr.check_pitr(out, 26, 26, NOW)["segments"] == 4


def test_a_second_pull_accepts_nothing_new(dirs):
    source, _ = dirs
    fill(source)
    pull(dirs)
    assert pull(dirs, now=NOW + 60) == []


def test_a_known_wal_name_with_other_content_is_a_failure_and_changes_nothing(dirs):
    source, out = dirs
    fill(source)
    pull(dirs)
    put_wal(source, 3, content=b"forged")
    with pytest.raises(BackupError, match="інший вміст"):
        pull(dirs, now=NOW + 60)
    assert (out / "wal" / TL / (walarchive.segment_name(TL, 3) + ".age")).read_bytes() == b"segment 3"


def test_a_known_base_label_with_other_content_is_a_failure(dirs):
    source, out = dirs
    fill(source)
    pull(dirs)
    put_base(source, "20261231T000000000Z", content=b"forged")
    with pytest.raises(BackupError, match="інший вміст"):
        pull(dirs, now=NOW + 60)
    assert (out / "base" / "20261231T000000000Z" / "base.tar.age").read_bytes() == b"base"


@pytest.mark.parametrize("flaw", [{"size": 3}, {"sha256": "0" * 64}, {"sha256": "zz"}, {"size": -1}, {"created": float("nan")},
                                  {"file": "other.age"}])
def test_a_wal_file_that_does_not_match_its_manifest_is_not_accepted(dirs, flaw):
    source, out = dirs
    fill(source)
    put_wal(source, 4, flaw=flaw)
    with pytest.raises(BackupError):
        pull(dirs)
    assert not (out / "wal" / TL / (walarchive.segment_name(TL, 4) + ".age.json")).exists()


def test_a_wal_symlink_is_never_accepted(dirs):
    source, out = dirs
    fill(source)
    folder = source / "wal" / TL
    name = walarchive.segment_name(TL, 4) + ".age"
    (folder / name).unlink()
    (folder / name).symlink_to("/etc/passwd")
    with pytest.raises(BackupError):
        pull(dirs)
    assert not (out / "wal" / TL / name).exists()


def test_a_wal_file_without_its_manifest_waits_for_the_source(dirs):
    source, _out = dirs
    fill(source, last=3)
    name = put_wal(source, 4)
    (source / "wal" / TL / (name + ".json")).unlink()
    got = pull(dirs)
    assert not any(name in g for g in got)


def test_a_base_with_wrong_fields_is_rejected(dirs):
    source, _ = dirs
    put_base(source, "20261231T000000000Z", flaw={"start_lsn": "../../x"})
    with pytest.raises(BackupError, match="поля опису"):
        pull(dirs)


def refresh(source: Path, label: str = "20270101T000000000Z", start: int = 30) -> None:
    """Свіжа добра копія з безперервним WAL: без неї забір пізніше за строк був би «застарілим» і нічого не стирав."""
    put_base(source, label, start_segment=start)
    put_wal(source, start)
    put_wal(source, start + 1)


def three_old_bases(source: Path) -> None:
    put_base(source, "20261201T000000000Z", start_segment=2)
    put_base(source, "20261210T000000000Z", start_segment=10)
    put_base(source, "20261231T000000000Z", start_segment=20)
    for n in (2, 3, 9, 10, 11, 19, 20, 21):
        put_wal(source, n)
    (source / "wal" / TL / f"{TL}.history.age").write_bytes(b"h")
    (source / "wal" / TL / f"{TL}.history.age.json").write_text(json.dumps(
        {"file": f"{TL}.history.age", "created": NOW, "sha256": digest(b"h"), "size": 1}), encoding="utf-8")


def test_old_bases_and_the_wal_only_they_needed_are_pruned_by_received_age(dirs):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY, keep_days=14)   # усе отримано давно
    refresh(source)
    pull(dirs, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=14)   # забір чистий і придатний: стирання дозволене
    # дві найновіші добрі лишаються завжди (12-31 і нова); 12-01 і 12-10 старші за строк
    assert sorted(p.name for p in (out / "base").iterdir()) == ["20261231T000000000Z", "20270101T000000000Z"]
    assert "20261201T000000000Z" in (out / offsite_pitr.PRUNED_BASES).read_text()
    held = {p.name for p in (out / "wal" / TL).glob("*.age")}
    assert walarchive.segment_name(TL, 19) + ".age" not in held and walarchive.segment_name(TL, 11) + ".age" not in held
    assert walarchive.segment_name(TL, 20) + ".age" in held and f"{TL}.history.age" in held


def test_a_pruned_base_is_not_fetched_again(dirs):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY)
    refresh(source)
    pull(dirs, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=14)
    assert pull(dirs, now=NOW + 41 * DAY, max_age_hours=LONG, keep_days=14) == []   # джерело досі має 12-01, але стерте не повертається
    assert not (out / "base" / "20261201T000000000Z").exists()


def test_a_suspect_base_is_kept_as_evidence(dirs):
    source, out = dirs
    three_old_bases(source)
    put_base(source, "20261101T000000000Z", suspect=True)
    pull(dirs, now=NOW - 40 * DAY)
    refresh(source)
    pull(dirs, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=14)
    assert (out / "base" / "20261101T000000000Z").is_dir()


def test_a_partial_transfer_prunes_nothing(dirs):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY)

    def partial(staging: Path) -> None:
        raise offsite.PartialFetch("частину файлів не передано")

    with pytest.raises(BackupError, match="частину"):
        offsite_pitr.pull_pitr(partial, out, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=14)
    assert len(list((out / "base").iterdir())) == 3


def test_clock_hold_blocks_pruning(dirs):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY)
    refresh(source)
    (out / offsite.HOLD).write_text("x")
    with pytest.raises(BackupError):
        pull(dirs, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=14)
    assert len(list((out / "base").iterdir())) == 4


def test_a_pull_with_an_acceptance_problem_prunes_nothing(dirs):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY)
    refresh(source)
    put_wal(source, 3, content=b"forged")   # відоме імʼя з іншим вмістом
    with pytest.raises(BackupError, match="інший вміст"):
        pull(dirs, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=14)
    assert len(list((out / "base").iterdir())) == 4   # нова прийнята, стара точка відновлення не втрачена


def test_a_new_set_that_fails_the_recovery_check_prunes_nothing(dirs):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY)
    put_base(source, "20270101T000000000Z", start_segment=30)
    put_wal(source, 30)
    put_wal(source, 33)   # дірка 31..32: нова копія не відновлювана
    with pytest.raises(BackupError, match="пропуск"):
        pull(dirs, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=14)
    assert len(list((out / "base").iterdir())) == 4
    assert walarchive.segment_name(TL, 2) + ".age" in {p.name for p in (out / "wal" / TL).glob("*.age")}


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_retention_must_be_finite_and_positive(dirs, bad):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY)
    refresh(source)
    with pytest.raises(BackupError, match="keep_days"):
        pull(dirs, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=bad)
    assert len(list((out / "base").iterdir())) == 3


def test_wal_older_than_the_oldest_kept_base_is_not_accepted(dirs):
    source, _out = dirs
    put_base(source, "20261231T000000000Z", start_segment=10)
    for n in (3, 9, 10, 11):
        put_wal(source, n)
    got = pull(dirs)
    assert not any(walarchive.segment_name(TL, 3) in g or walarchive.segment_name(TL, 9) in g for g in got)
    assert any(walarchive.segment_name(TL, 10) in g for g in got)


def test_check_reports_a_gap_in_the_pulled_wal(dirs):
    source, _out = dirs
    fill(source, first=2, last=6)
    shutil.rmtree(source / "wal")
    for n in (2, 3, 5, 6):
        put_wal(source, n)
    with pytest.raises(BackupError, match="пропуск"):
        pull(dirs)


def test_check_reports_stale_wal_and_a_missing_base(dirs):
    source, out = dirs
    fill(source)
    pull(dirs)
    with pytest.raises(BackupError, match="WAL отриманий"):
        offsite_pitr.check_pitr(out, 26, 1e9, NOW + 3 * DAY)
    shutil.rmtree(out / "base")
    with pytest.raises(BackupError, match="добрих базових"):
        offsite_pitr.check_pitr(out, 26, 26, NOW)


# ---------- стерте за віком не передається знову ----------
def transferred(source: Path, out: Path, staging: Path) -> set[str]:
    """Що rsync справді переніс би цього разу."""
    staging.mkdir()
    offsite_pitr.rsync_fetch_pitr(str(source), out, ssh_key=None, known_hosts=None, ssh_port=22, max_size=1000)(staging)
    return {p.relative_to(staging).as_posix() for p in staging.rglob("*") if p.is_file()}


@pytest.mark.skipif(not shutil.which("rsync"), reason="немає rsync")
def test_pruned_bases_and_their_wal_are_not_transferred_again(dirs, tmp_path):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY)
    refresh(source)
    pull(dirs, now=NOW + 40 * DAY, max_age_hours=LONG, keep_days=14)
    assert len(list((out / "base").iterdir())) == 2   # 12-01 і 12-10 стерто, а джерело їх ще має
    again = transferred(source, out, tmp_path / "s1")
    assert {p for p in again if not p.endswith(".json")} == set()   # описи збережених ідуть щоразу: з ними звіряється вміст
    assert all((out / p).exists() for p in again)                   # а від стертих не йде нічого, навіть опис
    put_wal(source, 32)
    put_base(source, "20270102T000000000Z", start_segment=32)
    seg = f"wal/{TL}/{walarchive.segment_name(TL, 32)}.age"
    assert transferred(source, out, tmp_path / "s2") - again == {seg, seg + ".json", "base/20270102T000000000Z/base.tar.age",
                                                                 "base/20270102T000000000Z/manifest.json"}


@pytest.mark.skipif(not shutil.which("rsync"), reason="немає rsync")
@pytest.mark.parametrize(("start", "line"), [(0x2FC, 3), (0x300, 3), (0xA0B, 0x1F), (1, 1), (0, 1)])
def test_exactly_the_unneeded_wal_is_left_out(dirs, tmp_path, start, line):
    """Правила rsync мають збігатися з _unneeded: зайве відкинуте означало б дірку в архіві другої машини."""
    source, out = dirs
    lsn = f"{start // 256:X}/{start % 256:02X}000028"
    put_base(source, "20261231T000000000Z", flaw={"start_lsn": lsn, "timeline": line})
    (out / "base").parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source / "base", out / "base")
    names = set()
    for tl in {1, 2, line, line + 1, 0x10, 0x20, 0x100}:
        for n in {0, 1, 5, 0xFF, 0x100, 0x2FB, 0x2FC, 0x2FD, 0x300, 0x3FF, 0xA0A, 0xA0B, 0xA0C, 0x1000, 0x10000}:
            names.add(put_wal(source, n, tl=f"{tl:08X}"))
        folder = source / "wal" / f"{tl:08X}"
        for extra in (f"{tl:08X}.history.age", walarchive.segment_name(f"{tl:08X}", 0x2FB) + ".partial.age"):
            (folder / extra).write_bytes(b"h")
            names.add(extra)
    base = offsite_pitr._good_bases(out)[0]
    wanted = {n for n in names if not offsite_pitr._unneeded(n.removesuffix(".age"), base)}
    got = {Path(p).name for p in transferred(source, out, tmp_path / "s") if p.startswith("wal/") and p.endswith(".age")}
    assert got == wanted


@pytest.mark.skipif(not shutil.which("rsync"), reason="немає rsync")
def test_an_older_base_arriving_together_with_a_newer_one_brings_its_wal(dirs):
    """Перевірка судить від НАЙНОВІШОЇ копії, тож про відсутній WAL старішої, прийнятої тим самим забором, ніхто б не сказав."""
    source, out = dirs

    def rsync(staging: Path) -> None:
        offsite_pitr.rsync_fetch_pitr(str(source), out, ssh_key=None, known_hosts=None, ssh_port=22, max_size=1000)(staging)

    fill(source, first=10, last=11, label="20261231T000000000Z")
    put_base(source, "20261231T000000000Z", start_segment=10)
    offsite_pitr.pull_pitr(rsync, out, now=NOW)
    put_base(source, "20261230T000000000Z", start_segment=5)
    put_base(source, "20270101T000000000Z", start_segment=12, flaw={"created": NOW})
    for n in [*range(3, 10), 12, 13, 14]:
        put_wal(source, n)
    offsite_pitr.pull_pitr(rsync, out, now=NOW + 60)
    held = {walarchive.number_of(p.name.removesuffix(".age")) for p in (out / "wal" / TL).glob("*.age")}
    assert held == set(range(5, 15))   # від початку найстарішої копії; 3 і 4 не потрібні жодній


@pytest.mark.parametrize("flaw", [{"suspect": True, "problem": "x"}, {"start_lsn": "bad"}, {"label": "20260101T000000000Z"}])
def test_only_usable_arriving_bases_widen_the_wal(dirs, flaw):
    source, out = dirs
    put_base(source, "20261231T000000000Z", start_segment=9)
    shutil.copytree(source / "base", out / "base")
    before = offsite_pitr._already_dropped(out, "wal")
    put_base(source, "20261230T000000000Z", start_segment=2, flaw=flaw)
    assert offsite_pitr._already_dropped(out, "wal", offsite_pitr._arriving(source, out, 1000)) == before


def test_a_pruned_label_does_not_widen_the_wal(dirs):
    source, out = dirs
    out.mkdir()
    put_base(source, "20261230T000000000Z", start_segment=2)
    assert [m["label"] for m in offsite_pitr._arriving(source, out, 1000)] == ["20261230T000000000Z"]
    (out / offsite_pitr.PRUNED_BASES).write_text("20261230T000000000Z\n", encoding="utf-8")
    assert offsite_pitr._arriving(source, out, 1000) == []


def test_wal_is_left_out_only_when_no_good_base_needs_it(dirs):
    source, out = dirs
    assert offsite_pitr._already_dropped(out, "wal") == []   # ще жодної копії: беремо все
    put_base(source, "20261201T000000000Z", start_segment=9)
    put_base(source, "20261231T000000000Z", start_segment=0x20, flaw={"timeline": 2})
    shutil.copytree(source / "base", out / "base")
    lone = dirs[0].parent / "lone"
    shutil.copytree(source / "base" / "20261201T000000000Z", lone / "base" / "20261201T000000000Z")
    assert offsite_pitr._already_dropped(out, "wal") == offsite_pitr._already_dropped(lone, "wal") != []


def test_a_damaged_list_of_pruned_labels_cannot_add_rsync_rules(dirs):
    _, out = dirs
    out.mkdir()
    (out / offsite_pitr.PRUNED_BASES).write_text("20261201T000000000Z\n*\n../x\n--delete\n", encoding="utf-8")
    assert offsite_pitr._already_dropped(out, "base") == ["--exclude=/20261201T000000000Z/"]


def test_only_the_latest_pruned_labels_become_rules(dirs):
    _, out = dirs
    out.mkdir()
    labels = [f"20250101T{i:09d}Z" for i in range(60_000)]
    (out / offsite_pitr.PRUNED_BASES).write_text("\n".join(labels) + "\n", encoding="utf-8")
    rules = offsite_pitr._already_dropped(out, "base")
    assert len(rules) == offsite.MAX_RULES and rules[-1] == f"--exclude=/{labels[-1]}/"


def test_the_number_of_rules_does_not_depend_on_the_source(dirs):
    """Лінію й LSN називає джерело: величезні числа не мають дати мільйони правил."""
    source, out = dirs
    put_base(source, "20261231T000000000Z", flaw={"timeline": 0xFFFFFFFFFF, "start_lsn": "FFFFFFFF/FFFFFFFF"})
    shutil.copytree(source / "base", out / "base")
    assert 0 < len(offsite_pitr._already_dropped(out, "wal")) <= 200


# ---------- командний рядок ----------

@pytest.fixture
def cli(dirs, monkeypatch):
    from dronewatch.service import notify

    source, out = dirs
    monkeypatch.setattr(notify, "failed", lambda command, code: None)
    monkeypatch.setattr(notify, "succeeded", lambda: None)
    monkeypatch.setattr(offsite, "rsync_fetch", lambda *a, **k: fetch_from(source))
    monkeypatch.setattr(offsite_pitr, "rsync_fetch_pitr", lambda *a, **k: fetch_from(source))
    monkeypatch.setattr(offsite_pitr.time, "time", lambda: NOW)
    monkeypatch.setattr(offsite.time, "time", lambda: NOW)
    return ["pull", "--out", str(out), "--from", "dwexport@10.10.0.4:"]


def test_pull_without_pitr_does_not_touch_wal_or_base(dirs, cli):
    from dronewatch.service import backup

    source, out = dirs
    fill(source)
    backup.main(cli)
    assert not (out / "wal").exists() and not (out / "base").exists()


def test_pull_with_pitr_takes_wal_and_base_and_check_pulled_sees_them(dirs, cli, capsys):
    from dronewatch.service import backup

    source, out = dirs
    put_dump(source, 1)
    fill(source)
    assert backup.main([*cli, "--pitr"]) == 0
    assert "PITR" in capsys.readouterr().out
    assert (out / "base" / "20261231T000000000Z" / "manifest.json").exists()
    assert offsite_pitr.check_pitr(out, 26, 26, NOW)["base"] == "20261231T000000000Z"


def test_a_pitr_failure_is_reported_but_the_dump_pull_still_ran(dirs, cli, capsys):
    from dronewatch.service import backup

    source, out = dirs
    first = put_dump(source, 1)
    fill(source)
    assert backup.main([*cli, "--pitr"]) == 0
    second = put_dump(source, 2)
    put_wal(source, 3, content=b"forged")   # відоме імʼя з іншим вмістом
    assert backup.main([*cli, "--pitr"]) == 1
    assert "PITR: " in capsys.readouterr().err
    assert (out / first).exists() and (out / second).exists()


@pytest.mark.parametrize("flaw", [{"finished": "later"}, {"finished": [1]}, {"wal_only": "yes"}, {"problem": 5}, {"last_wal": "../x"},
                                  {"audit_rows": "many"}, {"timeline": True}])
def test_a_base_manifest_with_a_field_a_reader_would_choke_on_is_rejected(dirs, flaw):
    source, out = dirs
    put_base(source, "20261231T000000000Z", flaw=flaw)
    with pytest.raises(BackupError, match="поля опису"):
        pull(dirs)
    assert not (out / "base" / "20261231T000000000Z").exists()


def test_only_known_base_fields_are_stored_and_the_directory_stays_readable(dirs):
    from dronewatch.service.basebackup import read_base_manifests

    source, out = dirs
    fill(source, first=2, last=3)
    put_base(source, "20261231T000000000Z", flaw={"surprise": {"deep": [1] * 3}})
    pull(dirs, now=NOW)
    stored = json.loads((out / "base" / "20261231T000000000Z" / "manifest.json").read_text())
    assert "surprise" not in stored
    assert len(read_base_manifests(out)) >= 1


def test_wal_needed_by_any_kept_base_is_never_pruned_even_if_the_oldest_by_received_starts_later(dirs):
    source, out = dirs
    put_base(source, "20261201T000000000Z", start_segment=10)   # прийнята першою, але починається ПІЗНІШЕ
    put_wal(source, 10)
    put_wal(source, 11)
    pull(dirs, now=NOW - 20 * DAY)
    put_base(source, "20261215T000000000Z", start_segment=2)
    for n in (2, 3, 10, 11):
        put_wal(source, n)
    with pytest.raises(BackupError):   # свіжість: дозволено, нас цікавить стан файлів
        pull(dirs, now=NOW - 10 * DAY, keep_days=14)
    held = {p.name for p in (out / "wal" / TL).glob("*.age")}
    assert walarchive.segment_name(TL, 2) + ".age" in held and walarchive.segment_name(TL, 3) + ".age" in held


def test_check_measures_the_gap_from_the_base_it_verified(dirs):
    source, out = dirs
    put_base(source, "20261201T000000000Z", start_segment=2)
    put_base(source, "20261231T000000000Z", start_segment=8)
    for n in (2, 3, 8, 9):   # між 3 і 8 пропуск, але нова копія починається з 8: він їй не заважає
        put_wal(source, n)
    got = pull(dirs)
    assert any("base/20261231" in g for g in got)
    assert offsite_pitr.check_pitr(out, 26, 26, NOW)["base"] == "20261231T000000000Z"


def test_a_bad_pitr_retention_is_a_configuration_error(cli, monkeypatch):
    from dronewatch.service import backup

    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("не мало запускатись"))
    for bad in ("0", "-3", "nan", "inf"):
        assert backup.main([*cli, "--pitr", "--pitr-keep-days", bad]) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="замок забору на fcntl")
def test_two_pulls_into_one_directory_do_not_run_together(dirs, cli, capsys):
    from dronewatch.service import backup

    source, out = dirs
    put_dump(source, 1)
    with offsite.pull_lock(out):
        assert backup.main([*cli, "--pitr"]) == 1
        assert "ще триває" in capsys.readouterr().err
    assert backup.main(cli) == 0   # замок знято: забір дампів проходить (у джерелі тут нема wal/ і base/, тож без --pitr)


def test_a_long_silence_holds_pruning_even_without_a_leftover_hold_file(dirs):
    source, out = dirs
    three_old_bases(source)
    pull(dirs, now=NOW - 40 * DAY)
    refresh(source)
    # звичайні строки: між забором і наступним 80 днів, годинник міг стрибнути: нічого не стираємо, нову копію приймаємо
    with pytest.raises(BackupError, match="clock-hold"):
        pull(dirs, now=NOW + 40 * DAY, keep_days=14)
    assert (out / offsite.HOLD).exists()
    assert len(list((out / "base").iterdir())) == 4
    (out / offsite.HOLD).unlink()   # оператор перевірив час
    pull(dirs, now=NOW + 40 * DAY + 60, keep_days=14, max_age_hours=LONG)
    assert sorted(p.name for p in (out / "base").iterdir()) == ["20261231T000000000Z", "20270101T000000000Z"]


def test_a_clock_behind_the_stored_copies_stops_the_pull(dirs):
    source = dirs[0]
    three_old_bases(source)
    pull(dirs)
    with pytest.raises(BackupError, match="відстає"):
        pull(dirs, now=NOW - 3 * DAY)


def put_history(source: Path, **flaw) -> None:
    folder = source / "wal" / "00000002"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "00000002.history.age").write_bytes(b"h")
    (folder / "00000002.history.age.json").write_text(json.dumps(
        {"file": "00000002.history.age", "created": NOW, "sha256": digest(b"h"), "size": 1, **flaw}), encoding="utf-8")


def test_second_copy_sees_a_gap_after_the_switch(dirs):
    source, _ = dirs
    fill(source, first=2, last=7)       # старий лідер писав і після перемикання в сегменті 5
    for n in (7, 8):
        put_wal(source, n, tl="00000002")
    put_history(source, history=[[1, "0/5000123"]])
    with pytest.raises(BackupError, match=walarchive.segment_name("00000002", 5)):
        pull(dirs)


def test_second_copy_refuses_a_malformed_switch_point(dirs):
    source, out = dirs
    fill(source)
    put_history(source, history=[[1, "not-an-lsn"]])
    with pytest.raises(BackupError, match="поля опису не сходяться"):
        pull(dirs)
    assert not (out / "wal" / "00000002" / "00000002.history.age.json").exists()


def test_second_copy_sees_that_the_new_timeline_stalled(dirs):
    source, out = dirs
    fill(source, first=2, last=7)
    for n in range(5, 9):
        put_wal(source, n, tl="00000002")
    put_history(source, history=[[1, "0/5000123"]])
    pull(dirs)
    late = NOW + 3 * DAY
    for path in (out / "wal").glob("*/*.age.json"):   # старий лідер шле й далі, а нова лінія стоїть
        when = late if path.parent.name == TL else NOW
        os.utime(path, (when, when))
    with pytest.raises(BackupError, match="WAL отриманий"):
        offsite_pitr.check_pitr(out, 26, 1e9, late)


def test_second_copy_sees_a_base_taken_from_a_stale_leader(dirs):
    source, _ = dirs
    fill(source, first=2, last=9)
    for n in range(5, 9):
        put_wal(source, n, tl="00000002")
    put_history(source, history=[[1, "0/5000123"]])
    pull(dirs)
    put_base(source, "20270101T000000000Z", start_segment=7, flaw={"created": NOW})
    with pytest.raises(BackupError, match="поза шляхом відновлення"):
        pull(dirs, now=NOW + 60)


def test_the_exact_bounds_of_a_base_reach_the_second_copy(dirs):
    source, out = dirs
    fill(source)
    put_base(source, "20261231T000000000Z", flaw={"checkpoint_lsn": "0/2000060", "end_lsn": "0/2000100"})
    pull(dirs)
    m = json.loads((out / "base" / "20261231T000000000Z" / "manifest.json").read_text(encoding="utf-8"))
    assert (m["checkpoint_lsn"], m["end_lsn"]) == ("0/2000060", "0/2000100")


@pytest.mark.parametrize("field", ["checkpoint_lsn", "end_lsn"])
@pytest.mark.parametrize("value", [5, None, "x", "0/2000060; rm"])
def test_malformed_bounds_of_a_base_are_refused(dirs, field, value):
    source, out = dirs
    fill(source)
    put_base(source, "20261231T000000000Z", flaw={field: value})
    with pytest.raises(BackupError, match="поля опису не сходяться"):
        pull(dirs)
    assert not (out / "base" / "20261231T000000000Z" / "manifest.json").exists()


@pytest.mark.parametrize("received", [None, "soon", True, float("nan")])
@pytest.mark.parametrize("label", ["20261201T000000000Z", "20261231T000000000Z"])   # стара й найновіша
def test_a_base_without_a_receive_time_is_a_clear_failure_and_nothing_is_pruned(dirs, received, label):
    """Теку скопіювали руками з машини копій: у її описі немає часу отримання, тож судити про вік нема за чим."""
    source, out = dirs
    three_old_bases(source)
    pull(dirs)
    path = out / "base" / label / "manifest.json"
    m = json.loads(path.read_text(encoding="utf-8"))
    m.pop("received")
    path.write_text(json.dumps(m if received is None else {**m, "received": received}), encoding="utf-8")
    with pytest.raises(BackupError, match=f"{label}.*часу отримання"):
        offsite_pitr.check_pitr(out, 26, 26, NOW)
    put_wal(source, 22)
    with pytest.raises(BackupError, match="часу отримання"):
        pull(dirs, now=NOW + 60, keep_days=0.0001)
    assert len(list((out / "base").iterdir())) == 3
    assert (out / "wal" / TL / (walarchive.segment_name(TL, 22) + ".age")).exists()   # новий WAL при цьому береться
