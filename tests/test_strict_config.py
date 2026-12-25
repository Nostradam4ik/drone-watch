"""Конфіг з помилкою не запускає сервіс: мовчки прийнята описка це зона без тривог або датчик не там, де він стоїть."""
import copy
from pathlib import Path

import pytest
import yaml

from dronewatch.service import config

ROOT = Path(__file__).resolve().parents[1]
GOOD = {
    "mode": "live", "auth": {"mode": "disabled"}, "dashboard": {"auth": "disabled"},
    "sensors": [{"id": "r1", "type": "radar", "position": [0, 0], "max_range": 1500, "noise": {"range_m": 5}}],
    "zones": [{"name": "z", "radius_m": 500, "level": "CRITICAL", "center": [10, 20]}],
}


def load(tmp_path, text: str) -> config.Config:
    path = tmp_path / "c.yaml"
    path.write_text(text, encoding="utf-8")
    return config.load(path)


def refused(tmp_path, change) -> str:
    raw = copy.deepcopy(GOOD)
    change(raw)
    with pytest.raises(SystemExit) as e:
        load(tmp_path, yaml.safe_dump(raw))
    return str(e.value)


def test_good_config_is_accepted(tmp_path):
    assert load(tmp_path, yaml.safe_dump(GOOD)).zones[0].center == [10, 20]


@pytest.mark.parametrize(("change", "place", "hint"), [
    (lambda c: c["sensors"][0].update(latency=2), "sensors.0.latency", "latency_s"),
    (lambda c: c["sensors"][0]["noise"].update(azimut_deg=2), "sensors.0.noise.azimut_deg", "azimuth_deg"),
    (lambda c: c["zones"][0].update(centre=[1, 2]), "zones.0.centre", "center"),
    (lambda c: c.update(alert={"min_age_s": 1}), "alert", "alerts"),
    (lambda c: c.update(mqtt={"host": "b", "ca_crt": "x"}), "mqtt.ca_crt", "ca_cert"),
])
def test_unknown_field_is_named_with_a_hint(tmp_path, change, place, hint):
    message = refused(tmp_path, change)
    assert f"  {place}: невідоме поле" in message and f"«{hint}»" in message


def test_unknown_field_without_anything_similar(tmp_path):
    message = refused(tmp_path, lambda c: c.update(qwerty=1))
    assert "qwerty: невідоме поле" in message and "можливо" not in message


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize(("change", "place"), [
    (lambda c, v: c["sensors"][0].update(position=[v, 0]), "sensors.0.position.0"),
    (lambda c, v: c["sensors"][0].update(max_range=v), "sensors.0.max_range"),
    (lambda c, v: c["sensors"][0].update(bias={"range_m": v}), "sensors.0.bias.range_m"),
    (lambda c, v: c["zones"][0].update(center=[0, v]), "zones.0.center.1"),
    (lambda c, v: c["zones"][0].update(radius_m=v), "zones.0.radius_m"),
    (lambda c, v: c.update(scan_dt=v), "scan_dt"),
    (lambda c, v: c.update(alerts={"min_age_s": v}), "alerts.min_age_s"),
])
def test_numbers_must_be_finite(tmp_path, change, place, bad):
    assert f"  {place}: " in refused(tmp_path, lambda c: change(c, bad))


@pytest.mark.parametrize("center", [[], [5], [1, 2, 3]])
def test_zone_center_is_exactly_two_numbers(tmp_path, center):
    assert "zones.0.center: " in refused(tmp_path, lambda c: c["zones"][0].update(center=center))


def test_repeated_key_is_refused(tmp_path):
    """YAML мовчки лишає останній блок: перша зона просто зникла б."""
    text = yaml.safe_dump(GOOD) + "zones:\n- {name: b, radius_m: 9, level: WARNING}\n"
    with pytest.raises(SystemExit, match="«zones» задано двічі"):
        load(tmp_path, text)


def test_yaml_anchors_and_merge_still_work(tmp_path):
    text = yaml.safe_dump({k: v for k, v in GOOD.items() if k != "zones"}) + (
        "zones:\n- &a {name: a, radius_m: 9, level: WARNING}\n- {<<: *a, name: b}\n")
    zones = load(tmp_path, text).zones
    assert [(z.name, z.radius_m) for z in zones] == [("a", 9), ("b", 9)]


def test_repeated_merge_is_refused(tmp_path):
    """Другий «<<» в одному блоці мовчки замінив би перший: зони з нього зникли б."""
    text = yaml.safe_dump({k: v for k, v in GOOD.items() if k != "zones"}) + (
        "<<: {zones: [{name: a, radius_m: 9, level: WARNING}]}\n"
        "<<: {zones: [{name: b, radius_m: 9, level: WARNING}]}\n")
    with pytest.raises(SystemExit, match="«<<» задано двічі"):
        load(tmp_path, text)


def test_override_of_a_merged_key_is_not_a_repeat(tmp_path):
    """Явний ключ поверх «<<» це звичайний YAML, навіть коли такий блок сам іде в інший «<<» і будується вдруге."""
    text = yaml.safe_dump({k: v for k, v in GOOD.items() if k != "zones"}) + (
        "zones:\n- &a {name: a, radius_m: 9, level: WARNING}\n- &b {<<: *a, name: b}\n- {<<: *b, name: c, radius_m: 7}\n- {<<: [*b, *a], name: d}\n")
    assert [(z.name, z.radius_m) for z in load(tmp_path, text).zones] == [("a", 9), ("b", 9), ("c", 7), ("d", 9)]


@pytest.mark.parametrize("text", ["- 1\n- 2\n", "просто текст\n", "5: x\n", "[a]: 1\n", "? [a, b]\n: 1\n"])
def test_not_a_config_at_all_is_a_clear_error(tmp_path, text):
    with pytest.raises(SystemExit):
        load(tmp_path, text)


def test_error_does_not_print_values(tmp_path):
    message = refused(tmp_path, lambda c: c.update(mqtt={"host": "b", "pasword": "секрет-123"}))
    assert "«password»" in message and "секрет-123" not in message
    with pytest.raises(SystemExit) as e:
        load(tmp_path, "mqtt:\n  password: секрет-123\n  password: секрет-456\n")
    assert "рядок 3" in str(e.value) and "секрет" not in str(e.value)


@pytest.mark.parametrize("path", sorted([*ROOT.glob("deploy/config*.yaml"), *ROOT.glob("src/dronewatch/service/config*.yaml")]),
                         ids=lambda p: p.name + "-" + p.parent.name)
def test_shipped_configs_have_no_unknown_fields(path):
    message = ""
    try:
        config.load(path)
    except SystemExit as e:
        message = str(e)
    assert "невідоме поле" not in message and "двічі" not in message
    assert not message or "example" in path.name, message   # приклад навмисно не запускається, поки в ньому ключі-заглушки
