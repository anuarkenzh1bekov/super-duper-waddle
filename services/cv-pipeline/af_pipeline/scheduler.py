"""Scheduler process: dispatcher, watchdog and housekeeping in one loop.

Every job runs on its own: an error in one is logged with its name and does not stop the others. A job that keeps
failing is tried less and less often (up to once a minute), so an outage does not flood the log.

Removing the files of a deleted match can take minutes, so it has a loop in its own thread: runs of other matches do not
wait for it. ``/healthz`` fails when the main loop has stood still for too long or the cleanup thread is gone.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from af_common.db import one
from af_pipeline import metrics
from af_pipeline.derived import refresh_metrics
from af_pipeline.dispatcher import Dispatcher
from af_pipeline.outbox import process_outbox
from af_pipeline.retention import sweep_files
from af_pipeline.runtime import Runtime
from af_pipeline.validate import stuck_validation_ids
from af_pipeline.watchdog import Watchdog

log = logging.getLogger("af.scheduler")

MAX_PAUSE_SECONDS = 60.0
REVALIDATE_SECONDS = 300.0
# Longer than the slowest single step that is still work: one storage call gives up after 3 tries of 5 + 30 s.
STALLED_SECONDS = 300.0


@dataclass
class Job:
    name: str
    every: float
    fn: Callable[[], object]
    due: float = float("-inf")
    failures: int = 0


class Loop:
    def __init__(self, jobs: list[Job], clock: Callable[[], float] = time.monotonic, name: str = "main") -> None:
        self.jobs, self.clock, self.name = jobs, clock, name
        self.beat()

    def beat(self) -> None:
        self._last_beat = self.clock()

    def idle_seconds(self) -> float:
        return self.clock() - self._last_beat

    def failing(self) -> list[str]:
        return [j.name for j in self.jobs if j.failures]

    def run(self, stop: threading.Event, interval: float) -> None:
        while not stop.is_set():
            self.step()
            stop.wait(interval)

    def step(self) -> None:
        for job in self.jobs:
            self.beat()
            now = self.clock()
            if now < job.due:
                continue
            try:
                job.fn()
            except Exception:  # the loop must survive any failure of a single job
                job.failures += 1
                pause = max(job.every, min(job.every * 2 ** min(job.failures, 10), MAX_PAUSE_SECONDS))
                job.due = now + pause
                metrics.TICKS.labels(self.name, "error").inc()
                metrics.JOB_FAILURES.labels(job.name).set(job.failures)
                log.exception("scheduler job '%s' failed %d time(s) in a row, next try in %g s",
                              job.name, job.failures, pause)
                continue
            if job.failures:
                log.info("scheduler job '%s' works again", job.name, extra={"failures": job.failures})
            job.failures, job.due = 0, now + job.every
            metrics.TICKS.labels(self.name, "ok").inc()
            metrics.JOB_FAILURES.labels(job.name).set(0)
        self.beat()


def build_jobs(rt: Runtime, enqueue_stage: Callable[[str, str, float], None], enqueue_validation: Callable[[str], None],
               interval: float = 2.0, progress: Callable[[], None] = lambda: None) -> list[Job]:
    disp = Dispatcher(rt.db, rt.store, rt.settings, rt.impls, enqueue_stage)
    dog = Watchdog(rt.db, rt.settings)
    failing_metrics: dict[Any, tuple[int, float]] = {}
    sent_at: dict[str, float] = {}  # asset id -> when its validation task was last sent again

    def dispatch() -> None:
        metrics.QUEUED.inc(disp.tick(progress))

    def watchdog() -> None:
        for action, n in dog.sweep().items():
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
            removed = one(conn.execute("select core.cleanup_expired() as r"))["r"]
        if any(removed.values()):
            log.info("expired rows removed", extra=removed)

    return [
        Job("dispatch runs", interval, dispatch),
        Job("recalculate metrics after corrections", interval, lambda: refresh_metrics(rt.db, failing_metrics)),
        Job("watchdog", 10, watchdog),
        Job("queue gauges", 10, lambda: metrics.refresh_gauges(rt.db)),
        Job("resend lost validations", 10, validations),
        Job("remove expired rows", 3600, cleanup),
    ]


def cleanup_jobs(rt: Runtime) -> list[Job]:
    return [
        Job("remove files of deleted matches", 10, lambda: process_outbox(rt.db, rt.stores_for_cleanup())),
        Job("remove files of old runs", 600, lambda: sweep_files(rt.db, rt.settings, rt.stores_for_cleanup())),
    ]


def health(loop: Loop, cleanup: threading.Thread) -> tuple[bool, dict[str, Any]]:
    """A failing job does not make the scheduler unhealthy: it is tried again, and a restart would not help it."""
    idle = loop.idle_seconds()
    ok = idle < STALLED_SECONDS and cleanup.is_alive()
    return ok, {"idle_seconds": round(idle, 1), "cleanup_alive": cleanup.is_alive(), "failing_jobs": loop.failing()}


def main(interval: float = 2.0, stop: threading.Event | None = None) -> None:
    from af_pipeline.celery_app import enqueue_stage, enqueue_validation, runtime

    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
    rt = runtime()
    files = Loop(cleanup_jobs(rt), name="files")
    # a daemon: a removal in progress does not delay the stop, its lease ends and the next process repeats it
    cleanup = threading.Thread(target=files.run, args=(stop, interval), name="cleanup", daemon=True)
    cleanup.start()
    loop = Loop([])
    loop.jobs = build_jobs(rt, enqueue_stage, enqueue_validation, interval, loop.beat)
    metrics.start(rt.settings.pipeline_metrics_port, lambda: health(loop, cleanup))
    log.info("scheduler started", extra={"jobs": [j.name for j in [*loop.jobs, *files.jobs]]})
    loop.run(stop, interval)
    cleanup.join(5)
    log.info("scheduler stopped")


if __name__ == "__main__":
    main()
