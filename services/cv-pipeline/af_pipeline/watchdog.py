"""Watchdog: returns stuck stages to work.

* ``running`` with no heartbeat for longer than the timeout: the worker died. ``running`` far beyond the stage time
  limit: the worker is alive but the stage hangs. Both go back to ``pending`` and count as a failure (otherwise a stage
  that kills its worker would restart forever); once attempts run out the stage becomes ``failed``. The old attempt is
  fenced (its ``attempt`` grows on the next claim).
* ``queued`` for too long. Age alone proves nothing: with one GPU worker a stage may wait for hours. The message is
  considered lost when a stage queued LATER in the same queue has already been taken, or when nobody works on that
  queue at all. In the second case the pause doubles every time, so messages do not pile up while no worker is alive.
  A duplicate message is harmless because a stage can only be claimed from ``queued``.
"""

from __future__ import annotations

import logging

from af_common.db import Database
from af_common.jsonlog import log_context
from af_common.settings import Settings
from af_pipeline.events import emit, lock_run

log = logging.getLogger("af.watchdog")

HANG_GRACE_SECONDS = 120.0  # the worker stops an overdue stage itself; the watchdog is the last resort

_DEAD = ("s.status='running' and (s.heartbeat_at < now() - make_interval(secs => %(hb)s)"
         " or s.attempt_started_at < now() - make_interval(secs => %(hang)s))")
_LOST = """s.status='queued'
  and s.queued_at < now() - make_interval(secs => %(queued)s * power(2, least(s.requeues, 6)))
  and (exists (select 1 from perception.stage_run o where o.queue = s.queue and o.id <> s.id
                and o.queued_at > s.queued_at and o.attempt_started_at > s.queued_at)
       or not exists (select 1 from perception.stage_run o where o.queue = s.queue and o.status = 'running'))"""
_ACTIVE = " and exists (select 1 from perception.run r where r.id = s.run_id" \
          " and r.status in ('pending','running','waiting_for_input'))"


def sweep(db: Database, settings: Settings) -> dict[str, int]:
    out = {"requeued_running": 0, "failed": 0, "requeued_queued": 0}
    args = {"hb": settings.heartbeat_timeout_seconds, "queued": settings.queued_timeout_seconds,
            "hang": settings.stage_timeout_seconds + HANG_GRACE_SECONDS + settings.heartbeat_timeout_seconds,
            "max": settings.stage_max_attempts, "base": settings.stage_retry_base_seconds}
    # lost messages first: a stage returned from a dead worker below says nothing about the queue
    for sr in _candidates(db, _LOST, args):
        out["requeued_queued"] += _return_queued(db, sr, args)
    for sr in _candidates(db, _DEAD, args):
        status = _return_running(db, sr, args)
        if status:
            out["failed" if status == "failed" else "requeued_running"] += 1
    return out


def _candidates(db: Database, cond: str, args: dict) -> list[dict]:
    with db.tx() as conn:
        return conn.execute(f"select s.id, s.run_id, s.stage from perception.stage_run s where {cond}{_ACTIVE}"
                            " order by s.queued_at", args).fetchall()


def _return_running(db: Database, sr: dict, args: dict) -> str | None:
    with db.tx() as conn, log_context(run_id=sr["run_id"], stage=sr["stage"]):
        lock_run(conn, sr["run_id"])
        r = conn.execute(
            "update perception.stage_run s set failures=failures+1, worker_id=null,"
            " status = case when failures+1 >= %(max)s then 'failed' else 'pending' end,"
            " finished_at = case when failures+1 >= %(max)s then now() else null end,"
            " retry_at = now() + make_interval(secs => %(base)s * power(4, failures)),"
            " error = case when heartbeat_at < now() - make_interval(secs => %(hb)s)"
            "  then jsonb_build_object('type','WorkerLost','message','the worker stopped sending heartbeats (killed,"
            " out of memory or lost its database connection)')"
            "  else jsonb_build_object('type','StageTimeout','message','the stage did not stop at its time limit') end"
            f" where s.id=%(id)s and {_DEAD} returning status, attempt, failures, error",
            {**args, "id": sr["id"]}).fetchone()
        if r is None:  # finished or taken over while we were looking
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
        log.warning("no worker took the stage from the queue; sending the message again (is a worker for this queue"
                    " running?)", extra={"queue": r["queue"], "times": r["requeues"]})
        return 1
