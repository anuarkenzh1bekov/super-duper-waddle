"""Общие контракты между сервисами: стадии, события прогона, коды ошибок."""

from af_contracts.errors import ErrorCode, RejectCode, WarningCode
from af_contracts.tasks import (
    QUEUE_CPU,
    QUEUE_GPU,
    TASK_PROCESS_OUTBOX,
    TASK_RUN_STAGE,
    TASK_VALIDATE_VIDEO,
)
from af_contracts.runevents import TERMINAL_KINDS, RunEventKind
from af_contracts.stages import (
    FINAL_STAGE,
    STAGE_DEFS,
    STAGES,
    TERMINAL_RUN_STATUSES,
    Gate,
    Queue,
    RunStatus,
    StageStatus,
    deps_of,
    downstream_of,
    queue_of,
    ready_stages,
    validate_graph,
)

__all__ = [
    "QUEUE_CPU",
    "QUEUE_GPU",
    "TASK_PROCESS_OUTBOX",
    "TASK_RUN_STAGE",
    "TASK_VALIDATE_VIDEO",
    "ErrorCode",
    "RejectCode",
    "WarningCode",
    "RunEventKind",
    "TERMINAL_KINDS",
    "FINAL_STAGE",
    "STAGE_DEFS",
    "STAGES",
    "TERMINAL_RUN_STATUSES",
    "Gate",
    "Queue",
    "RunStatus",
    "StageStatus",
    "deps_of",
    "downstream_of",
    "queue_of",
    "ready_stages",
    "validate_graph",
]
