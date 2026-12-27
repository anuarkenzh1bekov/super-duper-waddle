"""Thin Celery adapter: message transport and nothing else.

State, retries and fencing live in Postgres; the watchdog recovers from lost messages.
Queues: ``cpu`` and ``gpu``; the GPU worker runs with ``-Q gpu -c 1`` (one GPU task at a time).
"""

from __future__ import annotations

import math

from celery import Celery, signals

from af_common.jsonlog import setup_logging
from af_common.settings import get_settings
from af_contracts import TASK_RUN_STAGE, TASK_VALIDATE_VIDEO
from af_pipeline.runner import StageRunner
from af_pipeline.runtime import Runtime, build_runtime
from af_pipeline.validate import FfprobeProber, MockProber, validate_asset

settings = get_settings()
app = Celery("af_pipeline", broker=settings.redis_url)
# Both are below the grace of the watchdog (HANG_GRACE_SECONDS + the heartbeat timeout): the old process is gone before the
# stage is given to another one.
SOFT_GRACE_SECONDS, HARD_GRACE_SECONDS = 60, 120

app.conf.update(
    task_default_queue="cpu",
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    broker_connection_retry_on_startup=True,
    # The order of the limits: a stage's own limit (heartbeat thread, see runner) < soft < hard < watchdog. The soft one
    # raises in the task, the hard one kills the process as a last resort, and the watchdog returns the stage to work.
    # A message of a stage carries the limits of its stage (enqueue_stage); these are for a message without them.
    task_soft_time_limit=int(settings.longest_stage_timeout) + SOFT_GRACE_SECONDS,
    task_time_limit=int(settings.longest_stage_timeout) + HARD_GRACE_SECONDS,
    # a message of a long task is not handed to a second worker while the first one is still at it
    broker_transport_options={"visibility_timeout": int(settings.longest_stage_timeout) + 600},
    worker_hijack_root_logger=False,
)


@signals.setup_logging.connect
def _logging(**_: object) -> None:
    """With a receiver here Celery does not install its own log format."""
    setup_logging()


_rt: Runtime | None = None


def runtime() -> Runtime:
    global _rt
    if _rt is None:
        setup_logging()
        _rt = build_runtime()
    return _rt


@app.task(name=TASK_RUN_STAGE)
def run_stage(stage_run_id: str) -> str:
    rt = runtime()
    return StageRunner(rt.db, rt.store, rt.settings, rt.impls).run_stage(stage_run_id)


@app.task(name=TASK_VALIDATE_VIDEO)
def validate_video(asset_id: str) -> str:
    rt = runtime()
    prober = MockProber() if rt.settings.video_probe == "mock" else FfprobeProber(rt.s3)
    return validate_asset(rt.db, rt.settings, prober, asset_id)


def enqueue_stage(stage_run_id: str, queue: str, limit_seconds: float) -> None:
    app.send_task(TASK_RUN_STAGE, args=[stage_run_id], queue=queue,
                  soft_time_limit=math.ceil(limit_seconds) + SOFT_GRACE_SECONDS,
                  time_limit=math.ceil(limit_seconds) + HARD_GRACE_SECONDS)


def enqueue_validation(asset_id: str) -> None:
    app.send_task(TASK_VALIDATE_VIDEO, args=[asset_id], queue="cpu")
