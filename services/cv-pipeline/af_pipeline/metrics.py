"""Prometheus metrics of the scheduler process (queue depth by stage status, watchdog activity) and its health.

Both are served by a thread that keeps answering whatever happens to the loop, so ``/metrics`` says nothing about it.
``/healthz`` asks the loop itself.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

from af_common.db import Database, one

STAGES_BY_STATUS = Gauge("af_stage_runs", "Stage runs of active and recent runs", ["stage", "status"])
RUNS_BY_STATUS = Gauge("af_runs", "Runs by status", ["status"])
OUTBOX = Gauge("af_outbox_items", "Deleted matches whose files are not removed yet", ["status"])
WATCHDOG = Counter("af_watchdog_total", "Watchdog actions", ["action"])
# "loop" because there are two: jobs of the one that removes files say nothing about the one that moves the runs
TICKS = Counter("af_scheduler_ticks_total", "Jobs done by the loops of the scheduler", ["loop", "outcome"])
JOB_FAILURES = Gauge("af_scheduler_job_failures", "Failures in a row of a job of the scheduler loop, 0 = it works",
                     ["task"])  # not "job": Prometheus writes a label of that name itself
QUEUED = Counter("af_stages_enqueued_total", "Stage messages sent to the broker")
OLDEST_RUN = Gauge("af_oldest_active_run_seconds", "Age of the oldest run that is pending or running, 0 without one")
OLDEST_CHECK = Gauge("af_oldest_unchecked_video_seconds", "How long the oldest video has been waiting for its check")
# the series exist from the start: a counter that appears with its first event looks to increase() as if nothing happened
for _action in ("requeued_running", "requeued_queued", "failed"):
    WATCHDOG.labels(_action)
for _loop in ("main", "files"):
    for _outcome in ("ok", "error"):
        TICKS.labels(_loop, _outcome)


Health = Callable[[], tuple[bool, Mapping[str, Any]]]


def make_server(port: int, health: Health, host: str = "0.0.0.0") -> ThreadingHTTPServer:  # noqa: S104 - inside compose
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.partition("?")[0]
            if path == "/metrics":
                self._send(200, CONTENT_TYPE_LATEST, generate_latest())
            elif path == "/healthz":
                ok, details = health()
                self._send(200 if ok else 503, "application/json", json.dumps({"ok": ok, **details}).encode())
            else:
                self._send(404, "text/plain", b"not found")

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass  # a line every 15 s from the healthcheck is noise

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, name="metrics", daemon=True).start()
    return server


def start(port: int, health: Health) -> None:
    if port:
        make_server(port, health)


def refresh_gauges(db: Database) -> None:
    """Counts come from Postgres, which is the source of truth, so they survive scheduler restarts."""
    with db.tx() as conn:
        stages = conn.execute(
            "select s.stage, s.status, count(*) as n from perception.stage_run s join perception.run r on r.id = s.run_id"
            " where r.status in ('pending','running','waiting_for_input') or r.finished_at > now() - interval '1 day'"
            " group by 1, 2").fetchall()
        runs = conn.execute("select status, count(*) as n from perception.run group by 1").fetchall()
        oldest = one(conn.execute("select coalesce(extract(epoch from now() - min(created_at)), 0)::float8 as age"
                                  " from perception.run where status in ('pending','running')"))["age"]
        unchecked = one(conn.execute("select coalesce(extract(epoch from now() - min(uploaded_at)), 0)::float8 as age"
                                     " from core.video_asset where status = 'validating'"))["age"]
        outbox = {r["status"]: r["n"] for r in conn.execute(
            "select status, count(*) as n from core.deletion_outbox where status <> 'done' group by 1")}
    STAGES_BY_STATUS.clear()
    for r in stages:
        STAGES_BY_STATUS.labels(r["stage"], r["status"]).set(r["n"])
    RUNS_BY_STATUS.clear()
    for r in runs:
        RUNS_BY_STATUS.labels(r["status"]).set(r["n"])
    OLDEST_RUN.set(oldest)
    OLDEST_CHECK.set(unchecked)
    for status in ("pending", "failed"):
        OUTBOX.labels(status).set(outbox.get(status, 0))
