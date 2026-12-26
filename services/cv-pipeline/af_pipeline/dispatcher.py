"""Dispatcher: moves runs through the stage graph.

Does not depend on Celery: ``enqueue(stage_run_id, queue)`` is passed in from outside (in tests it is a direct call
to the runner). Each run is processed in its own transaction under a row lock on run
(``for update skip locked``), so several dispatcher instances do not interfere with each other. Artifact files for
a cache hit are read between transactions: slow storage must not hold the run row.

A run that cannot be processed does not stop the others. If the reason is not the infrastructure (database, storage),
the run is failed after a few attempts with the reason written into its events.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from psycopg.types.json import Jsonb

from af_common.db import Database
from af_common.jsonlog import describe_exception, log_context
from af_common.settings import Settings
from af_contracts import RunStatus, StageStatus, deps_of, ready_stages
from af_pipeline import cache
from af_pipeline.config import effective_config
from af_pipeline.events import emit, lock_run
from af_pipeline.runner import add_warnings
from af_pipeline.stages.base import DbOps, StageImpl
from af_pipeline.store import ArtifactStore, stored_files

log = logging.getLogger("af.dispatcher")

Enqueue = Callable[[str, str], None]
ACTIVE = (RunStatus.PENDING.value, RunStatus.RUNNING.value, RunStatus.WAITING_FOR_INPUT.value)
INFRASTRUCTURE = (psycopg.OperationalError, BotoCoreError, ClientError, OSError)
MAX_RUN_ERRORS = 5
BROKER_RETRY_SECONDS = 5


class BrokerDown(Exception):
    pass


@dataclass
class _Replay:
    """A cache hit whose files were already read."""

    hit: dict[str, Any]
    usable: bool
    ops: DbOps | None = None


class Dispatcher:
    def __init__(self, db: Database, store: ArtifactStore, settings: Settings,
                 impls: dict[str, StageImpl], enqueue: Enqueue) -> None:
        self.db, self.store, self.settings, self.impls, self.enqueue = db, store, settings, impls, enqueue
        self._errors: dict[Any, int] = {}  # run id -> consecutive errors that are its own fault
        self._outages: dict[Any, int] = {}  # run id -> consecutive passes that the infrastructure did not allow

    def tick(self) -> int:
        """One pass over active runs; returns the number of stages sent to the queue."""
        with self.db.tx() as conn:
            run_ids = [r["id"] for r in conn.execute(
                "select id from perception.run where status = any(%s) order by created_at", [list(ACTIVE)])]
        queued = 0
        for rid in run_ids:
            with log_context(run_id=rid):
                try:
                    queued += self._advance(rid)
                    self._errors.pop(rid, None)
                    if n := self._outages.pop(rid, 0):
                        log.info("the run is advanced again", extra={"failed_passes": n})
                except BrokerDown:
                    break  # already logged; the other runs would fail in the same way
                except Exception as e:  # noqa: BLE001 - the other runs must go on
                    self._run_error(rid, e)
        for counts in (self._errors, self._outages):
            for rid in set(counts) - set(run_ids):
                del counts[rid]
        return queued

    # ------------------------------------------------------------------ errors
    def _run_error(self, run_id: Any, e: Exception) -> None:
        if isinstance(e, INFRASTRUCTURE):
            n = self._outages[run_id] = self._outages.get(run_id, 0) + 1
            if n & (n - 1) == 0:  # the 1st, 2nd, 4th, 8th... time: an outage is visible but does not flood the log
                log.warning("the run was not advanced (%d passes in a row), the next pass tries again", n, exc_info=True)
            return
        n = self._errors[run_id] = self._errors.get(run_id, 0) + 1
        if n < MAX_RUN_ERRORS:
            log.warning("the run cannot be advanced (%d of %d tries before it is failed)", n, MAX_RUN_ERRORS, exc_info=True)
            return
        log.error("the run is failed: it cannot be advanced", exc_info=True)
        d = describe_exception(e)
        with self.db.tx() as conn:
            if lock_run(conn, run_id) in ACTIVE:
                self._fail_run(conn, run_id, None, {"type": d["type"], "message": d["message"][:500]})

    def _fail_run(self, conn: psycopg.Connection, run_id: Any, stage: str | None, error: dict | None) -> None:
        # running stages are canceled too: their heartbeat notices it and they stop
        conn.execute("update perception.stage_run set status='canceled' where run_id=%s"
                     " and status in ('pending','queued','running','waiting_for_input')", [run_id])
        conn.execute("update perception.run set status='failed', finished_at=now() where id=%s", [run_id])
        shown = {k: v for k, v in (error or {}).items() if k in ("type", "message")}
        emit(conn, run_id, "run.failed", stage, {"error": shown or None})
        log.error("run failed", extra={"failed_stage": stage, "reason": shown.get("message")})

    # ------------------------------------------------------------------ one run
    def _advance(self, run_id: Any) -> int:
        sent = 0
        replays: dict[tuple[str, Any], _Replay] = {}
        while True:
            to_enqueue, to_read = self._pass(run_id, replays)
            self._send(run_id, to_enqueue)
            sent += len(to_enqueue)
            if not to_read:
                return sent
            for stage, hit, run, match in to_read:
                replays[(stage, hit["id"])] = self._read_replay(stage, hit, run, match)

    def _read_replay(self, stage: str, hit: dict, run: dict, match: dict) -> _Replay:
        if not cache.artifact_complete(self.store, hit["artifact_prefix"]):
            log.warning("cached files are missing in the storage, the stage is computed again",
                        extra={"stage": stage, "prefix": hit["artifact_prefix"]})
            return _Replay(hit, usable=False)
        impl = self.impls[stage]
        ops = impl.build_db_ops(run, match, stored_files(self.store, hit["artifact_prefix"])) if impl.db_outputs else None
        return _Replay(hit, usable=True, ops=ops)

    def _send(self, run_id: Any, batch: list[tuple[Any, str]]) -> None:
        for i, (sr_id, queue) in enumerate(batch):
            try:
                self.enqueue(str(sr_id), queue)
            except Exception as e:  # noqa: BLE001 - any broker error
                log.error("the broker did not accept the message; the stages wait %d s and are sent again",
                          BROKER_RETRY_SECONDS, exc_info=True, extra={"queue": queue, "n_stages": len(batch) - i})
                with self.db.tx() as conn:
                    lock_run(conn, run_id)
                    conn.execute("update perception.stage_run set status='pending', queued_at=null,"
                                 " retry_at=now() + make_interval(secs => %s) where id = any(%s) and status='queued'",
                                 [BROKER_RETRY_SECONDS, [x[0] for x in batch[i:]]])
                raise BrokerDown from e

    def _pass(self, run_id: Any, replays: dict) -> tuple[list[tuple[Any, str]], list[tuple]]:
        """One transaction: finish stages from the cache, queue the ready ones, update the run status.

        Returns (stages to send, cache hits whose files must be read first)."""
        to_enqueue: list[tuple[Any, str]] = []
        to_read: list[tuple] = []
        with self.db.tx() as conn:
            run = conn.execute(
                "select * from perception.run where id = %s and status = any(%s) for update skip locked",
                [run_id, list(ACTIVE)]).fetchone()
            if run is None:
                return [], []
            match = conn.execute("select * from core.match where id = %s", [run["match_id"]]).fetchone()
            config = effective_config(run["config"], run["match_id"])
            progressed = True
            while progressed:  # cache hits unlock the next stages within this same pass
                progressed = False
                rows = {r["stage"]: r for r in conn.execute(
                    "select *, coalesce(retry_at > now(), false) as paused from perception.stage_run"
                    " where run_id = %s", [run_id])}
                for stage in ready_stages({s: r["status"] for s, r in rows.items()}):
                    if rows[stage]["paused"] or any(stage == x[0] for x in to_read):
                        continue
                    impl = self.impls[stage]
                    dep_hashes = {d: rows[d]["output_hash"] or "" for d in deps_of(stage)}
                    key = cache.compute_cache_key(impl, config, dep_hashes, impl.external_inputs(conn, run))
                    hit = cache.find_hit(conn, run["match_id"], stage, key)
                    replay = replays.get((stage, hit["id"])) if hit else None
                    if hit and replay is None:
                        to_read.append((stage, hit, run, match))
                    elif replay and replay.usable:
                        progressed |= self._reuse(conn, run, rows[stage], key, dep_hashes, replay)
                    else:
                        self._queue(conn, rows[stage], key, dep_hashes, to_enqueue)
            self._refresh_run(conn, run)
        return to_enqueue, to_read

    def _reuse(self, conn: psycopg.Connection, run: dict, sr: dict, key: str, dep_hashes: dict,
               replay: _Replay) -> bool:
        hit = replay.hit
        ok = conn.execute(
            "update perception.stage_run set status='succeeded', gate=%s, cache_key=%s, input_hashes=%s,"
            " output_hash=%s, artifact_prefix=%s, reused_from=%s, progress=1, quality=%s, warnings=%s,"
            " started_at=now(), finished_at=now() where id=%s and status='pending' returning id",
            [hit["gate"], key, Jsonb(dep_hashes), hit["output_hash"], hit["artifact_prefix"], hit["id"],
             Jsonb(hit["quality"]), Jsonb(hit["warnings"]), sr["id"]]).fetchone()
        if not ok:
            return False
        if replay.ops:
            replay.ops(conn)
        add_warnings(conn, run["id"], sr["stage"], hit["warnings"])
        emit(conn, run["id"], "stage.finished", sr["stage"], {"cached": True})
        return True

    def _queue(self, conn: psycopg.Connection, sr: dict, key: str, dep_hashes: dict, to_enqueue: list) -> None:
        upd = conn.execute(
            "update perception.stage_run set status='queued', cache_key=%s, input_hashes=%s,"
            " queued_at=clock_timestamp(), retry_at=null where id=%s and status='pending' returning id, queue",
            [key, Jsonb(dep_hashes), sr["id"]]).fetchone()
        if upd:
            emit(conn, sr["run_id"], "stage.queued", sr["stage"], {"queue": upd["queue"]})
            to_enqueue.append((upd["id"], upd["queue"]))

    def _refresh_run(self, conn: psycopg.Connection, run: dict) -> None:
        rid = run["id"]
        rows = conn.execute("select stage, status, error from perception.stage_run where run_id=%s", [rid]).fetchall()
        st = [r["status"] for r in rows]
        S = StageStatus
        if S.FAILED in st:
            bad = next(r for r in rows if r["status"] == S.FAILED)
            self._fail_run(conn, rid, bad["stage"], bad["error"])
            return
        if all(s == S.SUCCEEDED for s in st):
            conn.execute("update perception.run set status='succeeded', finished_at=now(),"
                         " started_at=coalesce(started_at, now()) where id=%s", [rid])
            # the first successful run of a match becomes active automatically
            conn.execute("select perception.activate_run(%s, %s, 'auto')", [run["match_id"], rid])
            emit(conn, rid, "run.finished", None, {})
            log.info("run finished")
            return
        busy = any(s in (S.QUEUED, S.RUNNING) for s in st)
        waiting = any(s == S.WAITING_FOR_INPUT for s in st)
        started = any(s != S.PENDING for s in st)
        new = run["status"]
        if waiting and not busy:
            new = RunStatus.WAITING_FOR_INPUT.value
        elif started:
            new = RunStatus.RUNNING.value
        if new != run["status"]:
            conn.execute("update perception.run set status=%s, started_at=coalesce(started_at, now())"
                         " where id=%s", [new, rid])
            if run["status"] == RunStatus.PENDING.value:
                emit(conn, rid, "run.started", None, {})
