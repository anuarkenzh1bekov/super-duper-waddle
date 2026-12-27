"""In-memory backend: lets the tools be tested and developed without a database."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from af_agent.model import Event, Period


@dataclass
class MemoryBackend:
    sport: str
    events_: list[Event]
    periods_: list[Period]
    pitch_length_cm: int = 10500
    pitch_width_cm: int = 6800
    event_types_: list[str] = field(default_factory=list)
    metrics_: list[dict[str, Any]] = field(default_factory=list)
    team_state_: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    version: int = 0
    our_side: str | None = "A"
    is_synthetic: bool = False
    pending: bool = False
    allowed: bool = True

    @property
    def synthetic(self) -> bool:
        return self.is_synthetic

    def processing_allowed(self) -> bool:
        return self.allowed

    def metrics_pending(self) -> bool:
        return self.pending

    def events(self) -> list[Event]:
        return list(self.events_)

    def periods(self) -> list[Period]:
        return list(self.periods_)

    def event_types(self) -> list[str]:
        return self.event_types_ or sorted({e.type_code for e in self.events_})

    def metric_names(self) -> list[dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for m in self.metrics_:
            d = out.setdefault(m["name"], {"name": m["name"], "unit": m.get("unit"), "scopes": []})
            if m["scope"] not in d["scopes"]:
                d["scopes"].append(m["scope"])
        return list(out.values())

    def metrics(self, name: str, scope: str | None, team_side: str | None, limit: int) -> list[dict[str, Any]]:
        return [m for m in self.metrics_ if m["name"] == name and (scope is None or m["scope"] == scope)
                and (team_side is None or m.get("team_side") == team_side)][:limit]

    def team_state(self, team_side: str, t_ms: int) -> dict[str, Any] | None:
        return self.team_state_.get((team_side, (t_ms // 1000) * 1000))

    def correction_version(self) -> int:
        return self.version
