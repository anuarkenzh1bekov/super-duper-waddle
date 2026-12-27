"""Watchdog: returns stuck stages to work.

* ``running`` with no heartbeat for longer than the timeout: the worker died. ``running`` far beyond the stage time
  limit: the worker is alive but the stage hangs. Both go back to ``pending`` and count as a failure (otherwise a stage
  that kills its worker would restart forever); once attempts run out the stage becomes ``failed``. The old attempt is
  fenced (its ``attempt`` grows on the next claim).
  An old row alone proves nothing: while the database is away nobody can write a heartbeat or save a result. So the
  watchdog has to see the silence, or the stage over its limit, itself, for half of the timeout and with a database that
  answers. After an outage a living worker reports again, or saves its finished work, within that time.
* ``queued`` for too long. Age alone proves nothing: with one GPU worker a stage may wait for hours, so the message is
  sent again after a pause that doubles with every resend, also while the queue is busy. The pause keeps messages from
  piling up while no worker is alive. A duplicate message is harmless because a stage can only be claimed from ``queued``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from af_common.db import Database
from af_common.jsonlog import log_context
from af_common.settings import Settings
from af_pipeline.events import emit, lock_run

log = logging.getLogger("af.watchdog")

HANG_GRACE_SECONDS = 120.0  # the worker stops an overdue stage itself; the watchdog is the last resort

_SILENT = "s.heartbeat_at < now() - make_interval(secs => %(hb)s)"
_OVER_LIMIT = ("s.attempt_started_at < now() - make_interval(secs => coalesce(s.time_limit_s::float8, %(longest)s) + %(grace)s)")
# A queued stage gets its message again after a pause that doubles with every resend. The pause is what keeps this
# from flooding the queue: a long GPU stage in front of it makes it wait for hours, and that is fine.
_LOST = "s.status='queued' and s.queued_at < now() - make_interval(secs => %(queued)s * power(2, least(s.requeues, 6)))"
_ACTIVE = " and exists (select 1 from perception.run r where r.id = s.run_id" \
          " and r.status in ('pending','running','waiting_for_input'))"


class Watchdog:
    def __init__(self, db: Database, settings: Settings, clock: Callable[[], float] = time.monotonic) -> None:
        self.db, self.settings, self.clock = db, settings, clock
        # (stage run id, column) -> its value, since when the watchdog has seen this value there
        self._seen: dict[tuple[Any, str], tuple[Any, float]] = {}

    def sweep(self) -> dict[str, int]:
        try:
            return self._sweep()
        except Exception:
            self._seen.clear()  # the database was away: no worker could report either, so the watch begins again
            raise

    def _sweep(self) -> dict[str, int]:
        s = self.settings
        out = {"requeued_running": 0, "failed": 0, "requeued_queued": 0}
        # the limit of each attempt is in its row (time_limit_s); the longest one is only for rows claimed before it existed
        args = {"hb": s.heartbeat_timeout_seconds, "queued": s.queued_timeout_seconds, "longest": s.longest_stage_timeout,
                "grace": HANG_GRACE_SECONDS + s.heartbeat_timeout_seconds, "max": s.stage_max_attempts,
                "base": s.stage_retry_base_seconds}
        # lost messages first: a stage returned from a dead worker below says nothing about the queue
        with self.db.tx() as conn:
            lost = conn.execute(f"select s.id, s.run_id, s.stage from perception.stage_run s where {_LOST}{_ACTIVE}"
                                " order by s.queued_at", args).fetchall()
        for sr in lost:
            out["requeued_queued"] += _return_queued(self.db, sr, args)
        for sr in self._dead(args):
            status = _return_running(self.db, sr, args)
            if status:
                out["failed" if status == "failed" else "requeued_running"] += 1
        return out

    def _dead(self, args: dict) -> list[dict]:
        """Stages whose silence, or whose time over the limit, was watched for long enough."""
        half = args["hb"] / 2
        with self.db.tx() as conn:  # from half of the timeout on, so that a dead worker is noticed right at its end
            rows = conn.execute(
                f"select s.id, s.run_id, s.stage, s.heartbeat_at, s.attempt_started_at, {_SILENT} as silent, {_OVER_LIMIT} as over_limit"
                " from perception.stage_run s where s.status='running'"
                f" and (s.heartbeat_at < now() - make_interval(secs => %(half)s) or {_OVER_LIMIT}){_ACTIVE}"
                " order by s.queued_at", {**args, "half": half}).fetchall()
        now, before = self.clock(), self._seen
        self._seen = {}

        def watched(sr: dict, column: str) -> bool:
            value, since = before.get((sr["id"], column), (None, now))
            self._seen[sr["id"], column] = (sr[column], since if value == sr[column] else now)
            return now - self._seen[sr["id"], column][1] >= half

        dead = []
        for sr in rows:
            silent = watched(sr, "heartbeat_at") and sr["silent"]
            late = sr["over_limit"] and watched(sr, "attempt_started_at")
            if silent or late:
                dead.append(sr)
        return dead


def _return_running(db: Database, sr: dict, args: dict) -> str | None:
    with db.tx() as conn, log_context(run_id=sr["run_id"], stage=sr["stage"]):
        lock_run(conn, sr["run_id"])
        r = conn.execute(
            "update perception.stage_run s set failures=failures+1, worker_id=null, outages=0, first_outage_at=null,"
            " status = case when failures+1 >= %(max)s then 'failed' else 'pending' end,"
            " finished_at = case when failures+1 >= %(max)s then now() else null end,"
            " retry_at = now() + make_interval(secs => %(base)s * power(4, failures)),"
            f" error = case when {_SILENT}"
            "  then jsonb_build_object('type','WorkerLost','message','the worker stopped sending heartbeats (killed,"
            " out of memory or lost its database connection)')"
            "  else jsonb_build_object('type','StageTimeout','message','the stage did not stop at its time limit') end"
            f" where s.id=%(id)s and s.status='running' and ({_OVER_LIMIT} or ({_SILENT} and s.heartbeat_at=%(seen)s))"
            " returning status, attempt, failures, error",
            {**args, "id": sr["id"], "seen": sr["heartbeat_at"]}).fetchone()
        if r is None:  # finished, taken over or heard from while we were looking
            return None
        failed = r["status"] == "failed"
        emit(conn, sr["run_id"], "stage.failed" if failed else "stage.requeued", sr["stage"],
             {"reason": "worker_lost" if r["error"]["type"] == "WorkerLost" else "timeout", "attempt": r["attempt"]})
        log.log(logging.ERROR if failed else logging.WARNING,
                "stage taken from its worker: %s; %s", r["error"]["message"],
                "no attempts left, the stage failed" if failed else "it will be started again",
                extra={"attempt": r["attempt"], "failures": r["failures"]})
        return r["status"]


def _return_queued(db: Database, sr: dict, args: dict) -> int:
    with db.tx() as conn, log_context(run_id=sr["run_id"], stage=sr["stage"]):
        lock_run(conn, sr["run_id"])
        r = conn.execute(
            "update perception.stage_run s set status='pending', queued_at=null, requeues=requeues+1"
            f" where s.id=%(id)s and {_LOST} returning queue, requeues", {**args, "id": sr["id"]}).fetchone()
        if r is None:
            return 0
        emit(conn, sr["run_id"], "stage.requeued", sr["stage"], {"reason": "queue_timeout"})
        log.warning("the stage waited too long in its queue; its message is sent again (is a worker for this queue"
                    " running?)", extra={"queue": r["queue"], "times": r["requeues"]})
        return 1
