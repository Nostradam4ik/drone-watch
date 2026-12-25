"""Прийом подій датчиків з MQTT: підписка на dronewatch/events/#, тіло = одна подія або масив подій (JSON).

Подія з топіка <префікс>/<id> має належати датчику <id>: брокер за ACL пускає датчик лише в його власний топік
(deploy/mosquitto.acl), а сервіс перевіряє, що sensor_id у події збігається з топіком. Разом це означає, що навіть
автентифікований датчик не може видавати події за інший. Невідповідність рахується як events_unauthorized.

Жодне повідомлення не сміє зупинити прийом: через один потік ідуть події ВСІХ датчиків. Тому обробник не випускає помилок, а
якщо мережевий цикл усе ж упав (помилка в бібліотеці), status() каже «не підключено», і цикл стартує знову."""
import json
import logging
import ssl
import threading
import time
import traceback
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.client import ConnectFlags, DisconnectFlags, MQTTMessage
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from dronewatch.service.engine import Engine

DEFAULT_TOPIC = "dronewatch/events/#"
MAX_PAYLOAD_BYTES = 1_048_576   # 1 МіБ, як тіло HTTP-запиту; те саме число в mosquitto.conf (message_size_limit)
RESTART_DELAY_S = 1.0           # пауза перед новим стартом мережевого циклу, що впав
STOP_TIMEOUT_S = 10.0
log = logging.getLogger("dronewatch.mqtt")


def tls_context(ca_cert: str | None = None) -> ssl.SSLContext:
    """Контекст TLS для клієнта: сертифікат брокера й ім'я хоста перевіряються обов'язково (CERT_REQUIRED, check_hostname),
    не нижче TLS 1.2. З ca_cert довіряємо ЛИШЕ цьому CA (а не всім системним), без нього системному сховищу.
    Перевірку не вимкнути: небезпечного режиму «не перевіряти сертифікат» тут свідомо немає."""
    ctx = ssl.create_default_context(cafile=ca_cert) if ca_cert else ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _where(e: Exception) -> str:
    """Тип помилки й рядок коду, БЕЗ її тексту: у ньому може бути вміст повідомлення, а отже й ключ датчика."""
    frames = traceback.extract_tb(e.__traceback__)
    return f"{type(e).__name__}, {Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else type(e).__name__


class MqttIngest:
    def __init__(self, engine: Engine, host: str, port: int = 1883, topic: str = DEFAULT_TOPIC, username: str | None = None,
                 password: str | None = None, tls: bool = False, ca_cert: str | None = None) -> None:
        """tls або ca_cert вмикають TLS (ca_cert: довіряти лише цьому CA). Без TLS пароль і ключі ходять відкритим текстом."""
        self.engine, self.host, self.port, self.topic = engine, host, port, topic
        self.tls = bool(tls or ca_cert)
        self.connected = False
        self.subscribed = False
        self.since: float | None = None           # коли з'єднання стало робочим (monotonic)
        self.last_message: float | None = None    # коли востаннє прийшло повідомлення (monotonic)
        self._last_error: tuple[str, ...] | None = None   # щоб цикл перепідключення (кожні 1-15 с) не засипав лог однаковою помилкою
        # З use_username_as_clientid у брокері це ім'я однаково буде замінено на логін, але без нього воно мусить бути стабільним
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=username or "dronewatch-service")
        if username:
            self.client.username_pw_set(username, password)
        if self.tls:
            try:
                self.client.tls_set_context(tls_context(ca_cert))
            except (OSError, ssl.SSLError) as e:   # хибний шлях або не-PEM: краще впасти на старті зі зрозумілою причиною
                raise RuntimeError(f"MQTT TLS: не вдалося прочитати сертифікат CA «{ca_cert}»: {e}") from e
        self.client.reconnect_delay_set(min_delay=1, max_delay=15)
        self.client.on_connect = self._on_connect
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_disconnect = self._on_disconnect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_message = self._on_message
        self._stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name="dw-mqtt", daemon=True)

    def start(self) -> None:
        # connect_async: сервіс стартує, навіть якщо брокер ще не піднявся; перепідключається сам paho. Хибний порт падає тут
        self.client.connect_async(self.host, self.port, keepalive=30)
        self.thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self.client.disconnect()
        if self.thread.is_alive():
            self.thread.join(STOP_TIMEOUT_S)
        self.connected = self.subscribed = False

    def _run(self) -> None:
        """Мережевий потік. Власний, а не loop_start: той після помилки мовчки зникає, і прийом більше не повертається."""
        while not self._stopping.is_set():
            try:
                self.client.loop_forever(retry_first_connection=True)
            except Exception as e:
                self.connected = self.subscribed = False
                log.error("MQTT: мережевий цикл упав (%s), запускаю знову", _where(e))
            if not self._stopping.wait(RESTART_DELAY_S):
                self.client.connect_async(self.host, self.port, keepalive=30)

    def _report(self, key: tuple[str, ...], message: str, *args: object) -> None:
        if key != self._last_error:
            self._last_error = key
            log.error(message, *args)

    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: ConnectFlags, reason_code: ReasonCode,
                    properties: Properties | None) -> None:
        if self._stopping.is_set():   # зупинка застала paho посеред підключення
            client.disconnect()
            return
        self.connected = not reason_code.is_failure
        self.subscribed = False
        if self.connected:
            self._last_error = None
            self.since = time.monotonic()
            client.subscribe(self.topic, qos=0)  # QoS 0: застарілі вимірювання все одно нікому не потрібні
        else:   # пароль у повідомлення не потрапляє
            self._report(("connect", str(reason_code)), "MQTT: брокер %s:%s відхилив підключення (%s). Перевірте MQTT_USER і MQTT_PASSWORD",
                         self.host, self.port, reason_code)

    def _on_connect_fail(self, client: mqtt.Client, userdata: Any) -> None:
        # TCP/TLS-рукостискання не вдалося до будь-якої відповіді брокера. paho не передає причину, тож називаємо найімовірніші
        hint = ("Для TLS перевірте, що ca_cert це CA, яким підписано сертифікат брокера, і що ім'я хоста збігається з SAN сертифіката"
                if self.tls else "Перевірте адресу й порт брокера")
        self._report(("connect_fail",), "MQTT: не вдалося зʼєднатися з %s:%s. %s", self.host, self.port, hint)

    def _on_subscribe(self, client: mqtt.Client, userdata: Any, mid: int, reason_codes: list[ReasonCode],
                      properties: Properties | None) -> None:
        ok = all(not rc.is_failure for rc in reason_codes)
        self.subscribed = ok
        if not ok:   # не всі брокери так роблять: Mosquitto приймає й заборонену ACL підписку мовчки, див. status()["idle_s"]
            self._report(("subscribe",), "MQTT: брокер відмовив у підписці на %s (%s). "
                         "Перевірте право read цього користувача в ACL брокера", self.topic, [str(rc) for rc in reason_codes])

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, flags: DisconnectFlags, reason_code: ReasonCode,
                       properties: Properties | None) -> None:
        self.connected = self.subscribed = False

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: MQTTMessage) -> None:
        self.last_message = time.monotonic()
        try:
            self._accept(msg)
        except Exception as e:   # помилка звідси вбила б потік, спільний для всіх датчиків
            self.engine.count("events_rejected")
            self._report(("message", type(e).__name__), "MQTT: повідомлення не оброблено (%s)", _where(e))

    def _accept(self, msg: MQTTMessage) -> None:
        if len(msg.payload) > MAX_PAYLOAD_BYTES:
            self.engine.count("events_rejected")
            return
        try:
            data = json.loads(msg.payload)
        except (ValueError, RecursionError):   # RecursionError: дужки, вкладені глибше за стек розбирача
            self.engine.count("events_rejected")
            return
        events = data if isinstance(data, list) else [data]
        good = [e for e in events if isinstance(e, dict)]
        self.engine.count("events_rejected", len(events) - len(good))  # не-обʼєкти рахуємо як відхилені
        topic_sensor = msg.topic.rsplit("/", 1)[-1]
        own = [e for e in good if e.get("sensor_id") == topic_sensor]
        if len(own) != len(good):   # подія за іншого датчика в чужому топіку: підміна або хибно налаштований шлюз
            self.engine.count("events_unauthorized", len(good) - len(own))
        if own:
            self.engine.ingest(own)

    def status(self) -> dict[str, Any]:
        """connected: є з'єднання І прийнята підписка. idle_s: секунд без жодного повідомлення (None, якщо не підключені).
        Датчики шлють heartbeat щоскану, тож велике idle_s за робочого з'єднання майже напевно означає хибну ACL або
        топіки (Mosquitto приймає заборонену підписку мовчки й просто нічого не доставляє) чи те, що всі датчики мовчать."""
        ok = self.connected and self.subscribed
        marks = [t for t in (self.last_message, self.since) if t is not None]   # пізніше з двох: повідомлення чи (пере)підключення
        idle = round(time.monotonic() - max(marks), 1) if ok and marks else None
        return {"host": f"{self.host}:{self.port}", "connected": ok, "idle_s": idle, "tls": self.tls}
