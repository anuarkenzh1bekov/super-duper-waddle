"""Sport plugin contract (minimal scaffold version).

The plugin describes a sport: the playing area, event types and their attributes, metrics, and zones. Event
detectors and tactics arrive together with real models. Until then the pipeline uses the manifest to
fill the DB reference tables, and mock stages generate events from this dictionary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EventTypeDef:
    code: str
    participant_roles: tuple[str, ...] = ()
    attrs_schema: dict[str, Any] = field(default_factory=dict)
    kind: str = "point"  # point | interval


@dataclass(frozen=True)
class MetricDef:
    name: str
    unit: str = ""
    scopes: tuple[str, ...] = ("match",)
    min_effect: float | None = None  # practically significant difference (for the agent verdict)
    description_code: str | None = None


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
