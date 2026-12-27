"""Stage runner: claim the stage, execute it, commit the result.

Fencing: every stage transition is a compare-and-set on ``(status, attempt)``.
``attempt`` grows on every claim, so a zombie worker that the watchdog has already
replaced cannot update its heartbeat or commit a result. The commit point is the CAS in the DB;
files in S3 are written under the attempt's own prefix and mean nothing without the CAS.

Stopping is cooperative: when the run fails, is canceled or deleted, or the time limit is over, the heartbeat thread
raises a flag and the stage leaves at its next ``ctx.check_cancelled()``. A stage that never checks is killed by the
Celery time limit, and the watchdog returns it to work.
"""

from __future__ import annotations

import logging
import math
import socket
import threading
import time
from typing import Any

from psycopg.types.json import Jsonb

from af_common.db import Database
from af_common.jsonlog import describe_exception, log_context
from af_common.settings import Settings
from af_contracts import Gate, deps_of
from af_pipeline.config import effective_config
from af_pipeline.events import emit, lock_run
from af_pipeline.stages.base import (
    Fenced,
    PermanentStageError,
    ResourceExhausted,
    StageContext,
    StageImpl,
    StageInput,
    StageResult,
)
from af_pipeline.store import ArtifactStore, attempt_prefix, commit_files, result_files

log = logging.getLogger("af.runner")

ACTIVE_RUN = "exists (select 1 from perception.run r where r.id = s.run_id" \
             " and r.status in ('pending','running','waiting_for_input'))"


class StageRunner:
    def __init__(self, db: Database, store: ArtifactStore, settings: Settings,
                 impls: dict[str, StageImpl], worker_id: str | None = None) -> None:
        self.db, self.store, self.settings, self.impls = db, store, settings, impls
        self.worker_id = worker_id or f"{socket.gethostname()}:{id(self):x}"

    # ------------------------------------------------------------------ entry
    def run_stage(self, stage_run_id: str) -> str:
        """Return the outcome: skipped | succeeded | waiting_for_input | retry | failed | fenced."""
        claimed = self._claim(stage_run_id)
        if claimed is None:
            log.info("stage message ignored: the stage is not queued any more (a repeated message or a stopped run)",
                     extra={"stage_run_id": str(stage_run_id)})
            return "skipped"
        sr, attempt = claimed
        with log_context(run_id=sr["run_id"], stage=sr["stage"], attempt=attempt):
            started = time.monotonic()
            log.info("stage started", extra={"worker": self.worker_id})
            outcome = self._execute(sr, attempt)
            log.info("stage finished: %s", outcome, extra={"seconds": round(time.monotonic() - started, 2)})
            return outcome

    def _execute(self, sr: dict, attempt: int) -> str:
        cancel, timed_out, stop_hb = threading.Event(), threading.Event(), threading.Event()
        progress = {"value": 0.0}
        hb = threading.Thread(target=self._heartbeat, daemon=True, name=f"heartbeat-{sr['stage']}",
                              args=(sr, attempt, cancel, timed_out, stop_hb, progress))
        hb.start()
        ctx = None
        try:
            impl = self.impls[sr["stage"]]
            run, match, assets = self._load(sr["run_id"])
            ctx = StageContext(
                db=self.db, store=self.store, settings=self.settings, run=run, match=match, assets=assets,
                config=effective_config(run["config"], run["match_id"]), stage=sr["stage"], attempt=attempt,
                stage_run_id=str(sr["id"]), deps=self._deps(sr), cancel=cancel, timed_out=timed_out,
                cache_key=sr["cache_key"], progress_cb=lambda f: progress.__setitem__("value", f),
                time_limit_s=sr["time_limit_s"], declared_keys=impl.config_keys, degrade=sr["resource_failures"])
            result = impl.execute(ctx)
            ctx.check_fenced()  # a late result is still committed if the attempt is current: the CAS decides
            return self._finish(sr, attempt, impl, ctx, result)
        except Fenced as e:
            log.warning("result discarded: %s (the run was stopped or another worker took the stage)", e)
            self._drop_unreferenced_attempt(sr, attempt)
            return "fenced"
        except PermanentStageError as e:
            return self._fail(sr, attempt, e, permanent=True)
        except Exception as e:  # noqa: BLE001 - a stage may raise anything; the reason is logged and stored
            return self._fail(sr, attempt, e, permanent=False)
        finally:
            stop_hb.set()
            hb.join(timeout=5)
            if ctx is not None:
                ctx.cleanup()

    def _drop_attempt_files(self, sr: dict, attempt: int) -> None:
        """A fenced attempt never became the result: its files are garbage (the prefix is the attempt's own)."""
        try:
            self.store.delete_prefix(attempt_prefix(str(sr["run_id"]), sr["stage"], attempt))
        except Exception:  # noqa: BLE001 - best effort; the run prefix is removed with the match anyway
            log.warning("files of a discarded attempt were left in the storage", exc_info=True)

    def _drop_unreferenced_attempt(self, sr: dict, attempt: int) -> None:
        """An attempt that lost its place. Its files go unless the stage row points at them: a commit may have gone
        through while the answer never reached this worker. If the database cannot say, the files stay."""
        try:
            with self.db.tx() as conn:
                cur = conn.execute("select artifact_prefix from perception.stage_run where id=%s",
                                   [sr["id"]]).fetchone()
        except Exception:  # noqa: BLE001 - keeping a file is cheaper than deleting a result
            log.warning("the database did not say whether the attempt is the result; its files are kept",
                        exc_info=True)
            return
        if cur is not None and cur["artifact_prefix"] == attempt_prefix(str(sr["run_id"]), sr["stage"], attempt):
            return
        self._drop_attempt_files(sr, attempt)

    # ------------------------------------------------------------------ claim
    def _claim(self, stage_run_id: str):
        with self.db.tx() as conn:
            head = conn.execute("select run_id from perception.stage_run where id=%s", [stage_run_id]).fetchone()
            if head is None:
                return None
            lock_run(conn, head["run_id"])
            sr = conn.execute(
                "update perception.stage_run s set status='running', attempt=attempt+1, worker_id=%s,"
                " heartbeat_at=now(), started_at=coalesce(started_at, now()), attempt_started_at=now(), requeues=0,"
                " progress=0 where s.id=%s and s.status='queued' and " + ACTIVE_RUN + " returning s.*",
                [self.worker_id, stage_run_id]).fetchone()
            if sr is None:
                return None
            # the limit of this attempt is kept with it: the heartbeat, the watchdog and the outbox read it from the row
            sr["time_limit_s"] = math.ceil(self.settings.stage_timeout(sr["stage"]))
            conn.execute("update perception.stage_run set time_limit_s=%s where id=%s",
                         [sr["time_limit_s"], sr["id"]])
            emit(conn, sr["run_id"], "stage.started", sr["stage"], {"attempt": sr["attempt"]})
            return sr, sr["attempt"]

    def _load(self, run_id: Any):
        with self.db.tx() as conn:
            run = conn.execute("select * from perception.run where id=%s", [run_id]).fetchone()
            if run is None:
                raise Fenced("the run was deleted")
            match = conn.execute("select * from core.match where id=%s", [run["match_id"]]).fetchone()
            assets = conn.execute("select * from core.video_asset where id = any(%s) order by seq_no",
                                  [run["video_asset_ids"]]).fetchall()
        return run, match, assets

    def _deps(self, sr: dict) -> dict[str, StageInput]:
        with self.db.tx() as conn:
            rows = conn.execute(
                "select stage, artifact_prefix, output_hash from perception.stage_run"
                " where run_id=%s and stage = any(%s) and status='succeeded'",
                [sr["run_id"], list(deps_of(sr["stage"]))]).fetchall()
        return {r["stage"]: StageInput(r["stage"], r["artifact_prefix"], r["output_hash"]) for r in rows}

    # ------------------------------------------------------------------ heartbeat
    def _heartbeat(self, sr: dict, attempt: int, cancel: threading.Event, timed_out: threading.Event,
                   stop: threading.Event, progress: dict[str, float]) -> None:
        last_emitted = 0.0
        limit = sr["time_limit_s"]
        deadline = time.monotonic() + limit
        with log_context(run_id=sr["run_id"], stage=sr["stage"], attempt=attempt):
            while not stop.wait(self.settings.heartbeat_interval_seconds):
                if time.monotonic() > deadline and not timed_out.is_set():
                    log.warning("the stage is over its time limit, asking it to stop", extra={"limit_seconds": limit})
                    timed_out.set()
                try:
                    with self.db.tx() as conn:
                        ok = conn.execute(
                            "update perception.stage_run s set heartbeat_at=now(), progress=%s"
                            " where s.id=%s and s.status='running' and s.attempt=%s and " + ACTIVE_RUN + " returning id",
                            [progress["value"], sr["id"], attempt]).fetchone()
                    if not ok:
                        cancel.set()
                        return
                    if progress["value"] - last_emitted >= 0.05:
                        last_emitted = progress["value"]
                        with self.db.tx() as conn:
                            emit(conn, sr["run_id"], "stage.progress", sr["stage"], {"progress": round(last_emitted, 3)})
                except Exception:  # noqa: BLE001 - transient DB failure, retry on the next tick
                    log.warning("heartbeat was not saved; after %g s without one the stage is given to another worker",
                                self.settings.heartbeat_timeout_seconds, exc_info=True)

    # ------------------------------------------------------------------ outcomes
    def _finish(self, sr: dict, attempt: int, impl: StageImpl, ctx: StageContext, result: StageResult) -> str:
        if result.gate == Gate.WAITING_FOR_INPUT:
            with self.db.tx() as conn:
                lock_run(conn, sr["run_id"])
                ok = conn.execute(
                    "update perception.stage_run s set status='waiting_for_input', gate='waiting_for_input',"
                    " needs_input=%s, worker_id=null where s.id=%s and s.status='running' and s.attempt=%s"
                    " and " + ACTIVE_RUN + " returning s.id",
                    [Jsonb(result.needs_input or {}), sr["id"], attempt]).fetchone()
                if not ok:
                    raise Fenced("lost the stage before waiting_for_input")
                emit(conn, sr["run_id"], "stage.finished", sr["stage"], {"waiting_for_input": True})
                # said at once: other branches may work for another hour
                emit(conn, sr["run_id"], "run.needs_input", sr["stage"], result.needs_input or {})
            return "waiting_for_input"
        if result.gate == Gate.FAILED:
            raise PermanentStageError("the quality gate of the stage failed: "
                                      + str(result.quality.get("reason", "no reason given")))

        prefix = attempt_prefix(str(sr["run_id"]), sr["stage"], attempt)
        # degrade is the level the stage was asked to use; it is in the manifest, not in the hash: a smaller batch gives
        # the same result, and the cache key stays the same
        output_hash = commit_files(self.store, prefix, result.files,
                                   meta={"stage": sr["stage"], "attempt": attempt, "version": impl.version,
                                         "degrade": sr["resource_failures"]})
        ops = impl.build_db_ops(ctx.run, ctx.match, result_files(result.files)) if impl.db_outputs else None
        with self.db.tx() as conn:  # CAS and result writes go in one transaction
            lock_run(conn, sr["run_id"])
            ok = conn.execute(
                "update perception.stage_run s set status='succeeded', gate=%s, artifact_prefix=%s,"
                " output_hash=%s, quality=%s, warnings=%s, progress=1, finished_at=now(), error=null, needs_input=null"
                " where s.id=%s and s.status='running' and s.attempt=%s and " + ACTIVE_RUN + " returning s.id",
                [result.gate.value, prefix, output_hash, Jsonb(result.quality), Jsonb(result.warnings), sr["id"],
                 attempt]).fetchone()
            if not ok:
                raise Fenced("commit rejected: attempt is stale or run is not active")
            if ops:
                ops(conn)
            add_warnings(conn, sr["run_id"], sr["stage"], result.warnings)
            emit(conn, sr["run_id"], "stage.finished", sr["stage"], {"cached": False})
        self._drop_checkpoints(ctx)
        return "succeeded"

    def _drop_checkpoints(self, ctx: StageContext) -> None:
        try:
            self.store.delete_prefix(ctx.checkpoint_prefix)
        except Exception:  # noqa: BLE001 - the result is already saved
            log.warning("temporary parts of a finished stage were left in the storage", exc_info=True)

    def _fail(self, sr: dict, attempt: int, err: BaseException, *, permanent: bool) -> str:
        d = describe_exception(err)
        info = {"type": d["type"], "message": d["message"][:500], "where": d["where"]}
        with self.db.tx() as conn:
            lock_run(conn, sr["run_id"])
            row = conn.execute(
                "update perception.stage_run s set failures=failures+1,"
                " resource_failures=resource_failures+%(res)s,"
                " status = case when %(final)s or failures+1 >= %(max)s then 'failed' else 'pending' end,"
                " retry_at = now() + make_interval(secs => %(base)s * power(4, failures)),"
                " error=%(err)s, worker_id=null,"
                " finished_at = case when %(final)s or failures+1 >= %(max)s then now() else null end"
                " where s.id=%(id)s and s.status='running' and s.attempt=%(attempt)s"
                " returning s.status, s.failures, extract(epoch from retry_at - now())::float as pause",
                {"final": permanent, "max": self.settings.stage_max_attempts, "err": Jsonb(info), "id": sr["id"],
                 "base": self.settings.stage_retry_base_seconds, "attempt": attempt,
                 "res": int(isinstance(err, ResourceExhausted))}).fetchone()
            if row:
                failed = row["status"] == "failed"
                emit(conn, sr["run_id"], "stage.failed" if failed else "stage.retry", sr["stage"],
                     {"attempt": attempt, "error": {"type": info["type"], "message": info["message"]}})
        if not row:
            log.warning("stage failed, but the attempt was no longer current", exc_info=err)
            self._drop_unreferenced_attempt(sr, attempt)
            return "fenced"
        # this attempt never committed (a commit would have made the row succeeded): its files are garbage
        self._drop_attempt_files(sr, attempt)
        fields = {"attempt": attempt, "failures": row["failures"], "max_failures": self.settings.stage_max_attempts}
        if not failed:
            log.warning("stage failed and will be retried in %g s", row["pause"], exc_info=err, extra=fields)
            return "retry"
        log.error("stage failed for good: %s", "a retry cannot fix this error" if permanent else "no attempts left",
                  exc_info=err, extra=fields)
        return "failed"


def add_warnings(conn, run_id: Any, stage: str, warnings: list[dict[str, Any]]) -> None:
    if warnings:
        conn.execute("update perception.run set warnings = warnings || %s where id=%s", [Jsonb(warnings), run_id])
        emit(conn, run_id, "run.warning", stage, {"warnings": warnings})
