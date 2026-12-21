"""Dependabot не повинен пропонувати того, що CI не перевіряє: наші локальні образи (їх немає в жодному реєстрі)
і стрибки версій, після яких наявні дані не відкриються (CI щоразу піднімає порожній кластер і цього не бачить)."""
import re
from fnmatch import fnmatch
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
UPDATES = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))["updates"]
MAJOR = "version-update:semver-major"
MINOR = "version-update:semver-minor"


def dependency_name(image: str) -> str:
    """Ім'я, яким Dependabot називає образ: без реєстру й тега (quay.io/coreos/etcd:v3.5.17 -> coreos/etcd)."""
    parts = image.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0]):
        parts = parts[1:]
    return "/".join(parts).split("@")[0].split(":")[0]


def images(entry: dict) -> set[str]:
    """Образи, які Dependabot знаходить у каталогах цього запису."""
    found = []
    for directory in entry.get("directories") or [entry["directory"]]:
        folder = ROOT / directory.lstrip("/")
        if entry["package-ecosystem"] == "docker-compose":
            for path in folder.glob("*compose*.yml"):
                services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
                found += [s["image"] for s in services.values() if "image" in s]
        else:
            for path in folder.glob("*Dockerfile"):
                found += re.findall(r"^FROM\s+(\S+)", path.read_text(encoding="utf-8"), re.M)
    return {dependency_name(image) for image in found}


def seen(matches) -> list[tuple[dict, str]]:
    """Усі пари (запис, образ) із записів docker і docker-compose, де образ підходить під умову."""
    return [(entry, name) for entry in UPDATES if entry["package-ecosystem"] in ("docker", "docker-compose")
            for name in sorted(images(entry)) if matches(name)]


def rules(entry: dict, name: str) -> list[dict]:
    return [rule for rule in entry.get("ignore", []) if fnmatch(name, rule["dependency-name"])]


def ignored_update_types(entry: dict, name: str) -> set[str]:
    return {kind for rule in rules(entry, name) for kind in rule.get("update-types", [])}


def test_our_local_images_are_never_looked_up():
    local = seen(lambda name: name.startswith("dw-"))
    assert {name for _, name in local} >= {"dw-patroni", "dw-backup", "dw-service"}
    for entry, name in local:
        # лише правило без версій викидає образ ДО звернення в реєстр
        assert any(set(rule) == {"dependency-name"} for rule in rules(entry, name)), name


def test_postgres_major_versions_are_not_proposed():
    postgres = seen(lambda name: name == "postgres")
    assert postgres
    for entry, name in postgres:
        assert ignored_update_types(entry, name) == {MAJOR}, entry


def test_etcd_minor_and_major_versions_are_not_proposed():
    etcd = seen(lambda name: name == "coreos/etcd")
    assert etcd
    for entry, name in etcd:
        # виправлення 3.5.x і далі пропонуються
        assert ignored_update_types(entry, name) == {MAJOR, MINOR}, entry


def test_patroni_major_versions_are_not_proposed():
    """Patroni 5.0.0 не підвищував репліку, яку Patroni ще не вніс у /sync (репетиція на sim): мажор лише вручну."""
    entries = [e for e in UPDATES if e["package-ecosystem"] == "pip" and e["directory"].endswith("/patroni")]
    assert len(entries) == 1
    assert ignored_update_types(entries[0], "patroni") == {MAJOR}
