"""Базовые типы стадий: контекст, результат, ошибки и интерфейс реализации стадии."""

from __future__ import annotations

import io
import json
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import psycopg

from af_common.db import Database
from af_common.settings import Settings
from af_contracts import Gate
from af_pipeline.config import get_path
from af_pipeline.store import ArtifactStore

DbOps = Callable[[psycopg.Connection], None]


class PermanentStageError(Exception):
    """Ошибка без смысла в повторе (битые входные данные и т. п.): стадия сразу failed."""


class Fenced(Exception):
    """Попытка устарела (стадию забрал сторож или прогон отменён): результат отбрасывается."""


@dataclass
class StageInput:
    stage: str
    prefix: str
    output_hash: str


@dataclass
class StageResult:
    files: dict[str, bytes] = field(default_factory=dict)
    gate: Gate = Gate.OK
    quality: dict[str, Any] = field(default_factory=dict)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    needs_input: dict[str, Any] | None = None


class StageContext:
    def __init__(
        self,
        *,
        db: Database,
        store: ArtifactStore,
        settings: Settings,
        run: dict[str, Any],
        match: dict[str, Any],
        assets: list[dict[str, Any]],
        config: dict[str, Any],
        stage: str,
        attempt: int,
        stage_run_id: str,
        deps: dict[str, StageInput],
        cancel: threading.Event,
        progress_cb: Callable[[float], None] | None = None,
    ) -> None:
        self.db = db
        self.store = store
        self.settings = settings
        self.run = run
        self.match = match
        self.assets = assets
        self.config = config
        self.stage = stage
        self.attempt = attempt
        self.stage_run_id = stage_run_id
        self.deps = deps
        self._cancel = cancel
        self._progress_cb = progress_cb
        self._upstream_cache: dict[str, StageInput] = dict(deps)

    # --- служебное ---
    @property
    def run_id(self) -> str:
        return str(self.run["id"])

    @property
    def match_id(self) -> str:
        return str(self.match["id"])

    @property
    def sport(self) -> str:
        return self.match["sport"]

    def check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise Fenced("stage attempt is no longer current")

    def progress(self, fraction: float) -> None:
        if self._progress_cb:
            self._progress_cb(max(0.0, min(1.0, fraction)))

    # --- чтение артефактов вышестоящих стадий ---
    def upstream(self, stage: str) -> StageInput:
        """Артефакты любой успешно завершённой стадии этого прогона (транзитивные зависимости
        покрываются хешами прямых зависимостей в ключе кэша)."""
        if stage not in self._upstream_cache:
            with self.db.tx() as conn:
                row = conn.execute(
                    "select artifact_prefix, output_hash from perception.stage_run "
                    "where run_id = %s and stage = %s and status = 'succeeded'",
                    [self.run["id"], stage],
                ).fetchone()
            if not row:
                raise PermanentStageError(f"upstream stage {stage} has no artifacts")
            self._upstream_cache[stage] = StageInput(stage, row["artifact_prefix"], row["output_hash"])
        return self._upstream_cache[stage]

    def read_bytes(self, stage: str, name: str) -> bytes:
        return self.store.get(self.upstream(stage).prefix + name)

    def read_json(self, stage: str, name: str) -> Any:
        return json.loads(self.read_bytes(stage, name))

    def read_table(self, stage: str, name: str):
        import pyarrow.parquet as pq

        return pq.read_table(io.BytesIO(self.read_bytes(stage, name)))

    def cfg(self, dotted: str) -> Any:
        return get_path(self.config, dotted)


class StageImpl(ABC):
    name: str
    version: str = "mock-1"
    #: ключи эффективной конфигурации, влияющие на результат (попадают в ключ кэша)
    config_keys: tuple[str, ...] = ()
    #: пишет ли стадия в БД (тогда при попадании в кэш строки нужно воссоздать из артефактов)
    db_outputs: bool = False

    def config_fingerprint(self, config: Mapping[str, Any]) -> dict[str, Any]:
        return {k: get_path(dict(config), k) for k in self.config_keys}

    def external_inputs(self, conn: psycopg.Connection, run: Mapping[str, Any]) -> dict[str, Any]:
        """Входы вне артефактов (например, ручная калибровка пользователя) для ключа кэша."""
        return {}

    @abstractmethod
    def execute(self, ctx: StageContext) -> StageResult: ...

    def build_db_ops(
        self, run: Mapping[str, Any], match: Mapping[str, Any], files: Mapping[str, bytes]
    ) -> DbOps | None:
        """Записи в БД, выводимые *только* из файлов артефакта (поэтому при попадании в кэш
        их можно воспроизвести без пересчёта)."""
        return None

    # --- помощник для тестов: имитация сбоя ---
    def maybe_fail(self, ctx: StageContext) -> None:
        spec = ctx.cfg("mock.fail")
        if spec and spec.get("stage") == self.name and ctx.attempt <= int(spec.get("times", 1)):
            raise RuntimeError(f"injected failure in {self.name} (attempt {ctx.attempt})")
