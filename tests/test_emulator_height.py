import math
import random

import pytest

from dronewatch.emulator import emulate


@pytest.mark.parametrize("height", [30, 60, 90, None])
def test_radar_height_round_trip(height):
    radar = {"id": "r", "kind": "radar", "pos": [10, 20]}
    if height is not None:
        radar["height"] = height
    event = emulate.measure(random.Random(0), radar, (310, 420, 60), {}, (0, 0, 0))
    dz = 60 - (height or 0)
    assert (height or 0) + event["range_m"] * math.sin(math.radians(event["elevation_deg"])) == pytest.approx(60)
    assert event["range_m"] == pytest.approx(math.hypot(500, dz))


def test_sound_delay_uses_microphone_height():
    mic = {"label": "acoustic", "pos": [0, 0], "height": 30}
    target = emulate.Target("hover", [(0, 0, 40, 60), (10, 0, 40, 60)])
    assert emulate.heard_at(mic, target, 5) == pytest.approx(5 - 50 / emulate.SOUND_SPEED)
