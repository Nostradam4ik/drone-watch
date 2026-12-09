"""Shell-скрипти машини копій із підставними програмами в PATH: коли приймач WAL зупиняється й коли йде сигнал «живий»."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="потрібен POSIX sh із сигналами")

BACKUP = Path(__file__).resolve().parent.parent / "deploy" / "ha-cluster" / "backup"


def stub(folder: Path, name: str, body: str) -> None:
    path = folder / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def wait_for(what, timeout: float = 20.0) -> None:
    end = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < end, "не дочекались"
        time.sleep(0.05)


class Run:
    def __init__(self, tmp_path: Path, script: str, env: dict[str, str]):
        self.log = tmp_path / "log"
        self.log.touch()
        env = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "LOG": str(self.log), "FLAGS": str(tmp_path), **env}
        self.proc = subprocess.Popen(["sh", str(BACKUP / script)], env=env, start_new_session=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines()

    def kill(self) -> None:
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()


@pytest.fixture
def receiver(tmp_path):
    (tmp_path / "bin").mkdir()
    stub(tmp_path / "bin", "pg_receivewal", 'echo "rx start" >> "$LOG"\ntrap \'echo "rx stop" >> "$LOG"; exit 0\' TERM INT\n'
         'while [ ! -e "$FLAGS/rx-dies" ]; do sleep 0.1; done\nrm "$FLAGS/rx-dies"\necho "rx died" >> "$LOG"\nexit 1\n')
    stub(tmp_path / "bin", "dronewatch-backup", 'case " $* " in *" --once "*) ;; *) exec sleep 600 ;; esac\n'
         'if [ -e "$FLAGS/ship-fails" ]; then echo "ship fail" >> "$LOG"; exit 1; fi\necho "ship ok" >> "$LOG"\n')
    run = Run(tmp_path, "walreceiver-entrypoint.sh", {"WALRECV_DSN": "x", "DW_WALRECV_PASSWORD": "x", "BACKUP_RECIPIENT": "x",
                                                      "WAL_SHIP_INTERVAL_S": "0.2", "WAL_IN": str(tmp_path / "in")})
    run.flags = tmp_path
    yield run
    run.kill()


def test_receiver_stop_ships_what_is_left_after_receiving_ends(receiver):
    wait_for(lambda: "ship ok" in receiver.lines())
    receiver.proc.send_signal(signal.SIGTERM)
    assert receiver.proc.wait(20) == 0
    after = receiver.lines()[receiver.lines().index("rx stop"):]
    assert "ship ok" in after


def test_failing_shipping_pauses_receiving_and_resumes_it(receiver):
    """Диск копій повний: приймати далі означає підтверджувати серверу WAL, який лежить лише в памʼяті."""
    wait_for(lambda: "ship ok" in receiver.lines())
    (receiver.flags / "ship-fails").touch()
    wait_for(lambda: "rx stop" in receiver.lines())
    time.sleep(1)
    assert receiver.proc.poll() is None and receiver.lines().count("rx start") == 1
    (receiver.flags / "ship-fails").unlink()
    wait_for(lambda: receiver.lines().count("rx start") == 2)


def test_dead_receiver_does_not_take_unshipped_wal_with_it(receiver):
    wait_for(lambda: "ship ok" in receiver.lines())
    (receiver.flags / "ship-fails").touch()
    (receiver.flags / "rx-dies").touch()
    wait_for(lambda: "rx died" in receiver.lines() or "rx stop" in receiver.lines())
    time.sleep(1)
    assert receiver.proc.poll() is None   # tmpfs зник би разом із контейнером
    (receiver.flags / "ship-fails").unlink()
    wait_for(lambda: receiver.lines().count("rx start") == 2)   # збережено, приймання відновилось у тому самому контейнері


def test_dead_receiver_ends_the_container_when_everything_is_shipped(receiver):
    wait_for(lambda: "ship ok" in receiver.lines())
    (receiver.flags / "rx-dies").touch()
    assert receiver.proc.wait(20) == 1
    assert receiver.lines()[-1] == "ship ok"


def scheduled(tmp_path: Path, wal: str, dump_fails: bool) -> list[str]:
    (tmp_path / "bin").mkdir()
    for name in ("initdb", "pg_ctl"):
        stub(tmp_path / "bin", name, "exit 0\n")
    stub(tmp_path / "bin", "dronewatch-backup", 'echo "$1 heartbeat=${DRONEWATCH_HEARTBEAT_URL:-none}" >> "$LOG"\n'
         '[ "$1" = run ] && [ -e "$FLAGS/dump-fails" ] && exit 1\nexit 0\n')
    if dump_fails:
        (tmp_path / "dump-fails").touch()
    run = Run(tmp_path, "entrypoint.sh", {"BACKUP_DSN": "x", "BASEBACKUP_DSN": "x", "BACKUP_RECIPIENT": "x", "DRONEWATCH_PG_PASSWORD": "x",
                                          "BACKUP_INTERVAL_S": "600", "BACKUP_WAL": wal, "DRONEWATCH_HEARTBEAT_URL": "url"})
    try:
        wait_for(lambda: len(run.lines()) >= (2 if wal == "1" else 1))
        return run.lines()
    finally:
        run.kill()


def test_one_heartbeat_per_cycle_when_both_succeed(tmp_path):
    assert scheduled(tmp_path, "1", False) == ["run heartbeat=none", "basebackup heartbeat=url"]


def test_no_heartbeat_when_the_dump_failed(tmp_path):
    assert scheduled(tmp_path, "1", True) == ["run heartbeat=none", "basebackup heartbeat=none"]


def test_without_wal_the_dump_keeps_its_heartbeat(tmp_path):
    assert scheduled(tmp_path, "0", False) == ["run heartbeat=url"]
