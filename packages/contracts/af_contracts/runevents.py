"""Run events: written by the pipeline to ``perception.run_event``, read by api for SSE.

An event log with a monotonic ``id`` solves the lost-message problem: the client gets a state snapshot
and then all events with an ``id`` greater than the last one it saw. Nothing is lost on
reconnect, and no history needs to be stored in Redis.
"""

from __future__ import annotations

from enum import StrEnum


class RunEventKind(StrEnum):
    RUN_CREATED = "run.created"
    RUN_STARTED = "run.started"
    STAGE_QUEUED = "stage.queued"
    STAGE_STARTED = "stage.started"
    STAGE_PROGRESS = "stage.progress"
    STAGE_FINISHED = "stage.finished"
    STAGE_FAILED = "stage.failed"
    STAGE_RETRY = "stage.retry"
    STAGE_REQUEUED = "stage.requeued"
    RUN_WARNING = "run.warning"
    RUN_NEEDS_INPUT = "run.needs_input"
    RUN_INPUT_RECEIVED = "run.input_received"
    RUN_ACTIVATED = "run.activated"
    RUN_FINISHED = "run.finished"
    RUN_FAILED = "run.failed"
    RUN_CANCELED = "run.canceled"


TERMINAL_KINDS = frozenset(
    {RunEventKind.RUN_FINISHED, RunEventKind.RUN_FAILED, RunEventKind.RUN_CANCELED}
)
