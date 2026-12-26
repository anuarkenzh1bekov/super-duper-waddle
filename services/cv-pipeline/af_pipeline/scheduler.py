"""Scheduler process: dispatcher, watchdog and housekeeping in one loop.

Every job runs on its own: an error in one is logged with its name and does not stop the others. A job that keeps
failing is tried less and less often (up to once a minute), so an outage does not flood the log.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from af_pipeline import metrics
from af_pipeline.derived import refresh_metrics
from af_pipeline.dispatcher import Dispatcher
from af_pipeline.outbox import process_outbox
from af_pipeline.runtime import Runtime
from af_pipeline.validate import stuck_validation_ids
from af_pipeline.watchdog import sweep

log = logging.getLogger("af.scheduler")

MAX_PAUSE_SECONDS = 60.0
REVALIDATE_SECONDS = 300.0


@dataclass
class Job:
    name: str
    every: float
    fn: Callable[[], object]
    due: float = float("-inf")
    failures: int = 0


class Loop:
    def __init__(self, jobs: list[Job], clock: Callable[[], float] = time.monotonic) -> None:
        self.jobs, self.clock = jobs, clock

    def step(self) -> None:
        for job in self.jobs:
            now = self.clock()
            if now < job.due:
                continue
            try:
                job.fn()
            except Exception:  # noqa: BLE001 - the loop must survive any failure of a single job
                job.failures += 1
                pause = max(job.every, min(job.every * 2 ** min(job.failures, 10), MAX_PAUSE_SECONDS))
                job.due = now + pause
                metrics.TICKS.labels("error").inc()
                log.exception("scheduler job '%s' failed %d time(s) in a row, next try in %g s",
                              job.name, job.failures, pause)
                continue
            if job.failures:
                log.info("scheduler job '%s' works again", job.name, extra={"failures": job.failures})
            job.failures, job.due = 0, now + job.every
            metrics.TICKS.labels("ok").inc()


def build_jobs(rt: Runtime, enqueue_stage: Callable[[str, str], None], enqueue_validation: Callable[[str], None],
               interval: float = 2.0) -> list[Job]:
    disp = Dispatcher(rt.db, rt.store, rt.settings, rt.impls, enqueue_stage)
    sent_at: dict[str, float] = {}  # asset id -> when its validation task was last sent again

    def dispatch() -> None:
        metrics.QUEUED.inc(disp.tick())

    def watchdog() -> None:
        for action, n in sweep(rt.db, rt.settings).items():
            if n:
                metrics.WATCHDOG.labels(action).inc(n)

    def validations() -> None:
        # Validation (ffprobe on an untrusted file) runs in a cpu worker, never in this loop:
        # a slow file must not stall the dispatcher and the watchdog.
        now, stuck = time.monotonic(), stuck_validation_ids(rt.db)
        for aid in stuck:
            if now - sent_at.get(aid, float("-inf")) > REVALIDATE_SECONDS:
                enqueue_validation(aid)
                sent_at[aid] = now
                log.warning("the video has been waiting for validation too long, the task is sent again",
                            extra={"asset_id": aid})
        for aid in set(sent_at) - set(stuck):
            del sent_at[aid]

    def cleanup() -> None:
        with rt.db.tx() as conn:
            removed = conn.execute("select core.cleanup_expired() as r").fetchone()["r"]
        if any(removed.values()):
            log.info("expired rows removed", extra=removed)

    return [
        Job("dispatch runs", interval, dispatch),
        Job("recalculate metrics after corrections", interval, lambda: refresh_metrics(rt.db)),
        Job("watchdog", 10, watchdog),
        Job("queue gauges", 10, lambda: metrics.refresh_gauges(rt.db)),
        Job("remove files of deleted matches", 10, lambda: process_outbox(rt.db, rt.stores_for_cleanup())),
        Job("resend lost validations", 10, validations),
        Job("remove expired rows", 3600, cleanup),
    ]


def main(interval: float = 2.0, stop: threading.Event | None = None) -> None:
    from af_pipeline.celery_app import enqueue_stage, enqueue_validation, runtime

    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
    rt = runtime()
    metrics.start(rt.settings.pipeline_metrics_port)
    loop = Loop(build_jobs(rt, enqueue_stage, enqueue_validation, interval))
    log.info("scheduler started", extra={"jobs": [j.name for j in loop.jobs]})
    while not stop.is_set():
        loop.step()
        stop.wait(interval)
    log.info("scheduler stopped")


if __name__ == "__main__":
    main()
