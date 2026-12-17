"""Розстановку датчиків змінили між перевіркою пакета подій і його кладенням у буфер: події прибраного датчика не мають
дійти до скану (раніше два скани поспіль падали з KeyError)."""
import pytest

from dronewatch.fusion.models import Sensor
from dronewatch.service import engine as engine_module
from dronewatch.service.engine import Engine, Zone

RADAR = Sensor("radar1", "radar", (0, 0, 0), (5.0, 0.012, 0.026), 0.95, 1500, 0.0, "radar")
RF = Sensor("rf1", "bearing", (400, -300, 0), (0.02,), 0.95, 1500, 0.0, "rf")


def test_events_of_a_sensor_removed_meanwhile_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    eng = Engine([RADAR, RF], [Zone("z", 600, "WARNING")], clock=lambda: 1000.0)
    real_screen = engine_module.screen

    def screen_then_change_layout(*args, **kwargs):
        screened = real_screen(*args, **kwargs)
        eng.set_sensors([RADAR])   # інший потік: rf1 прибрано, коли пакет уже перевірений
        return screened

    monkeypatch.setattr(engine_module, "screen", screen_then_change_layout)
    result = eng.ingest_detailed([{"sensor_id": "rf1", "ts": 1000.0, "azimuth_deg": 10.0, "drone_model": "geran-2"}])
    assert result.accepted == 0 and result.rejected == 1
    assert eng.intake.buffer == [] and eng.intake.ident_buffer == []
    for _ in range(3):
        eng.tick()
