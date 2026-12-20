"""События прогона: пишутся пайплайном в ``perception.run_event``, читаются api для SSE.

Лог событий с монотонным ``id`` решает проблему потерянных сообщений: клиент получает снимок
состояния и затем все события с ``id`` больше последнего увиденного. Ничего не теряется при
переподключении, и не нужно хранить историю в Redis.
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
