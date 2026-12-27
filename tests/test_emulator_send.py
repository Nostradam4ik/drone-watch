from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from dronewatch.emulator import emulate


@pytest.mark.parametrize("mqtt", [False, True])
def test_failed_connection_does_not_skip_other_sensors(monkeypatch, mqtt):
    calls = []

    def send(url, batch, key=None):
        sid = batch[0]["sensor_id"]
        calls.append(sid)
        assert (batch[0]["key"] if mqtt else key) == sid + "-key"
        if sid == "a":
            raise OSError("down")
        return {"accepted": 1, "rejected": 0}

    monkeypatch.setattr(emulate, "http", send)
    pubs = {sid: SimpleNamespace(publish=send) for sid in "abc"} if mqtt else {}
    totals = emulate.Totals()
    for _ in range(5):
        emulate.send_scan(SimpleNamespace(url="http://localhost", topic="t"), [{"id": s} for s in "abc"],
                          {s: s + "-key" for s in "abc"}, pubs, [{"sensor_id": s} for s in "abc"], totals)
    assert calls == list("abc" * 5)
    assert totals == emulate.Totals(sent=10)


def test_refused_key_still_stops_the_emulator(monkeypatch):
    def refused(*args, **kwargs):
        raise HTTPError("http://localhost", 401, "unauthorized", {}, None)

    monkeypatch.setattr(emulate, "http", refused)
    with pytest.raises(SystemExit, match="401"):
        emulate.send_scan(SimpleNamespace(url="http://localhost"), [{"id": "a"}], {}, {}, [{"sensor_id": "a"}], emulate.Totals())
