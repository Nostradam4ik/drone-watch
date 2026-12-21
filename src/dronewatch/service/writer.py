"""Один потік, що виконує те, що скан має записати в сховище. Про саме сховище тут нічого: обробник дає рушій.

Навіщо окремий потік: COMMIT у PostgreSQL із синхронною реплікою чекає, поки репліка відповість, і жоден тайм-аут це
очікування не обмежує. Скан не повинен стояти разом із ним."""
import logging
import threading
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from dronewatch.service.journal import Alert
from dronewatch.service.rf_changes import RFChange

log = logging.getLogger("dronewatch.engine")


@dataclass
class ScanWork:
    """Усе, що один скан віддає на запис. Це знімки: потік запису не читає стан рушія."""
    rf_changes: list[RFChange] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)
    idents: dict[int, Mapping[str, Any]] = field(default_factory=dict)   # номер треку -> що відомо про модель
    replay: tuple[float, list[list[Any]], dict[str, Any] | None] | None = None   # час, кадр, розстановка (лише з тривогами)
    reset_replay: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None


def _merge(old: ScanWork, new: ScanWork) -> None:
    """Черга переповнена: найстаріша робота зливається з наступною. Тривоги й скидання не губляться, кадр старої відкидається."""
    new.rf_changes = old.rf_changes + new.rf_changes
    new.alerts = old.alerts + new.alerts
    new.idents = {**old.idents, **new.idents}
    new.reset_replay = new.reset_replay or old.reset_replay
    if new.replay is None:
        new.replay = old.replay
    elif new.replay[2] is None and old.replay is not None:
        new.replay = (new.replay[0], new.replay[1], old.replay[2])
    old.done.set()


class JournalWriter:
    def __init__(self, handle: Callable[[ScanWork], None], *, max_backlog: int = 240,
                 on_error: Callable[[BaseException], None] | None = None) -> None:
        self._handle, self._max, self._on_error = handle, max_backlog, on_error
        self._queue: deque[ScanWork] = deque()
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._running = False
        self._closed = False
        self._overflowed = False   # переповнення вже в лозі: один рядок на аварію

    def submit(self, work: ScanWork) -> bool:
        """Не блокує ніколи. True: потік був вільний, тож є сенс трохи почекати на work.done."""
        with self._cond:
            if self._closed:
                work.done.set()
                return False
            idle = not self._queue and not self._running
            self._queue.append(work)
            if len(self._queue) > self._max:
                _merge(self._queue.popleft(), self._queue[0])
                if not self._overflowed:
                    self._overflowed = True
                    log.error("сховище не встигає: у черзі понад %d сканів, найстаріші кадри відтворення відкинуто", self._max)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="dw-journal", daemon=True)
                self._thread.start()
            self._cond.notify_all()
            return idle

    def flush(self, timeout: float) -> bool:
        """True, якщо все віддане виконано в межах timeout."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._queue and not self._running, timeout)

    def close(self, timeout: float = 5.0) -> None:
        """Дописує чергу й зупиняє потік; якщо сховище зависло, не чекає довше за timeout."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.error("зупинка: сховище не відповідає, черга запису лишилась незаписаною")

    def _run(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: bool(self._queue) or self._closed)
                if not self._queue:
                    return
                work = self._queue.popleft()
                self._running = True
            try:
                self._handle(work)
            except BaseException as e:   # потік мусить жити далі: інакше жодна наступна тривога не запишеться
                work.error = e
                log.error("запис скану не вдався: %s", type(e).__name__, exc_info=e)
                if self._on_error is not None:   # без жодних замків запису: обробник може брати замок рушія
                    try:
                        self._on_error(e)
                    except Exception:
                        log.exception("лічильник збоїв запису не спрацював")
            finally:
                # Навіть збій до кроку аудиту не має назавжди заблокувати наступну зміну.
                for change in work.rf_changes:
                    if not change.committed.is_set():
                        change.failed.set()
                with self._cond:
                    self._running = False
                    if not self._queue:
                        self._overflowed = False
                    work.done.set()   # після _running: хто дочекався, при наступному submit бачить вільний потік
                    self._cond.notify_all()
