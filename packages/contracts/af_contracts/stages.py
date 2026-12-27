"""Pipeline stage graph: the single source of truth for dependencies and queues.

The graph is intentionally not linear: ``calibrate`` and ``detect`` start right after ``probe``,
so waiting for manual calibration blocks only dependent stages (``game_state`` and onward),
while the GPU keeps running ``detect``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Queue(StrEnum):
    CPU = "cpu"
    GPU = "gpu"


class StageStatus(StrEnum):
    PENDING = "pending"  # created, waiting for dependencies
    QUEUED = "queued"  # dispatcher sent it to the queue
    RUNNING = "running"  # worker picked it up (has a heartbeat)
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    WAITING_FOR_INPUT = "waiting_for_input"
    CANCELED = "canceled"


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING_FOR_INPUT = "waiting_for_input"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"


class Gate(StrEnum):
    """Result of a stage quality gate."""

    OK = "ok"
    WARNING = "warning"
    WAITING_FOR_INPUT = "waiting_for_input"
    FAILED = "failed"


TERMINAL_RUN_STATUSES = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELED})


@dataclass(frozen=True)
class StageDef:
    name: str
    deps: tuple[str, ...]
    queue: Queue


# Every stage that a stage reads is listed, also when another dependency already needs it: the cache key holds the outputs of
# the listed stages only, and a worker refuses to read any other one.
_DEFS = (
    StageDef("probe", (), Queue.CPU),
    StageDef("proxy", ("probe",), Queue.CPU),
    StageDef("calibrate", ("probe",), Queue.GPU),
    StageDef("detect", ("probe",), Queue.GPU),
    StageDef("track", ("probe", "detect"), Queue.CPU),
    StageDef("teams", ("track",), Queue.GPU),
    StageDef("game_state", ("probe", "calibrate", "track", "teams"), Queue.CPU),
    StageDef("events", ("probe", "teams", "game_state"), Queue.CPU),
    StageDef("metrics", ("teams", "game_state", "events"), Queue.CPU),
    StageDef("clips", ("probe", "proxy", "events", "metrics"), Queue.CPU),
    StageDef("viewer_chunks", ("probe", "teams", "game_state", "events"), Queue.CPU),
    StageDef("finalize", ("proxy", "events", "metrics", "clips", "viewer_chunks"), Queue.CPU),
)

STAGE_DEFS: dict[str, StageDef] = {d.name: d for d in _DEFS}
STAGES: tuple[str, ...] = tuple(d.name for d in _DEFS)

# Stages whose input changes cascade into recomputation (for docs and tests).
FINAL_STAGE = "finalize"


def deps_of(stage: str) -> tuple[str, ...]:
    return STAGE_DEFS[stage].deps


def queue_of(stage: str) -> Queue:
    return STAGE_DEFS[stage].queue


def downstream_of(stage: str) -> set[str]:
    """All stages transitively depending on ``stage`` (excluding itself)."""
    result: set[str] = set()
    frontier = {stage}
    while frontier:
        nxt = {d.name for d in _DEFS if frontier & set(d.deps)} - result
        result |= nxt
        frontier = nxt
    return result


def ready_stages(statuses: dict[str, str]) -> list[str]:
    """Stages in ``pending`` status whose dependencies are all ``succeeded``."""
    ready = []
    for d in _DEFS:
        if statuses.get(d.name) != StageStatus.PENDING:
            continue
        if all(statuses.get(dep) == StageStatus.SUCCEEDED for dep in d.deps):
            ready.append(d.name)
    return ready


def validate_graph() -> None:
    """Import-time check for tests: no unknown dependencies or cycles."""
    seen: set[str] = set()
    for d in _DEFS:  # _DEFS is already in topological order
        missing = [dep for dep in d.deps if dep not in seen]
        if missing:
            raise ValueError(f"stage {d.name}: dependencies {missing} defined later or unknown")
        seen.add(d.name)
