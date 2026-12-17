"""Потік запису скану: порядок, неблокуючий submit, переповнення без втрати тривог, збої й зупинка."""
import threading
import time

from dronewatch.service.writer import JournalWriter, ScanWork


class Recorder:
    """Обробник, що чекає на gate й записує, що отримав."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()
        self.seen: list[ScanWork] = []

    def __call__(self, work: ScanWork) -> None:
        self.entered.set()
        assert self.gate.wait(10)
        self.seen.append(work)


def work(*names: str, reset: bool = False) -> ScanWork:
    return ScanWork(alerts=list(names), reset_replay=reset)  # type: ignore[arg-type]


def test_runs_in_order():
    rec = Recorder()
    w = JournalWriter(rec)
    items = [work("a"), work("b"), work("c")]
    for item in items:
        w.submit(item)
    assert w.flush(2) is True
    assert rec.seen == items and all(i.done.is_set() for i in items)
    w.close()


def test_submit_never_blocks_and_reports_busy():
    rec = Recorder()
    rec.gate.clear()
    w = JournalWriter(rec)
    started = time.monotonic()
    assert w.submit(work("a")) is True
    assert rec.entered.wait(2)
    assert w.submit(work("b")) is False
    assert time.monotonic() - started < 1
    assert w.flush(0.1) is False
    rec.gate.set()
    assert w.flush(2) is True
    w.close()


def test_overflow_keeps_alerts_and_reset():
    rec = Recorder()
    rec.gate.clear()
    w = JournalWriter(rec, max_backlog=2)
    w.submit(work("running"))
    assert rec.entered.wait(2)
    first = work("1", reset=True)
    first.replay = (1.0, [], {"sensors": []})   # розстановка є лише в роботі з тривогою: при злитті не губиться
    w.submit(first)
    for name in ("2", "3", "4"):
        w.submit(work(name))
    rec.gate.set()
    assert w.flush(2) is True
    assert [a for item in rec.seen for a in item.alerts] == ["running", "1", "2", "3", "4"]
    assert len(rec.seen) == 3 and rec.seen[1].reset_replay is True
    assert rec.seen[1].replay is not None and rec.seen[1].replay[2] == {"sensors": []}
    w.close()


def test_error_is_stored_and_thread_survives():
    boom = RuntimeError("диск")

    def handle(item: ScanWork) -> None:
        if item.alerts == ["bad"]:
            raise boom

    w = JournalWriter(handle)
    bad, good = work("bad"), work("good")
    w.submit(bad)
    w.submit(good)
    assert w.flush(2) is True
    assert bad.error is boom and good.error is None and good.done.is_set()
    w.close()


def test_close_with_stuck_handler_returns():
    rec = Recorder()
    rec.gate.clear()
    w = JournalWriter(rec)
    w.submit(work("a"))
    assert rec.entered.wait(2)
    started = time.monotonic()
    w.close(0.2)
    assert time.monotonic() - started < 1
    rec.gate.set()


def test_close_without_submit_is_a_noop():
    JournalWriter(lambda item: None).close()


class LingeringEvent(threading.Event):
    """Після set() потік, що її виставив, ще трохи стоїть: у цей час прокидається той, хто чекав."""

    def set(self) -> None:
        super().set()
        time.sleep(0.2)


def test_done_means_the_writer_is_free_again():
    w = JournalWriter(lambda item: None)
    first = work("a")
    first.done = LingeringEvent()
    w.submit(first)
    assert first.done.wait(2)
    assert w.submit(work("b")) is True
    w.close()


def test_error_callback_runs_and_its_own_failure_does_not_kill_the_thread():
    seen: list[BaseException] = []

    def handle(item: ScanWork) -> None:
        if item.alerts == ["bad"]:
            raise RuntimeError("диск")

    def on_error(e: BaseException) -> None:
        seen.append(e)
        raise ValueError("лічильник зламався")

    w = JournalWriter(handle, on_error=on_error)
    w.submit(work("bad"))
    good = work("good")
    w.submit(good)
    assert w.flush(2) is True
    assert len(seen) == 1 and isinstance(seen[0], RuntimeError) and good.done.is_set()
    w.close()
