"""Prometheus metrics of the scheduler process: queue depth by stage status and watchdog activity."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, start_http_server

from af_common.db import Database

STAGES_BY_STATUS = Gauge("af_stage_runs", "Stage runs of active and recent runs", ["stage", "status"])
RUNS_BY_STATUS = Gauge("af_runs", "Runs by status", ["status"])
WATCHDOG = Counter("af_watchdog_total", "Watchdog actions", ["action"])
TICKS = Counter("af_scheduler_ticks_total", "Scheduler loop iterations", ["outcome"])
QUEUED = Counter("af_stages_enqueued_total", "Stage messages sent to the broker")


def start(port: int) -> None:
    if port:
        start_http_server(port)


def refresh_gauges(db: Database) -> None:
    """Counts come from Postgres, which is the source of truth, so they survive scheduler restarts."""
    with db.tx() as conn:
        stages = conn.execute(
            "select s.stage, s.status, count(*) as n from perception.stage_run s join perception.run r on r.id = s.run_id"
            " where r.status in ('pending','running','waiting_for_input') or r.finished_at > now() - interval '1 day'"
            " group by 1, 2").fetchall()
        runs = conn.execute("select status, count(*) as n from perception.run group by 1").fetchall()
    STAGES_BY_STATUS.clear()
    for r in stages:
        STAGES_BY_STATUS.labels(r["stage"], r["status"]).set(r["n"])
    RUNS_BY_STATUS.clear()
    for r in runs:
        RUNS_BY_STATUS.labels(r["status"]).set(r["n"])
