"""Базові копії для PITR: розбір backup_label, потрібні сегменти WAL, прибирання. Саме відновлення перевіряє scripts/ha_pitr_drill.sh."""
import json
import time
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


def fake_base(out: Path, label: str, created: float, start_lsn: str, suspect=False, timeline=1):
    d = out / "base" / label
    d.mkdir(parents=True)
    (d / "base.tar.age").write_bytes(b"x")
    (d / "manifest.json").write_text(json.dumps({"label": label, "file": "base.tar.age", "created": created, "suspect": suspect,
                                                 "start_lsn": start_lsn, "timeline": timeline}))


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
