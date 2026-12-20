"""Граф стадий пайплайна: единственный источник правды о зависимостях и очередях.

Граф намеренно не линейный: ``calibrate`` и ``detect`` стартуют сразу после ``probe``,
поэтому ожидание ручной калибровки блокирует только зависимые стадии (``game_state`` и далее),
а GPU продолжает ``detect``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Queue(StrEnum):
    CPU = "cpu"
    GPU = "gpu"


class StageStatus(StrEnum):
    PENDING = "pending"  # создана, ждёт зависимости
    QUEUED = "queued"  # диспетчер отправил в очередь
    RUNNING = "running"  # воркер взял в работу (есть heartbeat)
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
    """Результат ворот качества стадии."""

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


_DEFS = (
    StageDef("probe", (), Queue.CPU),
    StageDef("proxy", ("probe",), Queue.CPU),
    StageDef("calibrate", ("probe",), Queue.GPU),
    StageDef("detect", ("probe",), Queue.GPU),
    StageDef("track", ("detect",), Queue.CPU),
    StageDef("teams", ("track",), Queue.GPU),
    StageDef("game_state", ("calibrate", "track", "teams"), Queue.CPU),
    StageDef("events", ("game_state",), Queue.CPU),
    StageDef("metrics", ("events",), Queue.CPU),
    StageDef("clips", ("metrics", "proxy"), Queue.CPU),
    StageDef("viewer_chunks", ("game_state", "events"), Queue.CPU),
    StageDef("finalize", ("clips", "viewer_chunks", "proxy"), Queue.CPU),
)

STAGE_DEFS: dict[str, StageDef] = {d.name: d for d in _DEFS}
STAGES: tuple[str, ...] = tuple(d.name for d in _DEFS)

# Стадии, чьё изменение входов тянет за собой пересчёт (для документации и тестов).
FINAL_STAGE = "finalize"


def deps_of(stage: str) -> tuple[str, ...]:
    return STAGE_DEFS[stage].deps


def queue_of(stage: str) -> Queue:
    return STAGE_DEFS[stage].queue


def downstream_of(stage: str) -> set[str]:
    """Все стадии, транзитивно зависящие от ``stage`` (без неё самой)."""
    result: set[str] = set()
    frontier = {stage}
    while frontier:
        nxt = {d.name for d in _DEFS if frontier & set(d.deps)} - result
        result |= nxt
        frontier = nxt
    return result


def ready_stages(statuses: dict[str, str]) -> list[str]:
    """Стадии в статусе ``pending``, у которых все зависимости ``succeeded``."""
    ready = []
    for d in _DEFS:
        if statuses.get(d.name) != StageStatus.PENDING:
            continue
        if all(statuses.get(dep) == StageStatus.SUCCEEDED for dep in d.deps):
            ready.append(d.name)
    return ready


def validate_graph() -> None:
    """Проверка при импорте тестами: нет неизвестных зависимостей и циклов."""
    seen: set[str] = set()
    for d in _DEFS:  # _DEFS уже в топологическом порядке
        missing = [dep for dep in d.deps if dep not in seen]
        if missing:
            raise ValueError(f"stage {d.name}: dependencies {missing} defined later or unknown")
        seen.add(d.name)
