"""scan_step індексує нові тривоги в Qdrant по факту появи, незалежно від наративу (якого ще немає — Фаза 2).
Рушій тут підмінений на canned tick(), що повертає заздалегідь задану тривогу: natural-альтернатива (розігнати
симуляцію до підтвердженого треку за кілька сканів) тестувала б трекер, а не гачок індексації, який є предметом
цього завдання — трекер і так покритий tests/test_health.py."""
import asyncio
import threading

from dronewatch.fusion.sim import default_sensors
from dronewatch.service import app
from dronewatch.service.ai.errors import AiUnavailable
from dronewatch.service.ai.indexer import AlertIndexer
from dronewatch.service.dashboard_auth import LoginLimiter
from dronewatch.service.engine import Engine, Zone

ALERT = {"ts": 1.0, "track_id": 7, "level": "WARNING", "zone": "z", "pos": [1.0, 2.0, 0.0], "speed": 5.0, "sensors": ["radar1"]}


async def _scan_and_wait(rt):
    """Один скан і очікування фонового потоку індексації."""
    await app.scan_step(app.app, rt)
    assert rt.ai is None or rt.ai.indexer.flush(10)


def _ai_runtime(index, per_hour=100):
    return app.AiRuntime(llm=object(), index=index, max_iterations=4, limiter=LoginLimiter(),
                         indexer=AlertIndexer(index, per_hour, gather_s=0.0))


def test_scan_step_indexes_new_alerts_when_ai_enabled():
    indexed = []

    class _RecordingIndex:
        def index_many(self, rows):
            indexed.extend(rows)

    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("z", 50, "WARNING")]), ai=_ai_runtime(_RecordingIndex()))
    rt.engine.tick = lambda: [ALERT]
    asyncio.run(_scan_and_wait(rt))
    assert indexed and indexed[0]["zone"] == "z" and indexed[0]["sensors"] == "radar1"


def test_scan_step_skips_indexing_when_ai_disabled():
    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("z", 50, "WARNING")]))  # ai=None за замовчуванням
    rt.engine.tick = lambda: [ALERT]
    asyncio.run(app.scan_step(app.app, rt))  # не повинно впасти лише через те, що rt.ai немає


def test_scan_step_survives_qdrant_indexing_failure():
    class _BrokenIndex:
        def index_many(self, rows):
            raise AiUnavailable("down")

    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("z", 50, "WARNING")]), ai=_ai_runtime(_BrokenIndex()))
    rt.engine.tick = lambda: [ALERT]
    asyncio.run(_scan_and_wait(rt))  # не повинно впасти й не повинно зупинити цикл сканів
    assert rt.scan.errors == 0, "збій AI-індексації не повинен рахуватись як помилка скану"


def test_scan_step_survives_non_ai_unavailable_exception_from_indexing():
    """Не лише AiUnavailable: будь-яка непередбачена помилка самого клієнта Qdrant теж не має рахуватись як
    помилка скану чи зупиняти трекер (background review: raw qdrant_client-помилки раніше йшли повз except)."""
    class _IndexRaisingRuntimeError:
        def index_many(self, rows):
            raise RuntimeError("щось зовсім несподіване в клієнті Qdrant")

    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("z", 50, "WARNING")]), ai=_ai_runtime(_IndexRaisingRuntimeError()))
    rt.engine.tick = lambda: [ALERT]

    asyncio.run(_scan_and_wait(rt))
    assert rt.scan.errors == 0


def test_scan_step_indexing_does_not_block_the_event_loop():
    """Індексація має йти в окремому потоці, а не синхронно в корутині scan_step — інакше
    повільний Qdrant/Mistral заморожує всю обробку WebSocket і HTTP на час мережевого виклику."""
    main_thread = threading.get_ident()
    seen_thread = []

    class _ThreadRecordingIndex:
        def index_many(self, rows):
            seen_thread.append(threading.get_ident())

    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("z", 50, "WARNING")]), ai=_ai_runtime(_ThreadRecordingIndex()))
    rt.engine.tick = lambda: [ALERT]

    asyncio.run(_scan_and_wait(rt))
    assert seen_thread and seen_thread[0] != main_thread, "index() мав виконатись у фоновому потоці, не в event loop"


def test_a_slow_ai_service_does_not_delay_the_next_scan():
    """Шістдесят тривог і Mistral, що не відповідає. Раніше вони займали всі потоки спільного набору, з якого живе й розсилка
    стану, і наступний скан чекав на Mistral."""
    release = threading.Event()

    class _HangingIndex:
        def index_many(self, rows):
            release.wait(10)

    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("z", 50, "WARNING")]), ai=_ai_runtime(_HangingIndex()))

    async def scans():
        rt.engine.tick = lambda: [ALERT] * 60
        await app.scan_step(app.app, rt)
        rt.engine.tick = list
        await asyncio.sleep(0.05)
        await asyncio.wait_for(app.scan_step(app.app, rt), 2)

    try:
        asyncio.run(scans())
    finally:
        release.set()
    assert rt.scan.errors == 0


def test_a_standby_does_not_index_what_the_leader_indexes():
    indexed = []

    class _RecordingIndex:
        def index_many(self, rows):
            indexed.extend(rows)

    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("z", 50, "WARNING")], standby=True), ai=_ai_runtime(_RecordingIndex()))
    rt.engine.tick = lambda: [ALERT]
    asyncio.run(_scan_and_wait(rt))
    assert indexed == []
