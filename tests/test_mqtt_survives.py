"""Прийом MQTT не гине від жодного повідомлення: одне погане не сміє заглушити всі датчики. Мережеві тести йдуть справжнім
paho проти крихітного брокера на 127.0.0.1 (без TLS: його перевіряє test_tls.py)."""
import json
import logging
import re
import socket
import threading
import time
import types
from pathlib import Path

import pytest

pytest.importorskip("paho.mqtt.client")
from dronewatch.fusion.sim import default_sensors
from dronewatch.service import mqtt_in
from dronewatch.service.engine import Engine, Zone
from dronewatch.service.ha import RedisEventRelay
from dronewatch.service.mqtt_in import MqttIngest
from test_tls import _packet, _wait

ROOT = Path(__file__).resolve().parent.parent
TOPIC = "dronewatch/events/rf1"
DEEP = b"[" * 200_000   # невеликий JSON, глибший за стек розбирача: RecursionError, а не ValueError


def good() -> bytes:
    return json.dumps({"sensor_id": "rf1", "ts": time.time(), "azimuth_deg": 12.0}).encode()


def make_engine() -> Engine:
    return Engine(default_sensors(), [Zone("z", 600, "WARNING")])


def publish(payload: bytes, topic: str = TOPIC) -> bytes:
    name = topic.encode()
    body = len(name).to_bytes(2, "big") + name + payload
    size, n = b"", len(body)
    while True:
        n, digit = n >> 7, n & 127
        size += bytes([digit | (128 if n else 0)])
        if not n:
            return b"\x30" + size + body


class Broker:
    """CONNACK, SUBACK, потім пакети з `waves`: кожне нове підключення отримує наступну пачку."""

    def __init__(self, *waves: list[bytes]) -> None:
        self.waves, self.connects = list(waves), 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            try:
                while True:
                    first, body = _packet(conn)
                    if first >> 4 == 1:
                        self.connects += 1
                        conn.sendall(b"\x20\x02\x00\x00")
                    elif first >> 4 == 8:
                        conn.sendall(b"\x90\x03" + body[:2] + b"\x00")
                        for packet in self.waves.pop(0) if self.waves else []:
                            conn.sendall(packet)
                    elif first >> 4 == 12:
                        conn.sendall(b"\xd0\x00")
            except OSError:
                return

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def running():
    """Запускає MqttIngest проти брокера й прибирає обох після тесту."""
    opened = []

    def start(ingest: MqttIngest, broker: Broker) -> None:
        opened.append((ingest, broker))
        ingest.start()

    yield start
    for ingest, broker in opened:
        ingest.stop()
        broker.close()


def message(payload: bytes, topic: str = TOPIC) -> types.SimpleNamespace:
    return types.SimpleNamespace(payload=payload, topic=topic)


def test_a_deeply_nested_message_does_not_stop_the_other_sensors(running):
    engine, broker = make_engine(), Broker([publish(DEEP), publish(good())])
    ingest = MqttIngest(engine, "127.0.0.1", broker.port)
    running(ingest, broker)
    assert _wait(lambda: engine.stats["events_in"] == 1), "подія після поганого повідомлення не дійшла"
    assert engine.stats["events_rejected"] == 1
    assert ingest.status()["connected"] and broker.connects == 1, "погане повідомлення не рве зʼєднання"


def test_an_oversized_message_is_rejected_before_parsing(monkeypatch):
    engine = make_engine()
    ingest = MqttIngest(engine, "localhost")
    monkeypatch.setattr(mqtt_in.json, "loads", lambda _: pytest.fail("завелике повідомлення не має доходити до розбору"))
    ingest._on_message(None, None, message(b" " * (mqtt_in.MAX_PAYLOAD_BYTES + 1)))
    assert engine.stats["events_rejected"] == 1


def test_a_message_of_exactly_the_limit_is_accepted():
    engine = make_engine()
    MqttIngest(engine, "localhost")._on_message(None, None, message(good().ljust(mqtt_in.MAX_PAYLOAD_BYTES)))
    assert engine.stats["events_in"] == 1


def test_an_unexpected_error_is_counted_and_logged_once_without_the_payload(monkeypatch, caplog):
    engine = make_engine()
    ingest = MqttIngest(engine, "localhost")

    def broken(events):
        raise RuntimeError(f"текст із вмістом {events}")

    monkeypatch.setattr(engine, "ingest", broken)
    secret = json.dumps({"sensor_id": "rf1", "key": "SENSOR-SECRET"}).encode()
    with caplog.at_level(logging.ERROR, logger="dronewatch.mqtt"):
        for _ in range(3):
            ingest._on_message(None, None, message(secret))
    assert engine.stats["events_rejected"] == 3
    assert len(caplog.records) == 1 and "RuntimeError" in caplog.text
    assert "SENSOR-SECRET" not in caplog.text


def test_a_topic_that_cannot_be_decoded_is_rejected():
    class BadTopic:
        payload = good()

        @property
        def topic(self) -> str:   # так поводиться paho: назву топіка він декодує саме тут
            return b"\xff".decode()

    engine = make_engine()
    MqttIngest(engine, "localhost")._on_message(None, None, BadTopic())
    assert engine.stats["events_rejected"] == 1 and engine.stats["events_in"] == 0


def test_a_crashed_network_loop_is_visible_and_starts_again(running, monkeypatch, caplog):
    monkeypatch.setattr(mqtt_in, "RESTART_DELAY_S", 0.7)
    engine, broker = make_engine(), Broker([publish(good())], [publish(good())])
    ingest = MqttIngest(engine, "127.0.0.1", broker.port)
    working = ingest.client.on_message

    def crash_once(*_):
        ingest.client.on_message = working
        raise RuntimeError("збій у бібліотеці")

    ingest.client.on_message = crash_once
    with caplog.at_level(logging.ERROR, logger="dronewatch.mqtt"):
        running(ingest, broker)
        assert _wait(lambda: "RuntimeError" in caplog.text)
        assert not ingest.status()["connected"], "мертвий прийом не сміє виглядати живим"
        assert _wait(lambda: engine.stats["events_in"] == 1), "прийом не піднявся сам"
    assert ingest.status()["connected"] and broker.connects == 2


@pytest.mark.parametrize("reachable", [True, False])
def test_stop_ends_the_network_thread(reachable):
    broker = Broker()
    if not reachable:
        broker.close()
    ingest = MqttIngest(make_engine(), "127.0.0.1", broker.port)
    ingest.start()
    if reachable:
        assert _wait(lambda: ingest.status()["connected"])
    ingest.stop()
    assert not [t for t in threading.enumerate() if t is ingest.thread], "потік лишився після зупинки"
    assert not ingest.status()["connected"]
    broker.close()


def test_an_invalid_port_fails_at_start():
    with pytest.raises(ValueError):
        MqttIngest(make_engine(), "127.0.0.1", 0).start()


def test_stop_before_start_is_harmless():
    MqttIngest(make_engine(), "127.0.0.1", 1).stop()


@pytest.mark.parametrize("conf", ["deploy/mosquitto.conf", "deploy/ha-cluster/mosquitto/mosquitto.conf"])
def test_the_broker_drops_what_the_service_would_reject(conf):
    """Інакше брокер доставляє до 256 МБ одним повідомленням, і сервіс тримає його в памʼяті, перш ніж відкинути."""
    limit = re.search(r"^message_size_limit (\d+)$", (ROOT / conf).read_text(encoding="utf-8"), re.M)
    assert limit and int(limit[1]) == mqtt_in.MAX_PAYLOAD_BYTES


def test_the_standby_relay_ignores_deeply_nested_json():
    assert RedisEventRelay._decode(DEEP) == []
