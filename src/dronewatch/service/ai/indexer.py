"""Черга індексації тривог для пошуку схожих випадків. Кожен запис платний (ембединг) і назавжди займає місце у Qdrant, тож
їх не більше ai.max_indexed_per_hour. Тривоги йдуть пачками: один виклик на пачку, а не на тривогу.

Потік власний, а не зі спільного набору asyncio.to_thread: з того набору живе й розсилка стану, і завислий Mistral
затримував би скани. Межу лічимо лише в памʼяті: перезапуск починає її наново. На журнал тривог черга не впливає."""
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol

log = logging.getLogger("dronewatch")

BATCH = 32          # стільки тривог щонайбільше в одному виклику
QUEUE_MAX = 256     # стільки чекає, поки сервіс ембедингів не відповідає; решта в пошук не потрапляє
GATHER_S = 2.0      # стільки чекаємо після першої тривоги, щоб зібрати пачку
WINDOW_S = 3600.0


class Index(Protocol):
    def index_many(self, rows: list[dict[str, Any]]) -> None: ...


class AlertIndexer:
    def __init__(self, index: Index, per_hour: int, *, clock: Callable[[], float] = time.monotonic,
                 gather_s: float = GATHER_S) -> None:
        self._index = index
        self._limit = per_hour
        self._other_limit = (per_hour + 1) // 2   # решту тримаємо для CRITICAL: потік WARNING не має її зʼїсти
        self._clock = clock
        self._gather_s = gather_s
        self._cond = threading.Condition()
        self._queue: deque[dict[str, Any]] = deque()
        self._thread: threading.Thread | None = None
        self._busy = False
        self._closed = False
        self._window_start = clock()
        self._taken = self._taken_other = self._skipped = 0

    def submit(self, row: dict[str, Any]) -> bool:
        """Ставить тривогу в чергу й одразу повертається. False: у пошук вона не потрапить."""
        with self._cond:
            if self._closed or self._limit == 0:
                return False
            self._roll_window()
            critical = row.get("level") == "CRITICAL"
            if self._taken >= self._limit or (not critical and self._taken_other >= self._other_limit):
                self._skip("вичерпано ai.max_indexed_per_hour")
                return False
            if len(self._queue) >= QUEUE_MAX:
                self._skip("черга повна, Mistral чи Qdrant не встигає")
                return False
            self._taken += 1
            self._taken_other += not critical
            self._queue.append(row)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="ai-indexer", daemon=True)
                self._thread.start()
            self._cond.notify_all()
            return True

    def flush(self, timeout: float) -> bool:
        """Чекає, доки черга спорожніє. False: не встигла."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._queue and not self._busy, timeout)

    def close(self, timeout: float) -> None:
        """Віддає те, що чекає, але не довше за timeout: завислий сервіс не має тримати зупинку."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        with self._cond:
            if self._queue:
                log.warning("AI: сервіс зупиняється, %d тривог не потрапили в пошук схожих", len(self._queue))
                self._queue.clear()

    def _roll_window(self) -> None:
        now = self._clock()
        if now - self._window_start < WINDOW_S:
            return
        if self._skipped:
            log.warning("AI: за попередню годину обліку в пошук схожих не потрапило тривог: %d", self._skipped)
        self._window_start = now
        self._taken = self._taken_other = self._skipped = 0

    def _skip(self, why: str) -> None:
        self._skipped += 1
        if self._skipped == 1:   # один рядок на годину, а не на кожну тривогу
            log.warning("AI: %s. Частина тривог цієї години не потрапить у пошук схожих; журнал тривог повний", why)

    def _run(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._queue or self._closed)
                if not self._queue:
                    return
                self._cond.wait_for(lambda: len(self._queue) >= BATCH or self._closed, self._gather_s)
                rows = [self._queue.popleft() for _ in range(min(BATCH, len(self._queue)))]
                self._busy = bool(rows)
            try:
                if rows:
                    self._index.index_many(rows)
            except Exception as e:   # не лише AiUnavailable: непередбачена помилка клієнта Qdrant не має вбити потік
                log.warning("AI: не вдалося проіндексувати інциденти у Qdrant (%d): %s", len(rows), e)
            finally:
                with self._cond:
                    self._busy = False
                    self._cond.notify_all()
