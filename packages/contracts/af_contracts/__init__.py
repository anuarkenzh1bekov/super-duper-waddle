"""Shared contracts between services: stages, run events, error codes."""

from af_contracts.answers import AnswerWarning, AnswerWarningCode
from af_contracts.errors import ErrorCode, RejectCode, WarningCode
from af_contracts.limits import MAX_QUESTION_CHARS
from af_contracts.overrides import RunOverrides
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
from af_contracts.tasks import (
    QUEUE_CPU,
    QUEUE_GPU,
    TASK_RUN_STAGE,
    TASK_VALIDATE_VIDEO,
)

__all__ = [
    "MAX_QUESTION_CHARS",
    "QUEUE_CPU",
    "QUEUE_GPU",
    "TASK_RUN_STAGE",
    "TASK_VALIDATE_VIDEO",
    "AnswerWarning",
    "AnswerWarningCode",
    "ErrorCode",
    "RejectCode",
    "WarningCode",
    "RunEventKind",
    "RunOverrides",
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
