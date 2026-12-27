"""Typed building blocks shared by all agent tools (filters, cohorts, errors, results).

A language model writes these structures, so unknown fields are errors: a misspelled filter that is silently ignored
would give a wrong number that looks right."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

Side = Literal["A", "B"]
Outcome = Literal["success", "fail"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EventFilter(Strict):
    """Which events to take. All conditions must hold; an empty filter takes everything."""

    types: list[str] | None = Field(default=None, description="event types")
    team_side: Side | None = Field(default=None, description="the team that did it")
    period_no: int | None = None
    t_from_ms: int | None = None
    t_to_ms: int | None = None
    outcome: Outcome | None = None
    min_confidence: float | None = Field(default=None, ge=0, le=1)
    zone: str | None = Field(default=None, description="only in this zone, seen in the direction of the team's attack")
    not_in_zone: str | None = Field(default=None, description="everywhere except this zone")
    attrs: dict[str, str | int | bool] | None = Field(default=None, description="attributes equal to these values")
    attr_min: dict[str, int] | None = Field(default=None, description="whole-number attributes, not less than")
    attr_max: dict[str, int] | None = Field(default=None, description="whole-number attributes, not more than")


class Predicate(Strict):
    """What happens after the event."""

    type_code: str
    within_ms: int = Field(gt=0, le=120_000)
    team: Literal["same", "opponent", "any"] = Field(default="same", description="relative to the team of the event")
    outcome: Outcome | None = None
    occurs: bool = Field(default=True, description="false: it did NOT happen within the window")


class CohortSpec(Strict):
    """A group of events and what share of them is counted. Exactly one of ``predicate`` (what happened next) and
    ``outcome_is`` (how the event itself ended) is given."""

    trigger: EventFilter
    predicate: Predicate | None = None
    outcome_is: Outcome | None = None
    dedupe_ms: int = Field(default=0, ge=0, le=60_000, description="events of one team closer than this count once")

    @model_validator(mode="after")
    def _one_measure(self):
        if (self.predicate is None) == (self.outcome_is is None):
            raise ValueError("give exactly one of predicate and outcome_is")
        if self.outcome_is is not None and self.trigger.outcome is not None:
            raise ValueError("trigger.outcome must be empty when outcome_is is counted")
        return self


class ToolError(Exception):
    """Structured error the planner can act on (code + params + optional hints)."""

    def __init__(self, code: str, params: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code, self.params = code, params or {}

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "params": self.params}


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

    @property
    def sport(self) -> str: ...
    @property
    def pitch_length_cm(self) -> int: ...
    @property
    def pitch_width_cm(self) -> int: ...
    @property
    def our_side(self) -> str | None: ...
    @property
    def synthetic(self) -> bool: ...  # the shown data was made up by placeholder stages

    def processing_allowed(self) -> bool: ...  # read fresh every time: consent can be withdrawn at any moment
    def metrics_pending(self) -> bool: ...  # stored metrics do not include the last correction yet, read fresh
    def earlier_comparisons(self, args: dict[str, Any]) -> int: ...  # other comparisons already answered about this match
    def events(self) -> list[Event]: ...
    def periods(self) -> list[Period]: ...
    def event_types(self) -> list[str]: ...
    def metric_names(self) -> list[dict[str, Any]]: ...
    def metrics(self, name: str, scope: str | None, team_side: str | None, limit: int) -> list[dict[str, Any]]: ...
    def team_state(self, team_side: str, t_ms: int) -> dict[str, Any] | None: ...
    def correction_version(self) -> int: ...


@dataclass
class ToolResult:
    result_id: str
    tool: str
    scope: dict[str, Any]
    args: dict[str, Any]
    data: dict[str, Any]
    n: int
    quality: dict[str, Any]
    event_refs: list[str] = field(default_factory=list)
    truncated: bool = False  # more was found than is listed here
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)
