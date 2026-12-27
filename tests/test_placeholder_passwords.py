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


CONFS = {"redis": "requirepass", "sentinel": "sentinel auth-pass dw"}
HASHED = "user default on sanitize-payload #442cbf3fdf0f24777036e660c32d6e4b5f7621231bff2754673c5a188a2f614a ~* &* +@all"


def start_with_saved_conf(tmp_path: Path, who: str, conf: str) -> subprocess.CompletedProcess[str]:
    """Скрипт той самий, лише том /data підмінено каталогом тесту."""
    data = tmp_path / "data"
    data.mkdir()
    (data / f"{who}.conf").write_text(conf, newline="\n")
    script = tmp_path / "entrypoint.sh"
    text = (CLUSTER / who / "entrypoint.sh").read_text(encoding="utf-8").replace("/data", data.as_posix())
    script.write_text(text, encoding="utf-8", newline="\n")
    for name, code in (("install", 0), ("setpriv", 99)):
        (tmp_path / name).write_text(f"#!/bin/sh\nexit {code}\n", newline="\n")
        (tmp_path / name).chmod(0o755)
    env = {**SCRIPTS[f"{who}/entrypoint.sh"][0], "REDIS_PASSWORD": "a-real-password",
           "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    assert SH is not None
    return subprocess.run([SH, str(script)], env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)


@pytest.mark.skipif(SH is None, reason="потрібен sh")
@pytest.mark.parametrize("who", list(CONFS))
def test_saved_redis_config_with_the_placeholder_is_refused(tmp_path, who):
    """Файл у томі пишеться один раз: новий пароль у .env його не міняє. Redis ще й дописує хеш пароля рядком user default."""
    for i, line in enumerate((f'{CONFS[who]} "CHANGE_ME"', HASHED)):
        (tmp_path / str(i)).mkdir()
        done = start_with_saved_conf(tmp_path / str(i), who, f'requirepass "a-real-password"\n{line}\n')
        assert done.returncode == 1 and f"{who}.conf" in done.stderr, line
        assert "a-real-password" not in done.stderr


@pytest.mark.skipif(SH is None, reason="потрібен sh")
@pytest.mark.parametrize("who", list(CONFS))
def test_saved_redis_config_with_a_real_password_is_kept(tmp_path, who):
    conf = 'requirepass "a-real-password"\nreplicaof 10.0.0.2 6379\n'
    assert start_with_saved_conf(tmp_path, who, conf).returncode == 99
    assert (tmp_path / "data" / f"{who}.conf").read_text() == conf


def test_service_refuses_the_placeholder_from_the_config_file(monkeypatch):
    monkeypatch.setenv("DB_PATH", ":memory:")
    monkeypatch.delenv("MQTT_PASSWORD", raising=False)
    cfg = config.Config(mqtt=config.MqttCfg(host="localhost", username="test", password="CHANGE_ME", tls=True))
    monkeypatch.setattr(app_bootstrap, "MqttIngest", lambda *a, **kw: a)
    with pytest.raises(ValueError, match=r"mqtt\.password"):
        app_bootstrap.build_runtime(cfg)
    monkeypatch.setenv("MQTT_PASSWORD", "a-real-password")   # змінна перекриває конфіг, тож діє справжній пароль
    assert app_bootstrap.build_runtime(cfg).mqtt[5] == "a-real-password"


@pytest.mark.parametrize(("section", "env"), [("ha", "DRONEWATCH_HA_REDIS_URL"), ("dashboard", "DRONEWATCH_REDIS_URL")])
def test_service_refuses_the_placeholder_inside_a_redis_url(monkeypatch, section, env):
    pytest.importorskip("redis")
    monkeypatch.delenv(env, raising=False)
    cfg = config.Config()
    for url in ("rediss://:CHANGE_ME@redis:6379", "rediss://:CHANGE%5FME@redis:6379", "rediss://redis:6379?password=CHANGE%5FME"):
        getattr(cfg, section).redis_url = url
        with pytest.raises(ValueError, match="redis_url") as e:
            app_bootstrap.refuse_placeholder_passwords(cfg)
        assert "redis:6379" not in str(e.value)
    for url in ("rediss://:real%5Fpassword@redis:6379", "rediss://:real@CHANGE_ME:6379", "rediss://CHANGE_ME:real@redis:6379"):
        getattr(cfg, section).redis_url = url   # закодований справжній пароль; заповнювач не в паролі
        app_bootstrap.refuse_placeholder_passwords(cfg)
    getattr(cfg, section).redis_url = "rediss://:CHANGE_ME@redis:6379"
    monkeypatch.setenv(env, "rediss://:a-real-password@redis:6379")
    app_bootstrap.refuse_placeholder_passwords(cfg)
    monkeypatch.setenv(env, "rediss://:CHANGE_ME@redis:6379")
    with pytest.raises(ValueError, match=env):
        app_bootstrap.refuse_placeholder_passwords(cfg)


def test_every_placeholder_in_env_example_is_covered():
    lines = (CLUSTER / "env.example").read_text(encoding="utf-8").splitlines()
    names = {line.split("=")[0] for line in lines if line.endswith("=CHANGE_ME")}
    assert names == {p for _, p in CASES if p != "DRONEWATCH_PG_PASSWORD"} | {"MQTT_PASSWORD"}
