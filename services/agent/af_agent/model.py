"""Typed building blocks shared by all agent tools (filters, predicates, errors, results)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

Side = Literal["A", "B"]


class EventFilter(BaseModel):
    """Which events a tool looks at. Every field is validated against the sport's vocabulary."""

    types: list[str] | None = None
    team_side: Side | None = None
    period_no: int | None = None
    t_from_ms: int | None = None
    t_to_ms: int | None = None
    outcome: Literal["success", "fail"] | None = None
    min_confidence: float | None = Field(default=None, ge=0, le=1)
    zone: str | None = None
    attrs: dict[str, str | int | bool] | None = None


class Predicate(BaseModel):
    """What should happen after a trigger event."""

    type_code: str
    within_ms: int = Field(gt=0, le=120_000)
    team: Literal["same", "opponent", "any"] = "same"
    outcome: Literal["success", "fail"] | None = None
    occurs: bool = True  # False asks for "did NOT happen within the window"


class FollowedBySpec(BaseModel):
    trigger: EventFilter
    predicate: Predicate
    dedupe_ms: int = Field(default=0, ge=0, le=60_000)


class ToolError(Exception):
    """Structured error the planner can act on (code + params + optional hints)."""

    def __init__(self, code: str, params: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code, self.params = code, params or {}

    def as_dict(self) -> dict[str, Any]:
        return {"error": self.code, "params": self.params}


@dataclass(frozen=True)
class Event:
    ref: str
    type_code: str
    t_ms: int
    team_side: str | None
    period_no: int | None = None
    outcome: str | None = None
    confidence: float = 1.0
    x_att_cm: int | None = None
    y_att_cm: int | None = None
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Period:
    period_no: int
    t_start_ms: int
    t_end_ms: int


class DataBackend(Protocol):
    """Read-only view of one match scope. The Postgres implementation wraps the read.* views."""

    sport: str
    pitch_length_cm: int
    pitch_width_cm: int

    def events(self) -> list[Event]: ...
    def periods(self) -> list[Period]: ...
    def event_types(self) -> list[str]: ...
    def metrics(self, name: str, scope: str | None, team_side: str | None) -> list[dict[str, Any]]: ...
    def team_state(self, team_side: str, t_ms: int) -> dict[str, Any] | None: ...
    def correction_version(self) -> int: ...


@dataclass
class ToolResult:
    result_id: str
    tool: str
    scope: dict[str, Any]
    data: dict[str, Any]
    n: int
    quality: dict[str, Any]
    event_refs: list[str] = field(default_factory=list)
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)
