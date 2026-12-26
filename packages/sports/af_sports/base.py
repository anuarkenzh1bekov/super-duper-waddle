"""Sport plugin contract (minimal scaffold version).

The plugin describes a sport: the playing area, event types and their attributes, metrics, and zones. Event
detectors and tactics arrive together with real models. Until then the pipeline uses the manifest to
fill the DB reference tables, and mock stages generate events from this dictionary.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EventTypeDef:
    code: str
    participant_roles: tuple[str, ...] = ()
    attrs_schema: dict[str, Any] = field(default_factory=dict)
    kind: str = "point"  # point | interval

    def attr_errors(self, attrs: Mapping[str, Any]) -> list[str]:
        """Names of the attributes that are unknown or have a wrong value."""
        return [k for k, v in attrs.items() if not _attr_ok(self.attrs_schema.get(k), v)]


def _attr_ok(spec: Mapping[str, Any] | None, v: Any) -> bool:
    if spec is None:
        return False
    if spec["type"] == "bool":
        return isinstance(v, bool)
    if spec["type"] == "enum":
        return v in spec["values"]
    if spec["type"] == "int":
        return (isinstance(v, int) and not isinstance(v, bool)
                and spec.get("min", -(2**31)) <= v <= spec.get("max", 2**31 - 1))
    raise ValueError(f"unknown attribute type {spec['type']!r}")


@dataclass(frozen=True)
class EventShare:
    """Formula "percent of events of a type that satisfy a condition": an outcome or a true attribute."""

    type_code: str
    outcome: str | None = None
    attr: str | None = None

    def holds(self, event: Mapping[str, Any]) -> bool:
        if self.outcome is not None:
            return event["outcome"] == self.outcome
        return bool((event["attrs"] or {}).get(self.attr))


@dataclass(frozen=True)
class MetricDef:
    name: str
    unit: str = ""
    scopes: tuple[str, ...] = ("match",)
    min_effect: float | None = None  # practically significant difference (for the agent verdict)
    description_code: str | None = None
    share: EventShare | None = None  # set for metrics computed from events alone


@dataclass(frozen=True)
class ZoneDef:
    """Zone as fractions of the playing area in the "team attacks right" frame (x: 0 own goal line to 1 opponent's goal line)."""

    code: str
    x: tuple[float, float]
    y: tuple[float, float]
    relative_to_attack: bool = True

    def polygon(self) -> dict[str, Any]:
        return {"type": "rect", "x": list(self.x), "y": list(self.y)}


@dataclass(frozen=True)
class SportManifest:
    code: str
    version: str
    pitch_length_cm: int
    pitch_width_cm: int
    n_periods: int
    period_kind: str  # half | set
    event_types: tuple[EventTypeDef, ...]
    metrics: tuple[MetricDef, ...]
    zones: tuple[ZoneDef, ...] = ()

    def event_type(self, code: str) -> EventTypeDef:
        for e in self.event_types:
            if e.code == code:
                return e
        raise KeyError(code)
