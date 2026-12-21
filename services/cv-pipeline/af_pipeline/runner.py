"""Stage runner: claim the stage, execute it, commit the result.

Fencing: every stage transition is a compare-and-set on ``(status, attempt)``.
``attempt`` grows on every claim, so a zombie worker that the watchdog has already
replaced cannot update its heartbeat or commit a result. The commit point is the CAS in the DB;
files in S3 are written under the attempt's own prefix and mean nothing without the CAS.
"""

from __future__ import annotations

import logging
import socket
import threading
import traceback
from typing import Any

from psycopg.types.json import Jsonb

from af_common.db import Database
from af_common.settings import Settings
from af_contracts import Gate, deps_of
from af_pipeline.config import effective_config
from af_pipeline.events import emit
from af_pipeline.stages.base import (
    Fenced,
    PermanentStageError,
    StageContext,
    StageImpl,
    StageInput,
    StageResult,
)
from af_pipeline.store import ArtifactStore, attempt_prefix, commit_files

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
            return "skipped"
        sr, attempt = claimed
        impl = self.impls[sr["stage"]]
        cancel = threading.Event()
        progress = {"value": 0.0}
        stop_hb = threading.Event()
        hb = threading.Thread(target=self._heartbeat, daemon=True,
                              args=(sr["id"], attempt, cancel, stop_hb, progress, sr["run_id"], sr["stage"]))
        hb.start()
        try:
            run, match, assets = self._load(sr["run_id"])
            ctx = StageContext(
                db=self.db, store=self.store, settings=self.settings, run=run, match=match, assets=assets,
                config=effective_config(run["config"], run["match_id"]), stage=sr["stage"], attempt=attempt,
                stage_run_id=str(sr["id"]), deps=self._deps(sr), cancel=cancel,
                progress_cb=lambda f: progress.__setitem__("value", f))
            result = impl.execute(ctx)
            ctx.check_cancelled()
            return self._finish(sr, attempt, impl, ctx, result)
        except Fenced:
            log.warning("stage attempt fenced", extra={"stage_run_id": str(sr["id"]), "attempt": attempt})
            self._drop_attempt_files(sr, attempt)
            return "fenced"
        except PermanentStageError as e:
            return self._fail(sr, attempt, e, permanent=True)
        except Exception as e:  # noqa: BLE001
            log.error("stage failed: %s", traceback.format_exc(), extra={"stage": sr["stage"]})
            return self._fail(sr, attempt, e, permanent=False)
        finally:
            stop_hb.set()
            hb.join(timeout=5)

    def _drop_attempt_files(self, sr: dict, attempt: int) -> None:
        """A fenced attempt never became the result: its files are garbage (the prefix is the attempt's own)."""
        try:
            self.store.delete_prefix(attempt_prefix(str(sr["run_id"]), sr["stage"], attempt))
        except Exception:  # noqa: BLE001 - best effort; the run prefix is removed with the match anyway
            log.warning("could not delete fenced attempt files", exc_info=True)

    # ------------------------------------------------------------------ claim
    def _claim(self, stage_run_id: str):
        with self.db.tx() as conn:
            sr = conn.execute(
                "update perception.stage_run s set status='running', attempt=attempt+1, worker_id=%s,"
                " heartbeat_at=now(), started_at=coalesce(started_at, now()), progress=0"
                " where s.id=%s and s.status='queued' and " + ACTIVE_RUN + " returning s.*",
                [self.worker_id, stage_run_id]).fetchone()
            if sr is None:
                return None
            emit(conn, sr["run_id"], "stage.started", sr["stage"], {"attempt": sr["attempt"]})
            return sr, sr["attempt"]

    def _load(self, run_id: Any):
        with self.db.tx() as conn:
            run = conn.execute("select * from perception.run where id=%s", [run_id]).fetchone()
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
    def _heartbeat(self, sr_id, attempt, cancel, stop, progress, run_id, stage) -> None:
        last_emitted = 0.0
        while not stop.wait(self.settings.heartbeat_interval_seconds):
            try:
                with self.db.tx() as conn:
                    ok = conn.execute(
                        "update perception.stage_run set heartbeat_at=now(), progress=%s"
                        " where id=%s and status='running' and attempt=%s returning id",
                        [progress["value"], sr_id, attempt]).fetchone()
                    if not ok:
                        cancel.set()
                        return
                    if progress["value"] - last_emitted >= 0.05:
                        last_emitted = progress["value"]
                        emit(conn, run_id, "stage.progress", stage, {"progress": round(last_emitted, 3)})
            except Exception:  # noqa: BLE001 - transient DB failure, retry on the next tick
                log.exception("heartbeat failed")

    # ------------------------------------------------------------------ outcomes
    def _finish(self, sr: dict, attempt: int, impl: StageImpl, ctx: StageContext, result: StageResult) -> str:
        if result.gate == Gate.WAITING_FOR_INPUT:
            with self.db.tx() as conn:
                ok = conn.execute(
                    "update perception.stage_run s set status='waiting_for_input', gate='waiting_for_input',"
                    " needs_input=%s, worker_id=null where s.id=%s and s.status='running' and s.attempt=%s"
                    " and " + ACTIVE_RUN + " returning s.id",
                    [Jsonb(result.needs_input or {}), sr["id"], attempt]).fetchone()
                if not ok:
                    raise Fenced("lost the stage before waiting_for_input")
                emit(conn, sr["run_id"], "stage.finished", sr["stage"], {"waiting_for_input": True})
            return "waiting_for_input"
        if result.gate == Gate.FAILED:
            raise PermanentStageError(str(result.quality.get("reason", "gate_failed")))

        prefix = attempt_prefix(str(sr["run_id"]), sr["stage"], attempt)
        output_hash = commit_files(self.store, prefix, result.files,
                                   meta={"stage": sr["stage"], "attempt": attempt, "version": impl.version})
        ops = impl.build_db_ops(ctx.run, ctx.match, result.files) if impl.db_outputs else None
        with self.db.tx() as conn:  # CAS and result writes go in one transaction
            ok = conn.execute(
                "update perception.stage_run s set status='succeeded', gate=%s, artifact_prefix=%s,"
                " output_hash=%s, quality=%s, progress=1, finished_at=now(), error=null, needs_input=null"
                " where s.id=%s and s.status='running' and s.attempt=%s and " + ACTIVE_RUN + " returning s.id",
                [result.gate.value, prefix, output_hash, Jsonb(result.quality), sr["id"], attempt]).fetchone()
            if not ok:
                raise Fenced("commit rejected: attempt is stale or run is not active")
            if ops:
                ops(conn)
            if result.warnings:
                conn.execute("update perception.run set warnings = warnings || %s where id=%s",
                             [Jsonb(result.warnings), sr["run_id"]])
                emit(conn, sr["run_id"], "run.warning", sr["stage"], {"warnings": result.warnings})
            emit(conn, sr["run_id"], "stage.finished", sr["stage"], {"cached": False})
        return "succeeded"

    def _fail(self, sr: dict, attempt: int, err: BaseException, *, permanent: bool) -> str:
        info = {"type": type(err).__name__, "message": str(err)[:500]}
        with self.db.tx() as conn:
            row = conn.execute(
                "update perception.stage_run s set failures=failures+1,"
                " status = case when %s or failures+1 >= %s then 'failed' else 'pending' end,"
                " error=%s, worker_id=null,"
                " finished_at = case when %s or failures+1 >= %s then now() else null end"
                " where s.id=%s and s.status='running' and s.attempt=%s returning s.status",
                [permanent, self.settings.stage_max_attempts, Jsonb(info), permanent,
                 self.settings.stage_max_attempts, sr["id"], attempt]).fetchone()
            if not row:
                return "fenced"
            kind = "stage.failed" if row["status"] == "failed" else "stage.retry"
            emit(conn, sr["run_id"], kind, sr["stage"], {"attempt": attempt, "error": info})
        return "failed" if row["status"] == "failed" else "retry"
