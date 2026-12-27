"""Стан окремого застосунку та залежності FastAPI для його обробників."""
import asyncio
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from fastapi import Depends, HTTPException, WebSocket
from fastapi.requests import HTTPConnection

from dronewatch.service import coverage
from dronewatch.service.ai.indexer import AlertIndexer
from dronewatch.service.ai.llm import MistralClient
from dronewatch.service.ai.rag import IncidentIndex
from dronewatch.service.audit import VerifyResult
from dronewatch.service.dashboard_auth import LoginLimiter
from dronewatch.service.dashboard_web import Identity, require_role
from dronewatch.service.demo import DemoSource
from dronewatch.service.engine import Engine
from dronewatch.service.ha import HaState
from dronewatch.service.mqtt_in import MqttIngest
from dronewatch.service.occlusion import Buildings, LineOfSight
from dronewatch.service.store import SqliteStore, Store


def default_db_path() -> str:
    """DB_PATH, інакше ./data/incidents.db відносно робочої теки (не всередині встановленого пакета)."""
    env = os.environ.get("DB_PATH")
    if env:
        return env
    path = Path.cwd() / "data" / "incidents.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


@dataclass
class ScanHealth:
    """Стан циклу сканів для /api/health: last_ok це час останнього успішного скану."""
    started: float = field(default_factory=time.time)
    last_ok: float | None = None
    errors: int = 0
    consecutive: int = 0
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class AiRuntime:
    """AI-асистент оператора: чат-агент (llm), RAG-індекс минулих інцидентів (index) і черга до нього (indexer). Існує лише коли
    ai.enabled і MISTRAL_API_KEY справді задано — інакше Runtime.ai лишається None (build_ai)."""
    llm: MistralClient
    index: IncidentIndex
    max_iterations: int
    limiter: LoginLimiter
    indexer: AlertIndexer


@dataclass
class Runtime:
    """Увесь змінюваний стан працюючого сервісу. Лежить в `app.state.runtime`; рушій обовʼязковий, решта має значення за замовчуванням."""
    engine: Engine
    demo: bool = False
    db_path: str = field(default_factory=default_db_path)
    store: Store | None = None   # сховище інцидентів; None: файл SQLite за db_path (одна копія, тести)
    demo_src: DemoSource | None = None
    mqtt: MqttIngest | None = None
    sends: dict[WebSocket, asyncio.Task[None]] = field(default_factory=dict)
    clients: dict[WebSocket, str | None] = field(default_factory=dict)   # вебсокет -> токен сесії (None, коли входу немає)
    scan_task: asyncio.Task[None] | None = None
    scan: ScanHealth = field(default_factory=ScanHealth)
    ai: AiRuntime | None = None
    map_file: Path | None = None   # власний PMTiles карти, якщо файл є на диску
    map_online: bool = False       # дозвіл на онлайн-тайли (лише коли власного файлу немає)
    los: LineOfSight | None = None   # рельєф і будинки для лінії видимості в покритті (None: файлів немає чи вони зіпсовані)
    target_alt: float = coverage.TARGET_ALT_M
    trees: Buildings | None = None   # дерева для перевірки «а якщо затуляють»; у звичайне покриття й трекер не входять
    ha: HaState | None = None   # HA (резерв/лідер); None: одна копія, поведінка як раніше
    audit_status: VerifyResult | None = None   # результат перевірки ланцюжка журналу дій при старті (None: не перевірялось)

    def leads(self, epoch: int | None) -> bool:
        """Чи ми досі лідер із тим самим epoch і чинною орендою (її термін спливає й тоді, коли потік поновлення завис)."""
        return self.engine.active and self.engine.epoch == epoch and (self.ha is None or self.ha.elector.is_valid())

    def get_store(self) -> Store:
        return self.store if self.store is not None else SqliteStore(self.db_path)


def get_runtime(conn: HTTPConnection) -> Runtime:
    runtime: Runtime | None = getattr(conn.app.state, "runtime", None)
    if runtime is None:
        raise HTTPException(503, "Сервіс ще не ініціалізовано")
    return runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
OperatorDep = Annotated[Identity, Depends(require_role("operator"))]
AdminDep = Annotated[Identity, Depends(require_role("admin"))]
