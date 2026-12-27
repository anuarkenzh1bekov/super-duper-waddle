"""Dispatcher: moves runs through the stage graph.

Does not depend on Celery: ``enqueue(stage_run_id, queue)`` is passed in from outside (in tests it is a direct call
to the runner). Each run is processed in its own transaction under a row lock on run
(``for update skip locked``), so several dispatcher instances do not interfere with each other. Artifact files for
a cache hit are read between transactions: slow storage must not hold the run row.

A run that is complete is finished and shown in a transaction of its own: showing it changes the match, and the match is
always locked before the run.

A run that cannot be processed does not stop the others. If the reason is not the infrastructure (database, storage),
the run is failed after a few attempts with the reason written into its events.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from psycopg.types.json import Jsonb

from af_common.db import Conn, Database, one
from af_common.jsonlog import describe_exception, log_context
from af_common.settings import Settings
from af_contracts import RunStatus, StageStatus, deps_of, ready_stages
from af_pipeline import cache, outage
from af_pipeline.config import effective_config
from af_pipeline.events import emit, hold_match, lock_run
from af_pipeline.runner import add_warnings
from af_pipeline.stages.base import DbOps, StageImpl
from af_pipeline.store import ArtifactStore, is_missing, stored_files
from af_sports import sport_version

log = logging.getLogger("af.dispatcher")

Enqueue = Callable[[str, str, float], None]  # stage run id, queue, time limit of the stage in seconds
ACTIVE = (RunStatus.PENDING.value, RunStatus.RUNNING.value, RunStatus.WAITING_FOR_INPUT.value)
INFRASTRUCTURE = (psycopg.OperationalError, BotoCoreError, ClientError, OSError)
MAX_RUN_ERRORS = 5
BROKER_RETRY_SECONDS = 5
# An infrastructure error that keeps coming back ends the work (outage.LIMIT_SECONDS, outage.MIN_TRIES). Without the bound a
# query that is always too slow (statement_timeout is an OperationalError too) would be retried for ever.
# the outage marker goes away when the stage moves on; an error of an earlier real failure stays
CLEAR_OUTAGE = "case when error ? 'outage_since' then null else error end"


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
        self._outage_since: dict[Any, float] = {}  # run id -> monotonic time of the first of those passes
        self._stage_now: dict[Any, str | None] = {}  # run id -> stage being prepared, to blame an infrastructure error

    def tick(self, progress: Callable[[], None] = lambda: None) -> int:
        """One pass over active runs; returns the number of stages sent to the queue.

        ``progress`` is called before every run: with a hanging storage each of them can take a minute."""
        with self.db.tx() as conn:
            run_ids = [r["id"] for r in conn.execute(
                "select id from perception.run where status = any(%s) order by created_at", [list(ACTIVE)])]
        queued = 0
        for rid in run_ids:
            progress()
            with log_context(run_id=rid):
                try:
                    queued += self._advance(rid)
                    self._errors.pop(rid, None)
                    self._outage_since.pop(rid, None)
                    if n := self._outages.pop(rid, 0):
                        log.info("the run is advanced again", extra={"failed_passes": n})
                except BrokerDown:
                    break  # already logged; the other runs would fail in the same way
                except Exception as e:  # noqa: BLE001 - the other runs must go on
                    self._run_error(rid, e)
        for counts in (self._errors, self._outages, self._outage_since, self._stage_now):
            for rid in set(counts) - set(run_ids):
                del counts[rid]
        return queued

    # ------------------------------------------------------------------ errors
    def _run_error(self, run_id: Any, e: Exception) -> None:
        if isinstance(e, INFRASTRUCTURE):
            stage = self._stage_now.pop(run_id, None)
            if stage is not None:
                self._stage_outage(run_id, stage, e)
                return
            n = self._outages[run_id] = self._outages.get(run_id, 0) + 1
            if n & (n - 1) == 0:  # the 1st, 2nd, 4th, 8th... time: an outage is visible but does not flood the log
                log.warning("the run was not advanced (%d passes in a row), the next pass tries again", n, exc_info=True)
            since = self._outage_since.setdefault(run_id, time.monotonic())
            if n >= outage.MIN_TRIES and time.monotonic() - since >= outage.LIMIT_SECONDS:
                self._fail_for_outage(run_id, None, e)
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

    def _stage_outage(self, run_id: Any, stage: str, e: Exception) -> None:
        """The infrastructure did not let a pending stage be prepared. The error is kept in the stage row, which then waits
        with a growing pause. The marker lives in the database, so a restart of the scheduler does not restart the clock.
        After outage.LIMIT_SECONDS the stage fails with the reason. A failure to write the marker is only logged."""
        d = describe_exception(e)
        try:
            with self.db.tx() as conn:
                row = conn.execute(
                    "update perception.stage_run s set error = jsonb_build_object('type', %(type)s::text,"
                    " 'message', %(msg)s::text,"
                    " 'outage_since', coalesce(s.error->>'outage_since', clock_timestamp()::text),"
                    " 'outage_passes', coalesce((s.error->>'outage_passes')::int, 0) + 1),"
                    " retry_at = clock_timestamp() + make_interval(secs => least(%(max)s::float8,"
                    "   %(base)s::float8 * power(2, coalesce((s.error->>'outage_passes')::int, 0))))"
                    " where s.run_id=%(run)s and s.stage=%(stage)s and s.status='pending'"
                    " returning (s.error->>'outage_passes')::int as passes,"
                    " extract(epoch from clock_timestamp() - (s.error->>'outage_since')::timestamptz) as elapsed",
                    {"type": d["type"], "msg": d["message"][:500], "max": outage.MAX_PAUSE_SECONDS,
                     "base": BROKER_RETRY_SECONDS, "run": run_id, "stage": stage}).fetchone()
        except Exception:  # the pass is tried again on the next tick
            log.error("the outage of a stage could not be recorded", exc_info=True, extra={"stage": stage})
            return
        if row is None:
            return  # no longer pending: the run has moved on by itself
        if row["passes"] < outage.MIN_TRIES or row["elapsed"] < outage.LIMIT_SECONDS:
            if row["passes"] & (row["passes"] - 1) == 0:  # visible, but not in the log on every pass
                log.warning("the stage cannot be prepared (%d passes in a row), it waits and is tried again",
                            row["passes"], exc_info=True, extra={"stage": stage})
            return
        self._fail_for_outage(run_id, stage, e)

    def _fail_for_outage(self, run_id: Any, stage: str | None, e: Exception) -> None:
        """Ends the stage (or the run, when no stage can be blamed) with the reason the outage was given."""
        d = describe_exception(e)
        reason = {"type": d["type"], "message": (f"the database or the storage did not answer for"
                                                 f" {outage.LIMIT_SECONDS / 60:g} minutes: {d['message']}")[:500]}
        log.error("the outage lasts too long, the run is failed", extra={"stage": stage, "reason": reason["message"]})
        with self.db.tx() as conn:
            if lock_run(conn, run_id) not in ACTIVE:
                return
            if stage is None:
                self._fail_run(conn, run_id, None, reason)
                return
            conn.execute("update perception.stage_run set status='failed', finished_at=now(), error=%s"
                         " where run_id=%s and stage=%s and status='pending'", [Jsonb(reason), run_id, stage])
            run = one(conn.execute("select * from perception.run where id=%s", [run_id]))
            self._refresh_run(conn, run)  # fails the run with the stage's error

    def _fail_run(self, conn: Conn, run_id: Any, stage: str | None, error: dict | None) -> None:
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
            to_enqueue, to_read, complete = self._pass(run_id, replays)
            if complete:
                self._complete(run_id)
                return sent
            self._send(run_id, to_enqueue)
            sent += len(to_enqueue)
            if not to_read:
                return sent
            for stage, hit, run, match in to_read:
                self._stage_now[run_id] = stage
                replays[(stage, hit["id"])] = self._read_replay(stage, hit, run, match)
            self._stage_now[run_id] = None

    def _read_replay(self, stage: str, hit: dict, run: dict, match: dict) -> _Replay:
        try:
            if not cache.artifact_complete(self.store, hit["artifact_prefix"]):
                log.warning("cached files are missing in the storage, the stage is computed again",
                            extra={"stage": stage, "prefix": hit["artifact_prefix"]})
                return _Replay(hit, usable=False)
            impl = self.impls[stage]
            ops = impl.build_db_ops(run, match, stored_files(self.store, hit["artifact_prefix"])) \
                if impl.db_outputs else None
        except Exception as e:  # a file that vanished, is refused or makes no sense: the stage is computed again
            if not is_missing(e) and (outage.is_outage(e) or isinstance(e, INFRASTRUCTURE) and not isinstance(e, ClientError)):
                raise
            log.warning("a cached result cannot be read, the stage is computed again", exc_info=True,
                        extra={"stage": stage, "prefix": hit["artifact_prefix"]})
            return _Replay(hit, usable=False)
        return _Replay(hit, usable=True, ops=ops)

    def _send(self, run_id: Any, batch: list[tuple[Any, str, float]]) -> None:
        for i, (sr_id, queue, limit) in enumerate(batch):
            try:
                self.enqueue(str(sr_id), queue, limit)
            except Exception as e:  # any broker error
                log.error("the broker did not accept the message; the stages wait %d s and are sent again",
                          BROKER_RETRY_SECONDS, exc_info=True, extra={"queue": queue, "n_stages": len(batch) - i})
                with self.db.tx() as conn:
                    lock_run(conn, run_id)
                    conn.execute("update perception.stage_run set status='pending', queued_at=null,"
                                 " retry_at=now() + make_interval(secs => %s) where id = any(%s) and status='queued'",
                                 [BROKER_RETRY_SECONDS, [x[0] for x in batch[i:]]])
                raise BrokerDown from e

    def _pass(self, run_id: Any, replays: dict) -> tuple[list[tuple[Any, str, float]], list[tuple], bool]:
        """One transaction: finish stages from the cache, queue the ready ones, update the run status.

        Returns (stages to send, cache hits whose files must be read first, whether all stages are done)."""
        to_enqueue: list[tuple[Any, str, float]] = []
        to_read: list[tuple] = []
        self._stage_now[run_id] = None
        # model files are read before the run row is locked: a slow disk must not hold the lock
        weights: dict[str, str] = {}
        no_weights: dict[str, dict] = {}  # stage -> reason; it matters only for a run that needs this stage now
        for s, i in self.impls.items():
            try:
                if i.weights:
                    weights[s] = cache.weights_digest(i.weights)
            except cache.MissingWeights as e:
                no_weights[s] = {"type": type(e).__name__, "message": str(e)}
        with self.db.tx() as conn:
            hold_match(conn, run_id)
            run = conn.execute(
                "select * from perception.run where id = %s and status = any(%s) for update skip locked",
                [run_id, list(ACTIVE)]).fetchone()
            if run is None:
                return [], [], False
            match = one(conn.execute("select * from core.match where id = %s", [run["match_id"]]))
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
                    if stage in no_weights:  # a retry cannot help: the image or the setup is wrong
                        conn.execute("update perception.stage_run set status='failed', finished_at=now(), error=%s"
                                     " where id=%s and status='pending'", [Jsonb(no_weights[stage]), rows[stage]["id"]])
                        continue  # _refresh_run below fails the run with this reason
                    self._stage_now[run_id] = stage  # an infrastructure error below is this stage's
                    impl = self.impls[stage]
                    dep_hashes = {d: rows[d]["output_hash"] or "" for d in deps_of(stage)}
                    key = cache.compute_cache_key(impl, config, dep_hashes, impl.external_inputs(conn, run),
                                                  sport_version(match["sport"]), weights.get(stage))
                    hit = cache.find_hit(conn, run["match_id"], stage, key)
                    replay = replays.get((stage, hit["id"])) if hit else None
                    if hit and replay is None:
                        to_read.append((stage, hit, run, match))
                        continue
                    done = self._reuse(conn, run, rows[stage], key, dep_hashes, replay) if replay and replay.usable else None
                    if done is not None:
                        progressed |= done
                    else:
                        self._queue(conn, rows[stage], key, dep_hashes, to_enqueue)
            self._stage_now[run_id] = None
            complete = self._refresh_run(conn, run)
        return to_enqueue, to_read, complete

    def _complete(self, run_id: Any) -> None:
        """All stages are done: finish the run and show it if it is the first one of its match. If the scheduler dies before
        this, the next pass finds the run in the same state and comes here again."""
        with self.db.tx() as conn:
            conn.execute("select core.lock_match(match_id, true) from perception.run where id=%s", [run_id])
            if lock_run(conn, run_id) not in ACTIVE:
                return  # canceled in the meantime
            rows = conn.execute("select stage, status from perception.stage_run where run_id=%s", [run_id]).fetchall()
            if any(r["status"] != StageStatus.SUCCEEDED for r in rows):
                return
            # a run is synthetic while one of its stages makes its data up; a cached stage has the same implementation
            synthetic = any(self.impls[r["stage"]].synthetic for r in rows)
            conn.execute("update perception.run set status='succeeded', finished_at=now(), synthetic=%s,"
                         " started_at=coalesce(started_at, now()) where id=%s", [synthetic, run_id])
            # the first successful run of a match becomes active automatically
            conn.execute("select perception.activate_run(match_id, id, 'auto') from perception.run where id=%s", [run_id])
            emit(conn, run_id, "run.finished", None, {})
        log.info("run finished")

    def _reuse(self, conn: Conn, run: dict, sr: dict, key: str, dep_hashes: dict,
               replay: _Replay) -> bool | None:
        """Whether the stage is done now. None: the rows of the cached result cannot be written again (its files are from a time
        when they looked different), and nothing was changed: the stage has to be computed."""
        try:
            with conn.transaction():  # a savepoint: the other stages of this pass stay
                return self._replay(conn, run, sr, key, dep_hashes, replay)
        except Exception as e:  # the infrastructure is waited out as everywhere else
            if isinstance(e, INFRASTRUCTURE):
                raise
            log.warning("a cached result cannot be used, the stage is computed again", exc_info=True,
                        extra={"stage": sr["stage"], "prefix": replay.hit["artifact_prefix"]})
            replay.usable = False
            return None

    def _replay(self, conn: Conn, run: dict, sr: dict, key: str, dep_hashes: dict, replay: _Replay) -> bool:
        hit = replay.hit
        ok = conn.execute(
            "update perception.stage_run set status='succeeded', gate=%s, cache_key=%s, input_hashes=%s,"
            " output_hash=%s, artifact_prefix=%s, reused_from=%s, progress=1, quality=%s, warnings=%s,"
            " started_at=now(), finished_at=now(), error=" + CLEAR_OUTAGE + " where id=%s and status='pending'"
            " returning id",
            [hit["gate"], key, Jsonb(dep_hashes), hit["output_hash"], hit["artifact_prefix"], hit["id"],
             Jsonb(hit["quality"]), Jsonb(hit["warnings"]), sr["id"]]).fetchone()
        if not ok:
            return False
        if replay.ops:
            replay.ops(conn)
        add_warnings(conn, run["id"], sr["stage"], hit["warnings"])
        emit(conn, run["id"], "stage.finished", sr["stage"], {"cached": True})
        return True

    def _queue(self, conn: Conn, sr: dict, key: str, dep_hashes: dict, to_enqueue: list) -> None:
        upd = conn.execute(
            "update perception.stage_run set status='queued', cache_key=%s, input_hashes=%s,"
            " queued_at=clock_timestamp(), retry_at=null, error=" + CLEAR_OUTAGE
            + " where id=%s and status='pending' returning id, queue",
            [key, Jsonb(dep_hashes), sr["id"]]).fetchone()
        if upd:
            emit(conn, sr["run_id"], "stage.queued", sr["stage"], {"queue": upd["queue"]})
            to_enqueue.append((upd["id"], upd["queue"], self.settings.stage_timeout(sr["stage"])))

    def _refresh_run(self, conn: Conn, run: dict) -> bool:
        """Bring the status of the run in line with its stages. True: all of them are done, see _complete."""
        rid = run["id"]
        rows = conn.execute("select stage, status, error from perception.stage_run where run_id=%s", [rid]).fetchall()
        st = [r["status"] for r in rows]
        S = StageStatus
        if S.FAILED in st:
            bad = next(r for r in rows if r["status"] == S.FAILED)
            self._fail_run(conn, rid, bad["stage"], bad["error"])
            return False
        if all(s == S.SUCCEEDED for s in st):
            return True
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
        return False
