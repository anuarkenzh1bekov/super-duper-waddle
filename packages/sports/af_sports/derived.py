"""Metrics computed from events alone. The pipeline uses it for a new run and again after corrections, so both
numbers always follow the same formula."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from af_sports.base import SportManifest


def event_metrics(sport: SportManifest, events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Percent per team for every metric that declares ``share``. A team without such events gets no row.

    ``events`` need type_code, team_side, outcome and attrs; the rows used are returned under ``events``."""
    pool = list(events)
    out: list[dict[str, Any]] = []
    for m in sport.metrics:
        if m.share is None:
            continue
        for side in ("A", "B"):
            sel = [e for e in pool if e["type_code"] == m.share.type_code and e["team_side"] == side]
            if sel:
                good = sum(m.share.holds(e) for e in sel)
                out.append({"name": m.name, "scope": "team", "team_side": side, "unit": m.unit,
                            "value": round(100 * good / len(sel), 2), "n_samples": len(sel), "events": sel})
    return out
