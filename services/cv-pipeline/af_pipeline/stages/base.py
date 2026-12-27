"""Base stage types: context, result, errors and the stage implementation interface."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from af_common.db import Conn, Database
from af_common.settings import Settings
from af_contracts import Gate, RejectCode
from af_pipeline.config import get_path
from af_pipeline.process import run_child
from af_pipeline.store import ArtifactStore, is_missing

DbOps = Callable[[Conn], None]
WORKDIR = "af-stage-"


def _remove_abandoned_workdirs() -> None:
    """A worker that was killed leaves its directory, with gigabytes of video in it. The name has the process: when that is
    gone, or is this one (it runs one stage at a time, and after a restart the numbers begin again), nobody needs it."""
    if os.name != "posix":  # os.kill(pid, 0) is not a question on Windows
        return
    for path in Path(tempfile.gettempdir()).glob(WORKDIR + "*"):
        pid = path.name[len(WORKDIR):].split("-")[0]
        if not pid.isdigit():
            continue
        try:
            if int(pid) != os.getpid():
                os.kill(int(pid), 0)
                continue  # it is alive
        except ProcessLookupError:
            pass
        except OSError:  # it belongs to somebody else, so it exists
            continue
        shutil.rmtree(path, ignore_errors=True)


class PermanentStageError(Exception):
    """Error that a retry cannot fix (broken input data, etc.): the stage fails immediately."""


class UnusableVideo(RuntimeError):
    """The stage could not work with the uploaded file. It is tried again like after any failure, because a connection that
    breaks off looks the same. When the attempts are over and the last two found the same, the file is the reason: the video is
    rejected with this code, and the match takes another one. ``ends_at_ms``: where the picture breaks off, if that is it."""

    def __init__(self, message: str, reject_code: RejectCode, ends_at_ms: int | None = None) -> None:
        super().__init__(message)
        self.reject_code, self.ends_at_ms = reject_code, ends_at_ms

    def finding(self) -> dict[str, Any]:
        return {"reject_code": self.reject_code.value, "ends_at_ms": self.ends_at_ms}

    def confirms(self, earlier: dict[str, Any] | None) -> bool:
        """Whether the attempt before this one, with this ``finding``, saw the same. A connection breaks off anywhere."""
        if not earlier or earlier.get("reject_code") != self.reject_code.value:
            return False
        before = earlier.get("ends_at_ms")
        return before is None if self.ends_at_ms is None else before is not None and abs(before - self.ends_at_ms) <= 1000


class StageTimeout(Exception):
    """The attempt ran longer than AF_STAGE_TIMEOUT_SECONDS. Counts as a failure and is retried."""


class Fenced(Exception):
    """Attempt is stale (the watchdog took the stage or the run was cancelled): the result is discarded."""


class ResourceExhausted(Exception):
    """Out of memory or another resource. Retried like any failure, but counted in ``stage_run.resource_failures``: the
    next attempt sees ``ctx.degrade`` and can take a smaller batch. The level used goes into the manifest of the result."""


@dataclass
class StageInput:
    stage: str
    prefix: str
    output_hash: str


@dataclass
class StageResult:
    # small files as bytes; large ones as a path inside ctx.workdir (uploaded in parts, never read into memory whole)
    files: Mapping[str, bytes | Path] = field(default_factory=dict)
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
        time_limit_s: float | None = None,
        declared_keys: tuple[str, ...] | None = None,
        degrade: int = 0,
    ) -> None:
        self.declared_keys = declared_keys  # None: no check (tests); otherwise the keys that are in the cache key
        self.degrade = degrade  # attempts of this stage that ran out of resources before this one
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
        self.time_limit_s = time_limit_s if time_limit_s is not None else settings.stage_timeout(stage)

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
            raise StageTimeout(f"the stage ran longer than {self.time_limit_s:g} s")
        self.check_fenced()

    def check_fenced(self) -> None:
        """Only the fencing: a result that is ready is kept even if it came late, as long as the attempt is current."""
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
            _remove_abandoned_workdirs()
            self._workdir = Path(tempfile.mkdtemp(prefix=f"{WORKDIR}{os.getpid()}-{self.stage}-"))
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
        """Artifacts of a stage this one depends on. Any other stage is refused: its output is not in the cache key, so a
        change of it would silently give old results. That it is a dependency of a dependency does not help, because a stage
        in between can give the same output for different inputs."""
        if stage not in self.deps:
            raise PermanentStageError(f"stage {self.stage} reads {stage}, which is not among its dependencies (af_contracts/stages.py)")
        return self.deps[stage]

    def read_bytes(self, stage: str, name: str) -> bytes:
        try:
            return self.store.get(self.upstream(stage).prefix + name)
        except Exception as e:  # the storages have different errors, see is_missing
            self._refuse_missing(stage, name, e)
            raise

    def fetch(self, stage: str, name: str) -> Path:
        """Download a large upstream file into the working directory."""
        path = self.workdir / f"{stage}-{Path(name).name}"
        try:
            self.store.get_file(self.upstream(stage).prefix + name, path)
        except Exception as e:  # the storages have different errors, see is_missing
            self._refuse_missing(stage, name, e)
            raise
        return path

    @staticmethod
    def _refuse_missing(stage: str, name: str, e: Exception) -> None:
        """A file of an upstream stage that is gone ends the run with a reason. Reading it again gets the same answer,
        so it is not an outage that the dispatcher should wait out."""
        if is_missing(e):
            raise PermanentStageError(f"file {name} of stage {stage} is missing from the storage") from e

    def read_json(self, stage: str, name: str) -> Any:
        return json.loads(self.read_bytes(stage, name))

    def cfg(self, dotted: str) -> Any:
        """A setting of the run. Only keys the stage declares in ``config_keys`` can be read: any other key would change
        the result without changing the cache key. ``mock.fail`` is a test switch and stays out of the key on purpose."""
        if self.declared_keys is not None and dotted not in self.declared_keys and dotted != "mock.fail":
            raise PermanentStageError(f"stage {self.stage} reads {dotted}, which is not in its config_keys")
        return get_path(self.config, dotted)

    def run_process(self, cmd: list[str], *, on_line: Callable[[str], None] | None = None,
                    env: Mapping[str, str] | None = None) -> None:
        """Run a child process (ffmpeg, a model) in its own group with a minimal environment. Cancel and the time limit
        are checked while it runs; the group is killed when it ends. Raises ProcessFailed with the tail of stderr."""
        run_child(cmd, check=self.check_cancelled, on_line=on_line, env=env)


class StageImpl(ABC):
    name: str
    #: part of the cache key: a change of the code means a new version (no default: a stage must say its own)
    version: str
    #: True while the stage makes its data up (placeholders). A run is synthetic while one of its stages is
    synthetic: bool = False
    #: config keys that affect the result (they go into the cache key)
    config_keys: tuple[str, ...] = ()
    #: whether the result depends on the sport plugin (its version then goes into the cache key)
    uses_plugin: bool = False
    #: whether the stage writes to the DB (if so, the rows must be rebuilt from artifacts on a cache hit)
    db_outputs: bool = False
    #: model files the result depends on: their content hash goes into the cache key (see cache.weights_digest)
    weights: tuple[str, ...] = ()

    def config_fingerprint(self, config: Mapping[str, Any]) -> dict[str, Any]:
        return {k: get_path(dict(config), k) for k in self.config_keys}

    def external_inputs(self, conn: Conn, run: Mapping[str, Any]) -> dict[str, Any]:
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
