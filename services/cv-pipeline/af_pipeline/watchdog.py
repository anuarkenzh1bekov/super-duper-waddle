"""Watchdog: returns stuck stages to work.

* ``running`` with no heartbeat for longer than the timeout: the worker died. The stage goes back to ``pending`` and
  counts as a failure (otherwise a stage that kills its worker would restart forever);
  once attempts run out it becomes ``failed``. The old attempt is fenced (its ``attempt`` grows on the next claim).
* ``queued`` longer than the timeout: the message was lost (broker restart). Return to ``pending`` without
  penalty. A duplicate message is harmless because a stage can only be claimed from ``queued``.
"""

from __future__ import annotations

from af_common.db import Database
from af_common.settings import Settings
from af_pipeline.events import emit


def sweep(db: Database, settings: Settings) -> dict[str, int]:
    out = {"requeued_running": 0, "failed": 0, "requeued_queued": 0}
    with db.tx() as conn:
        rows = conn.execute(
            "update perception.stage_run set failures=failures+1, worker_id=null,"
            " status = case when failures+1 >= %s then 'failed' else 'pending' end,"
            " finished_at = case when failures+1 >= %s then now() else null end,"
            " error = jsonb_build_object('type','WorkerLost','message','heartbeat timeout')"
            " where status='running' and heartbeat_at < now() - make_interval(secs => %s)"
            " returning run_id, stage, status, attempt",
            [settings.stage_max_attempts, settings.stage_max_attempts, settings.heartbeat_timeout_seconds],
        ).fetchall()
        for r in rows:
            if r["status"] == "failed":
                out["failed"] += 1
                emit(conn, r["run_id"], "stage.failed", r["stage"], {"reason": "worker_lost"})
            else:
                out["requeued_running"] += 1
                emit(conn, r["run_id"], "stage.requeued", r["stage"], {"reason": "worker_lost"})
        rows = conn.execute(
            "update perception.stage_run set status='pending', queued_at=null"
            " where status='queued' and queued_at < now() - make_interval(secs => %s)"
            " returning run_id, stage", [settings.queued_timeout_seconds]).fetchall()
        for r in rows:
            out["requeued_queued"] += 1
            emit(conn, r["run_id"], "stage.requeued", r["stage"], {"reason": "queue_timeout"})
    return out
