"""scan_step індексує нові тривоги в Qdrant по факту появи, незалежно від наративу (якого ще немає — Фаза 2).
Рушій тут підмінений на canned tick(), що повертає заздалегідь задану тривогу: natural-альтернатива (розігнати
симуляцію до підтвердженого треку за кілька сканів) тестувала б трекер, а не гачок індексації, який є предметом
цього завдання — трекер і так покритий tests/test_health.py."""
import asyncio
import logging
import threading
from types import SimpleNamespace

import pytest

from dronewatch.fusion.sim import default_sensors
from dronewatch.service import app
from dronewatch.service.ai.errors import AiUnavailable
from dronewatch.service.ai.indexer import AlertIndexer
from dronewatch.service.dashboard_auth import LoginLimiter
from dronewatch.service.engine import Engine, Zone
from dronewatch.service.ha import Elector, HaState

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


def _leader_rt(indexed, valid=lambda: True):
    class _RecordingIndex:
        def index_many(self, rows):
            indexed.extend(rows)

    ai = app.AiRuntime(llm=object(), index=_RecordingIndex(), max_iterations=4, limiter=LoginLimiter(),
                       indexer=AlertIndexer(_RecordingIndex(), 100, gather_s=0.3))
    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("z", 50, "WARNING")]), ai=ai,
                     ha=SimpleNamespace(elector=SimpleNamespace(is_valid=valid)))
    rt.engine.tick = lambda: [ALERT]
    return rt


@pytest.mark.parametrize("lost", ["demoted", "other epoch", "lease expired"])
def test_a_former_leader_does_not_pay_for_what_still_waits(lost):
    indexed, lease = [], [True]
    rt = _leader_rt(indexed, lambda: lease[0])
    asyncio.run(app.scan_step(app.app, rt))
    if lost == "demoted":
        rt.engine.deactivate()
    elif lost == "other epoch":
        rt.engine.journal.epoch = 7
    else:
        lease[0] = False
    assert rt.ai.indexer.flush(10)
    assert indexed == []


def test_a_leader_with_a_valid_lease_indexes():
    indexed = []
    rt = _leader_rt(indexed)
    asyncio.run(_scan_and_wait(rt))
    assert len(indexed) == 1


def test_a_failing_queue_is_not_a_scan_error(caplog):
    """І рядок про це пише не скан: завислий лог зупинив би його."""
    rt = _leader_rt([])
    writers = []

    class _WhoWrites(logging.Handler):
        def emit(self, record):
            writers.append(threading.get_ident())

    def broken(row, allowed):
        raise RuntimeError("queue")

    rt.engine.tick = lambda: [ALERT] * 3
    real, rt.ai.indexer.submit = rt.ai.indexer.submit, broken
    handler = _WhoWrites()
    logging.getLogger("dronewatch").addHandler(handler)
    try:
        asyncio.run(app.scan_step(app.app, rt))
        assert writers == []
        assert rt.ai.indexer._skipped == 3   # злічено кожну, а не лише першу
        real(ALERT)   # потік черги живий і доносить рядок
        assert rt.ai.indexer.flush(10)
    finally:
        logging.getLogger("dronewatch").removeHandler(handler)
    assert rt.scan.errors == 0
    assert any("queue" in m for m in caplog.messages) and threading.get_ident() not in writers


def test_a_leader_that_is_leaving_starts_nothing_after_the_lease_is_free():
    """Сховище вже звільнило оренду, а відповідь ще в дорозі: у цей час платити не можна."""
    indexed = []
    rt = _leader_rt(indexed)

    class _Store:
        def acquire(self, owner, ttl_ms):
            return 42

        def release(self, owner, epoch):
            assert epoch == 42
            assert rt.ai.indexer.flush(10)   # відповідь затрималася, черга встигла прокинутись

    def promote(epoch):
        rt.engine.journal.epoch = epoch

    elector = Elector(_Store(), "a", 30.0, on_promote=promote, on_demote=lambda role: None)
    elector.step()
    rt.ha = HaState(elector, "a")
    asyncio.run(app.scan_step(app.app, rt))
    assert rt.leads(42)
    rt.ha.shutdown()
    assert indexed == []
