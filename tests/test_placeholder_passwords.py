"""Пароль-заповнювач CHANGE_ME з env.example публічний: з ним не стартує жоден компонент кластера."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from dronewatch.service import app_bootstrap, config

CLUSTER = Path(__file__).resolve().parent.parent / "deploy" / "ha-cluster"
SH = shutil.which("sh")
PATRONI = {"CLUSTER_SCOPE": "dw", "NODE_NAME": "node-a", "NODE_IP": "10.0.0.1", "A_IP": "10.0.0.1", "B_IP": "10.0.0.2", "W_IP": "10.0.0.3"}
SCRIPTS = {   # скрипт: (решта змінних, паролі)
    "patroni/entrypoint.sh": (PATRONI, ["PG_SUPERUSER_PASSWORD", "PG_REPLICATION_PASSWORD", "DW_OWNER_PASSWORD", "DW_APP_PASSWORD",
                                        "DW_BACKUP_PASSWORD", "DW_WALRECV_PASSWORD"]),
    "redis/entrypoint.sh": ({"NODE_IP": "10.0.0.1"}, ["REDIS_PASSWORD"]),
    "sentinel/entrypoint.sh": ({"NODE_IP": "10.0.0.1", "A_IP": "10.0.0.1"}, ["REDIS_PASSWORD"]),
    "backup/entrypoint.sh": ({"BACKUP_DSN": "x", "BACKUP_RECIPIENT": "x"}, ["DRONEWATCH_PG_PASSWORD", "DW_WALRECV_PASSWORD"]),
    "backup/walreceiver-entrypoint.sh": ({"WALRECV_DSN": "x", "BACKUP_RECIPIENT": "x"}, ["DW_WALRECV_PASSWORD"]),
}
CASES = [(s, p) for s, (_, passwords) in SCRIPTS.items() for p in passwords]


def start(tmp_path: Path, script: str, passwords: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Перша справжня дія кожного скрипта це install або mktemp: підставні програми зупиняють його там із кодом 99."""
    for name in ("install", "mktemp"):
        stub = tmp_path / name
        stub.write_text("#!/bin/sh\nexit 99\n", newline="\n")
        stub.chmod(0o755)
    env = {**SCRIPTS[script][0], **passwords, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    assert SH is not None
    return subprocess.run([SH, str(CLUSTER / script)], env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)


@pytest.mark.skipif(SH is None, reason="потрібен sh")
@pytest.mark.parametrize(("script", "name"), CASES)
def test_entrypoint_refuses_the_placeholder(tmp_path, script, name):
    good = dict.fromkeys(SCRIPTS[script][1], "a-real-password")
    assert start(tmp_path, script, good).returncode == 99, "зі справжніми паролями скрипт іде далі"
    done = start(tmp_path, script, {**good, name: "CHANGE_ME"})
    assert done.returncode not in (0, 99) and name in done.stderr and "CHANGE_ME" in done.stderr


@pytest.mark.parametrize("name", ["DRONEWATCH_PG_PASSWORD", "DRONEWATCH_REDIS_PASSWORD", "MQTT_PASSWORD"])
def test_service_refuses_the_placeholder(tmp_path, monkeypatch, name):
    path = tmp_path / "c.yaml"
    path.write_text("mode: demo\n", encoding="utf-8")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "i.db"))
    monkeypatch.setenv(name, "CHANGE_ME")
    with pytest.raises(ValueError, match=name):
        app_bootstrap.build_runtime(config.load(path))


def test_every_placeholder_in_env_example_is_covered():
    lines = (CLUSTER / "env.example").read_text(encoding="utf-8").splitlines()
    names = {line.split("=")[0] for line in lines if line.endswith("=CHANGE_ME")}
    assert names == {p for _, p in CASES if p != "DRONEWATCH_PG_PASSWORD"} | {"MQTT_PASSWORD"}
