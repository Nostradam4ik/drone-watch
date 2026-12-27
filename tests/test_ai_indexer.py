"""Черга індексації тривог: пачками, з межею на годину, окремим потоком. Кожна тривога в ній це платний виклик."""
import contextlib
import logging
import threading
import time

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


class StuckHandler(logging.Handler):
    """Вивід логу, що завис: повний диск, забитий канал docker."""
    def __init__(self):
        super().__init__()
        self.entered, self.gate = threading.Event(), threading.Event()

    def emit(self, record):
        self.entered.set()
        self.gate.wait(10)


class RaisingHandler(logging.Handler):
    def emit(self, record):
        raise OSError("no space left")


@contextlib.contextmanager
def handler(h):
    logger = logging.getLogger("dronewatch")
    logger.addHandler(h)
    try:
        yield h
    finally:
        if isinstance(h, StuckHandler):
            h.gate.set()
        logger.removeHandler(h)


def test_a_stuck_log_does_not_hold_the_scan(index):
    ix = AlertIndexer(index, 1, gather_s=0.0)
    with handler(StuckHandler()) as stuck:
        ix.submit(row(0))
        ix.submit(row(1))   # понад межу: є що сказати в лозі
        assert stuck.entered.wait(5)
        started = time.monotonic()
        for n in range(5):
            ix.submit(row(n))
            ix.reject("збій")
        assert time.monotonic() - started < 2
    assert ix.flush(10)


def test_a_raising_log_does_not_stop_indexing(index):
    ix = AlertIndexer(index, 4, gather_s=0.1)
    with handler(RaisingHandler()):
        for n in range(3):
            ix.submit(row(n))   # третя понад половину
        assert ix.flush(10)
    assert ix.submit(row(9, "CRITICAL")) and ix.flush(10)
    assert [r["track_id"] for r in index.rows] == [0, 1, 9]


def test_close_does_not_wait_for_a_stuck_log(index):
    index.gate.clear()
    ix = AlertIndexer(index, 100, gather_s=0.0)
    ix.submit(row(1))
    assert index.entered.wait(10)
    ix.submit(row(2))
    with handler(StuckHandler()):
        started = time.monotonic()
        ix.close(0.01)
        assert time.monotonic() - started < 3
    index.gate.set()


def test_the_hourly_count_includes_every_kind_of_loss(index, caplog):
    clock = Clock()
    ix = AlertIndexer(index, 100, clock=clock, gather_s=0.0)
    ix.submit(row(1), lambda: False)   # лідером став інший
    assert ix.flush(10)
    real, index.index_many = index.index_many, lambda rows: (_ for _ in ()).throw(AiUnavailable("down"))
    ix.submit(row(2))
    assert ix.flush(10)
    index.index_many = real
    ix.reject("збій черги")
    clock.now += 3601
    ix.submit(row(3))
    assert ix.flush(10)
    assert any("за попередню годину" in m and m.endswith(": 3") for m in caplog.messages)


def test_notes_are_written_at_close_when_no_thread_ever_started(index, monkeypatch, caplog):
    ix = AlertIndexer(index, 100, gather_s=0.0)
    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
        assert not ix.submit(row(1))
    ix.close(1)
    assert ix.flush(1) and any("потік" in m for m in caplog.messages)


def test_a_thread_that_does_not_start_is_tried_again(index, monkeypatch, caplog):
    ix = AlertIndexer(index, 100, gather_s=0.0)
    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
        assert not ix.submit(row(1))
    assert ix.submit(row(2)) and ix.flush(10)
    assert [r["track_id"] for r in index.rows] == [2]
    assert any("потік" in r.message for r in caplog.records)
    ix.close(5)


def test_permission_is_asked_right_before_the_paid_call(index):
    leader = True
    ix = AlertIndexer(index, 100, gather_s=0.3)
    ix.submit(row(1), lambda: leader)
    ix.submit(row(2))
    leader = False
    assert ix.flush(10)
    assert [r["track_id"] for r in index.rows] == [2]


def test_flush_and_close_at_the_same_time_both_return(index):
    ix = AlertIndexer(index, 1000, gather_s=0.05)
    for n in range(100):
        ix.submit(row(n, "CRITICAL"))
    done = []
    threads = [threading.Thread(target=lambda: done.append(ix.flush(10))) for _ in range(4)]
    threads += [threading.Thread(target=lambda: done.append(ix.close(10) is None)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert done == [True] * 6 and len(index.rows) == 100


def test_a_late_rejection_leaves_nothing_to_wait_for(index):
    ix = AlertIndexer(index, 100, gather_s=0.0)
    ix.close(1)
    ix.reject("запізно")
    assert ix.flush(0.05)
