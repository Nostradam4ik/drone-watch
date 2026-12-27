"""Побудова компонентів сервісу з конфігурації."""
import logging
import os
import socket
from pathlib import Path
from typing import Any

from dronewatch.fusion.models import Sensor
from dronewatch.service import config, dashboard_redis, ha, layout
from dronewatch.service.ai.indexer import AlertIndexer
from dronewatch.service.ai.llm import MistralClient
from dronewatch.service.ai.rag import IncidentIndex
from dronewatch.service.app_runtime import AiRuntime, Runtime, default_db_path
from dronewatch.service.audit import VerifyResult
from dronewatch.service.auth import SensorAuth
from dronewatch.service.dashboard_auth import (
    LoginLimiter,
    SessionStore,
    UserEntry,
    Users,
    check_redis_url,
)
from dronewatch.service.dashboard_web import DashboardAccess
from dronewatch.service.demo import DemoSource, make_sensors
from dronewatch.service.engine import WRITE_WAIT_S, Engine, Zone
from dronewatch.service.mqtt_in import MqttIngest
from dronewatch.service.occlusion import Buildings, LineOfSight, load_trees
from dronewatch.service.pg_lease import PgLeaseStore
from dronewatch.service.replay import ReplayOptions
from dronewatch.service.store import open_store, probe
from dronewatch.service.terrain import Terrain

log = logging.getLogger("dronewatch")


def build_engine(cfg: config.Config, sensors: list[Sensor], db_path: str, zones: list[Zone] | None = None,
                 standby: bool = False, terrain: Terrain | None = None, terrain_error: str | None = None) -> Engine:
    required = cfg.mode == "live" and cfg.auth.mode == "required"
    auth = SensorAuth({s.id: s.key_sha256 for s in cfg.sensors if s.key_sha256}) if required else None
    if cfg.mode == "live" and auth is None:
        log.warning("автентифікацію датчиків вимкнено (auth.mode: disabled): будь-хто з доступом до /api/events чи брокера "
                    "може підкидати події й підробляти heartbeat")
    return Engine(sensors, zones if zones is not None else config.build_zones(cfg), db_path=db_path, scan_dt=cfg.scan_dt,
                  min_age_s=cfg.alerts.min_age_s, require_radar=cfg.alerts.require_radar_in_cover,
                  max_coast=cfg.alerts.max_coast_scans, sensor_timeout_s=cfg.sensor_timeout_s,
                  max_events_per_sensor=cfg.max_events_per_sensor_scan, max_tracks=cfg.max_tracks, auth=auth,
                  origin=(cfg.origin.lat, cfg.origin.lon),
                  replay=ReplayOptions(cfg.replay.before_s, cfg.replay.after_s, cfg.replay.step_s, cfg.replay.retention_days,
                                       max_mb=cfg.replay.max_mb)
                  if cfg.replay.enabled else None, standby=standby, terrain=terrain, terrain_error=terrain_error,
                  write_wait_s=WRITE_WAIT_S)


def build_mqtt(cfg: config.Config, engine: Engine) -> MqttIngest | None:
    """Підписка на MQTT, якщо задано брокер (конфіг або MQTT_HOST). Змінні оточення перекривають конфіг (зручно для docker)."""
    m = cfg.mqtt.model_dump() if cfg.mqtt else {}
    host = os.environ.get("MQTT_HOST", m.get("host"))
    if not host:
        return None
    user = os.environ.get("MQTT_USER", m.get("username"))
    ca = os.environ.get("MQTT_CA_CERT", m.get("ca_cert")) or None
    tls = bool(ca) or os.environ.get("MQTT_TLS", str(m.get("tls", False))).strip().lower() in ("1", "true", "yes", "on")
    if user and not tls:
        log.warning("MQTT без TLS: логін, пароль і ключі датчиків ідуть відкритим текстом. Задайте MQTT_CA_CERT "
                    "(або mqtt.ca_cert / mqtt.tls у конфігу), якщо брокер не на довіреному каналі")
    return MqttIngest(engine, host, int(os.environ.get("MQTT_PORT", m.get("port", 1883))), m.get("topic") or "dronewatch/events/#",
                      user, os.environ.get("MQTT_PASSWORD", m.get("password")), tls=tls, ca_cert=ca)


def build_ai(cfg: config.Config) -> AiRuntime | None:
    """AI-асистент — цілком необов'язковий шар. ai.enabled: false чи відсутній MISTRAL_API_KEY: сервіс все одно
    піднімається, лише /api/ai/ask повертає 503 з поясненням замість того, щоб відмовлятись стартувати."""
    if not cfg.ai.enabled:
        return None
    api_key = os.environ.get("MISTRAL_API_KEY")
    if not api_key:
        log.warning("ai.enabled: true, але MISTRAL_API_KEY не задано в оточенні: AI-асистент вимкнено "
                    "(/api/ai/ask відповідатиме 503)")
        return None
    llm = MistralClient(api_key, model=cfg.ai.model, embedding_model=cfg.ai.embedding_model)
    index = IncidentIndex(cfg.ai.qdrant_url, llm.embed)
    return AiRuntime(llm=llm, index=index, max_iterations=cfg.ai.max_tool_iterations,
                     limiter=LoginLimiter(max_failures=10, window_s=60.0),
                     indexer=AlertIndexer(index, cfg.ai.max_indexed_per_hour))


def load_line_of_sight(cfg: config.Config) -> LineOfSight | None:
    """Рельєф і будинки для лінії видимості. Немає файлу: так і працюємо, покриття каже, чого не враховано. Зіпсований файл: те саме,
    але ERROR у лозі, бо оператор вважатиме, що це враховано."""
    origin = (cfg.origin.lat, cfg.origin.lon)
    parts: dict[str, Any] = {}
    for key, loader, path in (("buildings", Buildings.load, Path(cfg.map.buildings)), ("terrain", Terrain.load, Path(cfg.map.dem))):
        if not path.is_file():
            continue
        try:
            parts[key] = loader(path, origin)
        except Exception:   # будь-яка помилка читання: сервіс не падає, але й не вдає, що це враховано
            log.exception("лінія видимості (%s): не вдалося прочитати %s, покриття буде без цього", key, path)
    if not parts:
        return None
    log.info("лінія видимості: %s", ", ".join(parts))
    return LineOfSight(**parts)


def load_tree_file(cfg: config.Config) -> Buildings | None:
    """Дерева для окремої галочки покриття. Немає файлу чи зіпсований: None, і відповідь на ?trees=true каже trees: false."""
    path = Path(cfg.map.trees)
    if not path.is_file():
        return None
    try:
        return load_trees(path, (cfg.origin.lat, cfg.origin.lon), cfg.map.tree_height_m)
    except Exception:
        log.exception("дерева: не вдалося прочитати %s, галочка дерев не працюватиме", path)
        return None


def refuse_placeholder_passwords(cfg: config.Config) -> None:
    """CHANGE_ME з env.example знає кожен, хто бачив репозиторій: з таким паролем сервіс не стартує."""
    found = {name: os.environ.get(name) for name in ("DRONEWATCH_PG_PASSWORD", "DRONEWATCH_REDIS_PASSWORD", "MQTT_PASSWORD")}
    # пароль може стояти й у конфігу; змінна його перекриває так само, як там, де він читається (build_mqtt, *_REDIS_URL)
    if cfg.mqtt and found["MQTT_PASSWORD"] is None:
        found["mqtt.password"] = cfg.mqtt.password
    for env, key, url in (("DRONEWATCH_HA_REDIS_URL", "ha.redis_url", cfg.ha.redis_url),
                          ("DRONEWATCH_REDIS_URL", "dashboard.redis_url", cfg.dashboard.redis_url)):
        effective = os.environ.get(env) or url
        found[env if os.environ.get(env) else key] = dashboard_redis.url_password(effective) if effective else None
    for name, value in found.items():
        if "CHANGE_ME" in (value or ""):
            raise ValueError(f"{name}: це заповнювач CHANGE_ME з env.example, він публічний: задайте свій пароль")


def build_runtime(cfg: config.Config) -> Runtime:
    """Збирає робочий стан із конфігу. Нічого не запускає: це робить lifespan."""
    refuse_placeholder_passwords(cfg)
    demo = cfg.mode == "demo"
    sensors = make_sensors() if demo else config.build_sensors(cfg)   # demo: датчики симулятора, інакше з конфігу
    db_path = default_db_path()
    store = open_store(cfg.storage, db_path)
    if store.kind == "postgres":
        probe(store)   # PostgreSQL недоступний (чи нема драйвера) при старті HA: сервіс не стартує, а не працює без сховища мовчки
    map_file = Path(cfg.map.pmtiles)
    los = load_line_of_sight(cfg)
    terrain = None if demo or los is None else los.terrain   # demo: симулятор живе на пласкій землі
    terrain_error = None
    if not demo and terrain is None and Path(cfg.map.dem).is_file():
        terrain_error = "файл рельєфу не прочитався (подробиці в лозі сервісу)"   # без шляху й тексту винятку: це бачать глядачі
    engine = build_engine(cfg, sensors, db_path, layout.derive_zones(sensors) if demo else None,   # demo: зони з радарів, а не з конфігу
                          standby=cfg.ha.enabled,
                          terrain=terrain, terrain_error=terrain_error)
    if demo:
        engine.calibration = {"done": True, "note": "еталонний політ + компенсація затримок"}
    else:
        engine.calibration = config.calibration_note(cfg)
    demo_src = DemoSource(sensors, buildings=los.buildings if los is not None else None) if demo else None
    rt = Runtime(engine=engine, demo=demo, db_path=db_path, store=store, demo_src=demo_src,
                 mqtt=build_mqtt(cfg, engine), ai=build_ai(cfg),
                 map_file=map_file if map_file.is_file() else None, map_online=cfg.map.online_tiles,
                 los=los, target_alt=cfg.map.target_alt_m, trees=load_tree_file(cfg))
    rt.ha = build_ha(cfg, rt)
    return rt


def build_ha(cfg: config.Config, rt: Runtime) -> ha.HaState | None:
    """HA: оренда лідера в Redis. Redis недоступний при старті: сервіс не стартує (fail-closed, як для сесій).
    Підвищення відкриває справжній БД і перевіряє ланцюжок журналу; пониження повертає рушій у пам'ять."""
    if not cfg.ha.enabled:
        return None
    url = os.environ.get("DRONEWATCH_HA_REDIS_URL") or cfg.ha.redis_url
    client = redis_client(cfg, url)
    # HA_INSTANCE_ID потрібен, коли копії ділять hostname (наприклад, один мережевий простір у docker-compose)
    owner = os.environ.get("HA_INSTANCE_ID") or (socket.gethostname() if cfg.ha.instance_id == "auto" else cfg.ha.instance_id)

    def promote(epoch: int) -> None:
        rt.engine.activate(rt.get_store(), epoch)
        rt.audit_status = check_audit_chain(rt)

    lease: ha.LeaseStore = PgLeaseStore(rt.get_store()) if cfg.ha.lease_store == "postgres" else ha.RedisLeaseStore(client)
    elector = ha.Elector(lease, owner, cfg.ha.lease_ttl_s, on_promote=promote,
                         on_demote=lambda role: rt.engine.deactivate())
    def relayed(events: list[dict[str, Any]]) -> None:
        if elector.role is ha.Role.STANDBY:   # власні публікації лідер отримує назад: другий раз їх рахувати не можна
            rt.engine.ingest_detailed(events, trusted=True)

    log.warning("HA: копія %s, резерв; оренда %.0f с", owner, cfg.ha.lease_ttl_s)
    return ha.HaState(elector, owner, relay=ha.RedisEventRelay(client), on_relay=relayed)


def check_audit_chain(rt: Runtime) -> VerifyResult | None:
    """Одноразова перевірка ланцюжка при старті (до ingest, тож замок рушія нікого не стопорить). Пошкоджений журнал не
    зупиняє сервіс: захист від дронів важливіший, але ERROR у лозі й audit.ok=false у health це видно."""
    try:
        res = rt.engine.audit.verify()
    except Exception:   # будь-який збій читання журналу не має валити старт
        log.exception("журнал дій: не вдалося перевірити ланцюжок")
        return None
    if res.ok:
        log.info("журнал дій: %d записів, head=%s", res.rows, res.head)
    else:
        log.error("журнал дій ПОШКОДЖЕНО з запису id=%d", res.broken_at)
    return res


def redis_client(cfg: config.Config, url: str | None) -> Any:
    """Секція `redis` (Sentinel) має перевагу над окремим URL; без неї звичайний Redis за URL (TLS або localhost)."""
    if cfg.redis is not None:
        return dashboard_redis.connect_sentinel(cfg.redis.endpoints(), cfg.redis.master_name,
                                                os.environ.get("DRONEWATCH_REDIS_PASSWORD"), cfg.redis.ca_cert)
    assert url   # config._check і build_dashboard_access вимагають URL без секції redis
    check_redis_url(url)
    return dashboard_redis.connect(url)


def build_dashboard_access(cfg: config.Config) -> DashboardAccess:
    """Вхід обов'язковий у live (за замовчуванням) і в demo, якщо в конфігу є користувачі. Без входу (demo без користувачів
    або свідоме `dashboard.auth: disabled`) анонім отримує лише viewer: читає, але нічого не змінює."""
    if cfg.dashboard.auth == "disabled":
        log.warning("вхід у дашборд вимкнено (dashboard.auth: disabled): стан, тривоги й WebSocket відкриті для перегляду всім, "
                    "хто дістанеться порту; рішення по тривогах, AI, розкладка й журнал недоступні без входу")
        return DashboardAccess()
    if cfg.mode == "demo" and not cfg.dashboard.users:
        log.warning("демо без користувачів дашборда: лише перегляд (viewer). Щоб редагувати розкладку, додайте в dashboard.users "
                    "користувача з role: admin (dronewatch-keygen --dashboard-user ІМ'Я --role admin)")
        return DashboardAccess()
    users = Users({u.name: UserEntry(u.password_hash, u.role) for u in cfg.dashboard.users})
    if weak := users.weak():
        log.warning("старі, слабші хеші паролів у користувачів %s: вхід працює, але згенеруйте нові "
                    "(dronewatch-keygen --dashboard-user ІМ'Я --role РОЛЬ)", ", ".join(weak))
    if cfg.dashboard.session_store == "redis":
        url = os.environ.get("DRONEWATCH_REDIS_URL") or cfg.dashboard.redis_url   # пароль краще в середовищі, не в конфігу
        if not url and cfg.redis is None:
            raise ValueError("dashboard.session_store: redis потребує dashboard.redis_url, DRONEWATCH_REDIS_URL або секцію redis")
        client = redis_client(cfg, url)   # недоступний Redis: сервіс не стартує (SessionStoreError)
        log.info("сесії та ліміт входів спільні через Redis")
        return DashboardAccess(users, dashboard_redis.RedisSessionStore(client, cfg.dashboard.session_ttl_s),
                               dashboard_redis.RedisLoginLimiter(client))
    return DashboardAccess(users, SessionStore(cfg.dashboard.session_ttl_s), LoginLimiter())
