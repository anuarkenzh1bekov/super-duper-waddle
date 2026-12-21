"""Scheduler process: dispatcher, watchdog and deleted-match cleanup in one loop."""

from __future__ import annotations

import logging
import signal
import time

from af_pipeline import metrics
from af_pipeline.celery_app import enqueue_stage, enqueue_validation, runtime
from af_pipeline.dispatcher import Dispatcher
from af_pipeline.outbox import process_outbox
from af_pipeline.validate import stuck_validation_ids
from af_pipeline.watchdog import sweep

log = logging.getLogger("af.scheduler")


def main(interval: float = 2.0) -> None:
    rt = runtime()
    metrics.start(rt.settings.pipeline_metrics_port)
    disp = Dispatcher(rt.db, rt.store, rt.settings, rt.impls, enqueue_stage)
    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    last_slow = 0.0
    requeued_at: dict[str, float] = {}  # asset id -> when we last re-sent its validation task
    while not stop:
        try:
            metrics.QUEUED.inc(disp.tick())
            now = time.monotonic()
            if now - last_slow > 10:  # watchdog and cleanup run less often than the dispatcher
                last_slow = now
                swept = sweep(rt.db, rt.settings)
                for action, n in swept.items():
                    if n:
                        metrics.WATCHDOG.labels(action).inc(n)
                metrics.refresh_gauges(rt.db)
                if any(swept.values()):
                    log.warning("watchdog: %s", swept)
                process_outbox(rt.db, rt.stores_for_cleanup())
                # Validation (ffprobe on an untrusted file) runs in a cpu worker, never in this loop:
                # a slow file must not stall the dispatcher and the watchdog.
                stuck = stuck_validation_ids(rt.db)
                for aid in stuck:
                    if now - requeued_at.get(aid, -1e9) > 300:
                        requeued_at[aid] = now
                        enqueue_validation(aid)
                for aid in set(requeued_at) - set(stuck):
                    del requeued_at[aid]
        except Exception:  # noqa: BLE001 - the loop must survive transient failures
            log.exception("scheduler iteration failed")
        time.sleep(interval)


if __name__ == "__main__":
    main()
