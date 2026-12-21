"""Образи ставлять лише зафіксовані версії з хешами (pip --require-hashes). Lock мусить відповідати тому, що оголошено:
інакше оновлення залежності в pyproject.toml (зокрема від Dependabot) тихо не дійде до образу."""

import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent
PATRONI = ROOT / "deploy" / "ha-cluster" / "patroni"
LOCKS = [ROOT / "requirements-lock.txt", PATRONI / "requirements-build.txt", PATRONI / "requirements.txt"]
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)")   # extra в дужках (так пише Dependabot) пропускаємо


def entries(path: Path) -> list[tuple[str, str, str]]:
    """(пакет, версія, увесь запис з хешами) на кожен закріплений пакет: запис тягнеться рядками, поки є `\\` у кінці."""
    found, block = [], []
    for line in path.read_text(encoding="utf-8").splitlines():
        if PIN.match(line):
            block = [line]
        elif block:
            block.append(line)
        if block and not line.endswith("\\"):
            m = PIN.match(block[0])
            assert m
            found.append((canonicalize_name(m.group(1)), m.group(2), "\n".join(block)))
            block = []
    return found


def check_allowed(wanted: list[str], path: Path) -> None:
    locked: dict[str, list[str]] = {}
    for name, version, _ in entries(path):
        locked.setdefault(name, []).append(version)
    for text in wanted:
        req = Requirement(text)
        versions = locked.get(canonicalize_name(req.name))
        assert versions, f"{req.name} немає в {path.name}: перегенеруйте lock (команда в його заголовку)"
        assert all(req.specifier.contains(v, prereleases=True) for v in versions), (text, versions, path.name)


def test_service_and_backup_images_get_versions_that_pyproject_allows():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = project["project"]["optional-dependencies"]
    check_allowed(
        project["project"]["dependencies"] + extras["redis"] + extras["postgres"] + project["build-system"]["requires"],
        ROOT / "requirements-lock.txt",
    )


@pytest.mark.parametrize("source", ["requirements.in", "requirements-build.in"])
def test_patroni_image_gets_versions_that_its_input_allows(source):
    wanted = [line for line in (PATRONI / source).read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    check_allowed(wanted, PATRONI / source.replace(".in", ".txt"))


@pytest.mark.parametrize("path", LOCKS, ids=lambda p: str(p.relative_to(ROOT)).replace("\\", "/"))
def test_every_locked_package_is_checked_by_hash(path):
    found = entries(path)
    assert found, path
    assert [name for name, _, block in found if "--hash=sha256:" not in block] == []


def test_a_pin_with_extras_is_read_like_any_other(tmp_path):
    """Dependabot пише закріплення з extra (`patroni[etcd3]==5.0.0`), uv без нього (`patroni==5.0.0`). Обидва мають читатись:
    нерозпізнаний рядок мовчки випадав би з обох перевірок, і версії, і хешу."""
    lock = tmp_path / "requirements.txt"
    lock.write_text("patroni[etcd3]==5.0.0 \\\n    --hash=sha256:" + "a" * 64 + "\n    # via -r requirements.in\n"
                    "ydiff==1.4.2\n", encoding="utf-8")
    assert [(name, version, "--hash=sha256:" in block) for name, version, block in entries(lock)] == [
        ("patroni", "5.0.0", True), ("ydiff", "1.4.2", False)]
