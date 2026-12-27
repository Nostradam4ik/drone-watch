"""Черга індексації тривог: пачками, з межею на годину, окремим потоком. Кожна тривога в ній це платний виклик."""
import threading

import pytest

from dronewatch.service.ai.errors import AiUnavailable
from dronewatch.service.ai.indexer import BATCH, QUEUE_MAX, AlertIndexer


class Index:
    def __init__(self):
        self.batches = []
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()

    def index_many(self, rows):
        self.entered.set()
        assert self.gate.wait(10)
        self.batches.append(rows)

    @property
    def rows(self):
        return [r for b in self.batches for r in b]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def row(n, level="WARNING"):
    return {"track_id": n, "level": level}


@pytest.fixture
def index():
    return Index()


def test_alerts_of_one_raid_go_in_one_paid_call(index):
    ix = AlertIndexer(index, 100, gather_s=0.2)
    for n in range(10):
        ix.submit(row(n))
    assert ix.flush(10)
    assert [len(b) for b in index.batches] == [10] and [r["track_id"] for r in index.rows] == list(range(10))


def test_a_batch_has_a_size_limit(index):
    ix = AlertIndexer(index, 1000, gather_s=0.2)
    for n in range(BATCH + 5):
        ix.submit(row(n, "CRITICAL"))
    assert ix.flush(10)
    assert max(len(b) for b in index.batches) <= BATCH and len(index.rows) == BATCH + 5


def test_the_hourly_limit_keeps_half_for_critical_alerts(index, caplog):
    clock = Clock()
    ix = AlertIndexer(index, 10, clock=clock, gather_s=0.0)
    assert [ix.submit(row(n)) for n in range(8)] == [True] * 5 + [False] * 3
    assert [ix.submit(row(n, "CRITICAL")) for n in range(8)] == [True] * 5 + [False] * 3
    assert ix.flush(10) and len(index.rows) == 10
    assert sum("max_indexed_per_hour" in r.message for r in caplog.records) == 1   # один рядок, а не по рядку на тривогу
    clock.now += 3601
    assert ix.submit(row(99))
    assert ix.flush(10) and len(index.rows) == 11
    assert "6" in caplog.records[-1].message   # скільки тривог не потрапило в пошук за ту годину


def test_a_limit_of_one_still_takes_a_warning_and_zero_takes_nothing(index):
    assert AlertIndexer(index, 1, gather_s=0.0).submit(row(1))
    off = AlertIndexer(index, 0, gather_s=0.0)
    assert not off.submit(row(1, "CRITICAL"))
    assert off.flush(1)


def test_the_queue_is_bounded_when_the_service_hangs(index):
    index.gate.clear()
    ix = AlertIndexer(index, 10 * QUEUE_MAX, gather_s=0.0)
    ix.submit(row(0, "CRITICAL"))
    assert index.entered.wait(10)   # перша пачка вже у виклику, решта чекає в черзі
    taken = sum(ix.submit(row(n, "CRITICAL")) for n in range(2 * QUEUE_MAX))
    assert taken == QUEUE_MAX
    index.gate.set()
    assert ix.flush(20)


def test_a_failed_batch_is_logged_and_the_next_one_goes_through(index, caplog):
    real, index.index_many = index.index_many, lambda rows: (_ for _ in ()).throw(AiUnavailable("down"))
    ix = AlertIndexer(index, 100, gather_s=0.0)
    ix.submit(row(1))
    assert ix.flush(10)
    assert any("down" in r.message for r in caplog.records)
    index.index_many = real
    ix.submit(row(2))
    assert ix.flush(10) and [r["track_id"] for r in index.rows] == [2]


def test_close_hands_over_what_waits_and_takes_no_more(index):
    ix = AlertIndexer(index, 100, gather_s=60.0)
    ix.submit(row(1))
    ix.close(10)
    assert [r["track_id"] for r in index.rows] == [1]
    assert not ix.submit(row(2, "CRITICAL"))


def test_close_does_not_wait_for_a_hanging_service(index):
    index.gate.clear()
    ix = AlertIndexer(index, 100, gather_s=0.0)
    ix.submit(row(1))
    assert index.entered.wait(10)
    done = threading.Event()
    threading.Thread(target=lambda: (ix.close(0.1), done.set())).start()
    assert done.wait(5)
    index.gate.set()
