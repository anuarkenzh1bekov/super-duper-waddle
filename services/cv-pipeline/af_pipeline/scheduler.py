"""Scheduler process: dispatcher, watchdog and deleted-match cleanup in one loop."""

from __future__ import annotations

import logging
import signal
import time

from af_pipeline import metrics
from af_pipeline.celery_app import enqueue_stage, runtime
from af_pipeline.dispatcher import Dispatcher
from af_pipeline.outbox import process_outbox
from af_pipeline.validate import FfprobeProber, MockProber, sweep_stuck_validations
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
                prober = MockProber() if rt.settings.mock_stages else FfprobeProber(rt.s3)
                sweep_stuck_validations(rt.db, rt.settings, prober)
        except Exception:  # noqa: BLE001 - the loop must survive transient failures
            log.exception("scheduler iteration failed")
        time.sleep(interval)


if __name__ == "__main__":
    main()
