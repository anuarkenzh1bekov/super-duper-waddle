"""Base stage types: context, result, errors and the stage implementation interface."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg

from af_common.db import Database
from af_common.settings import Settings
from af_contracts import Gate
from af_pipeline.config import get_path
from af_pipeline.store import ArtifactStore

DbOps = Callable[[psycopg.Connection], None]


class PermanentStageError(Exception):
    """Error that a retry cannot fix (broken input data, etc.): the stage fails immediately."""


class StageTimeout(Exception):
    """The attempt ran longer than AF_STAGE_TIMEOUT_SECONDS. Counts as a failure and is retried."""


class Fenced(Exception):
    """Attempt is stale (the watchdog took the stage or the run was cancelled): the result is discarded."""


@dataclass
class StageInput:
    stage: str
    prefix: str
    output_hash: str


@dataclass
class StageResult:
    # small files as bytes; large ones as a path inside ctx.workdir (uploaded in parts, never read into memory whole)
    files: dict[str, bytes | Path] = field(default_factory=dict)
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
        timed_out: threading.Event | None = None,
        cache_key: str | None = None,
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
        self._timed_out = timed_out or threading.Event()
        self._cache_key = cache_key
        self._workdir: Path | None = None
        self._progress_cb = progress_cb
        self._upstream_cache: dict[str, StageInput] = dict(deps)

    # --- internal ---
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
        """Long stages call this in their loops: it is the only way to stop them early."""
        if self._timed_out.is_set():
            raise StageTimeout(f"the stage ran longer than {self.settings.stage_timeout_seconds:g} s")
        if self._cancel.is_set():
            raise Fenced("stage attempt is no longer current")

    def progress(self, fraction: float) -> None:
        if self._progress_cb:
            self._progress_cb(max(0.0, min(1.0, fraction)))

    # --- local files and checkpoints ---
    @property
    def workdir(self) -> Path:
        """Temporary directory of this attempt; removed when the attempt ends."""
        if self._workdir is None:
            self._workdir = Path(tempfile.mkdtemp(prefix=f"af-{self.stage}-"))
        return self._workdir

    def cleanup(self) -> None:
        if self._workdir is not None:
            shutil.rmtree(self._workdir, ignore_errors=True)
            self._workdir = None

    @property
    def checkpoint_prefix(self) -> str:
        return f"runs/{self.run_id}/{self.stage}/work/{(self._cache_key or 'none')[:16]}/"

    def checkpoint(self, name: str, compute: Callable[[], bytes]) -> bytes:
        """Return the saved part of a long stage or compute and save it, so a retry continues instead of starting over.

        The prefix contains the cache key (stage version, config, inputs): parts of other inputs are never reused."""
        self.check_cancelled()
        key = self.checkpoint_prefix + name
        if self.attempt > 1 and self.store.exists(key):
            return self.store.get(key)
        data = compute()
        self.store.put(key, data)
        return data

    # --- reading artifacts of upstream stages ---
    def upstream(self, stage: str) -> StageInput:
        """Artifacts of any successfully finished stage of this run (transitive dependencies
        are covered by the direct-dependency hashes in the cache key)."""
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

    def fetch(self, stage: str, name: str) -> Path:
        """Download a large upstream file into the working directory."""
        path = self.workdir / f"{stage}-{Path(name).name}"
        self.store.get_file(self.upstream(stage).prefix + name, path)
        return path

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
    #: config keys that affect the result (they go into the cache key)
    config_keys: tuple[str, ...] = ()
    #: whether the stage writes to the DB (if so, the rows must be rebuilt from artifacts on a cache hit)
    db_outputs: bool = False

    def config_fingerprint(self, config: Mapping[str, Any]) -> dict[str, Any]:
        return {k: get_path(dict(config), k) for k in self.config_keys}

    def external_inputs(self, conn: psycopg.Connection, run: Mapping[str, Any]) -> dict[str, Any]:
        """Inputs outside the artifacts (for example, manual calibration by the user) for the cache key."""
        return {}

    @abstractmethod
    def execute(self, ctx: StageContext) -> StageResult: ...

    def build_db_ops(
        self, run: Mapping[str, Any], match: Mapping[str, Any], files: Mapping[str, bytes]
    ) -> DbOps | None:
        """DB rows derived *only* from artifact files (so they can be replayed on a cache hit
        without recalculation). ``files`` reads a file when it is asked for: read here, not inside the returned
        function, which runs in the transaction that holds the run row."""
        return None

    # --- test helper: simulated failure ---
    def maybe_fail(self, ctx: StageContext) -> None:
        spec = ctx.cfg("mock.fail")
        if spec and spec.get("stage") == self.name and ctx.attempt <= int(spec.get("times", 1)):
            raise RuntimeError(f"injected failure in {self.name} (attempt {ctx.attempt})")
