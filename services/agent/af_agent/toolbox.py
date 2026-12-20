"""The agent's read-only tools. They never write and they never see anything outside the backend's scope.

Every result carries a deterministic result_id and the numbers live under ``data`` so the text
verifier can substitute them by path. Row counts are capped; a capped result says so.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Any

from af_agent.model import (DataBackend, Event, EventFilter, FollowedBySpec, Period, ToolError, ToolResult)
from af_agent.verdict import (VerdictPolicy, add_quality_caveat, decide_proportions, with_sensitivity)
from af_agent.verifier import result_id
from af_sports import get_sport

MAX_ROWS = 200
MAX_CALLS = 12
LOW_CONF = 0.5


class ToolBox:
    def __init__(self, backend: DataBackend, *, policy: VerdictPolicy | None = None,
                 max_calls: int = MAX_CALLS) -> None:
        self.b = backend
        self.policy = policy or VerdictPolicy()
        self.max_calls, self.calls = max_calls, 0
        self.results: dict[str, ToolResult] = {}
        self._events = sorted(backend.events(), key=lambda e: (e.t_ms, e.ref))
        self._periods = {p.period_no: p for p in backend.periods()}
        self._zones = {z.code: z for z in get_sport(backend.sport).zones}

    # ------------------------------------------------------------------ plumbing
    def _spend(self) -> None:
        if self.calls >= self.max_calls:
            raise ToolError("call_budget_exceeded", {"max_calls": self.max_calls})
        self.calls += 1

    def _validate(self, f: EventFilter) -> None:
        known = set(self.b.event_types())
        bad = [t for t in (f.types or []) if t not in known]
        if bad:
            raise ToolError("unknown_event_type", {"unknown": bad, "known": sorted(known)})
        if f.zone and f.zone not in self._zones:
            raise ToolError("unknown_zone", {"zone": f.zone, "known": sorted(self._zones)})

    def _in_zone(self, e: Event, zone: str) -> bool:
        if e.x_att_cm is None or e.y_att_cm is None:
            return False
        z = self._zones[zone]
        fx, fy = e.x_att_cm / self.b.pitch_length_cm, e.y_att_cm / self.b.pitch_width_cm
        return z.x[0] <= fx <= z.x[1] and z.y[0] <= fy <= z.y[1]

    def _select(self, f: EventFilter, pool: list[Event] | None = None) -> list[Event]:
        out = []
        for e in pool if pool is not None else self._events:
            if f.types and e.type_code not in f.types:
                continue
            if f.team_side and e.team_side != f.team_side:
                continue
            if f.period_no is not None and e.period_no != f.period_no:
                continue
            if f.t_from_ms is not None and e.t_ms < f.t_from_ms:
                continue
            if f.t_to_ms is not None and e.t_ms > f.t_to_ms:
                continue
            if f.outcome and e.outcome != f.outcome:
                continue
            if f.min_confidence is not None and e.confidence < f.min_confidence:
                continue
            if f.zone and not self._in_zone(e, f.zone):
                continue
            if f.attrs and any(e.attrs.get(k) != v for k, v in f.attrs.items()):
                continue
            out.append(e)
        return out

    @staticmethod
    def _quality(events: list[Event]) -> dict[str, Any]:
        n = len(events)
        low = sum(e.confidence < LOW_CONF for e in events)
        return {"n_low_conf": low, "low_conf_share": (low / n) if n else 0.0,
                "mean_conf": (sum(e.confidence for e in events) / n) if n else None}

    def _finish(self, tool: str, args: dict, data: dict, events: list[Event], *, n: int | None = None,
                refs: list[str] | None = None, warnings: list[str] | None = None) -> ToolResult:
        shown = refs if refs is not None else [e.ref for e in events]
        scope = {"sport": self.b.sport}
        res = ToolResult(
            result_id=result_id(tool, args, scope, self.b.correction_version()), tool=tool, scope=scope,
            data=data, n=len(events) if n is None else n, quality=self._quality(events),
            event_refs=shown[:MAX_ROWS], truncated=len(shown) > MAX_ROWS, warnings=warnings or [])
        self.results[res.result_id] = res
        return res

    # ------------------------------------------------------------------ tools
    def describe_data(self) -> ToolResult:
        self._spend()
        counts: dict[str, int] = defaultdict(int)
        for e in self._events:
            counts[e.type_code] += 1
        data = {"sport": self.b.sport, "event_counts": dict(sorted(counts.items())),
                "periods": [p.__dict__ for p in sorted(self._periods.values(), key=lambda p: p.period_no)],
                "zones": sorted(self._zones), "event_types": sorted(self.b.event_types())}
        return self._finish("describe_data", {}, data, self._events)

    def aggregate(self, flt: EventFilter, *, op: str = "count", group_by: str | None = None,
                  field: str | None = None) -> ToolResult:
        self._spend()
        self._validate(flt)
        if op not in ("count", "share", "mean") or group_by not in (None, "type_code", "team_side", "period_no"):
            raise ToolError("bad_aggregate", {"ops": ["count", "share", "mean"],
                                              "group_by": ["type_code", "team_side", "period_no"]})
        sel = self._select(flt)
        if op == "mean":
            if field not in ("confidence", "t_ms", "x_att_cm", "y_att_cm"):
                raise ToolError("bad_aggregate", {"field": field})
        groups: dict[Any, list[Event]] = defaultdict(list)
        for e in sel:
            groups[getattr(e, group_by) if group_by else "all"].append(e)
        rows = {}
        for key, evs in groups.items():
            if op == "count":
                rows[str(key)] = len(evs)
            elif op == "share":
                rows[str(key)] = len(evs) / len(sel)
            else:
                vals = [getattr(e, field) for e in evs if getattr(e, field) is not None]
                rows[str(key)] = sum(vals) / len(vals) if vals else None
        args = {"flt": flt.model_dump(), "op": op, "group_by": group_by, "field": field}
        return self._finish("aggregate", args, {"rows": dict(sorted(rows.items())), "total": len(sel)}, sel)

    def list_events(self, flt: EventFilter, limit: int = 50) -> ToolResult:
        self._spend()
        self._validate(flt)
        sel = self._select(flt)
        limit = max(1, min(limit, 50))
        rows = [{"ref": e.ref, "type": e.type_code, "t_ms": e.t_ms, "team": e.team_side,
                 "outcome": e.outcome, "confidence": e.confidence} for e in sel[:limit]]
        return self._finish("list_events", {"flt": flt.model_dump(), "limit": limit}, {"rows": rows}, sel,
                            refs=[e.ref for e in sel[:limit]])

    def _followed(self, spec: FollowedBySpec, pool: list[Event] | None = None) -> dict[str, Any]:
        pred = spec.predicate
        triggers, last_kept = [], {}
        for e in self._select(spec.trigger, pool):
            key = e.team_side
            if spec.dedupe_ms and key in last_kept and e.t_ms - last_kept[key] < spec.dedupe_ms:
                continue
            last_kept[key] = e.t_ms
            triggers.append(e)
        candidates = [e for e in (pool if pool is not None else self._events) if e.type_code == pred.type_code
                      and (pred.outcome is None or e.outcome == pred.outcome)]
        followed, not_followed, censored = [], [], []
        for t in triggers:
            period = self._periods.get(t.period_no) if t.period_no is not None else None
            hit = next((c for c in candidates if t.t_ms < c.t_ms <= t.t_ms + pred.within_ms
                        and c.period_no == t.period_no and self._team_ok(pred.team, t, c)), None)
            if hit:
                followed.append(t)
            elif period is not None and t.t_ms + pred.within_ms > period.t_end_ms:
                censored.append(t)  # the window runs past the end of the period: unknown, not a miss
            else:
                not_followed.append(t)
        yes, no = (followed, not_followed) if pred.occurs else (not_followed, followed)
        n = len(yes) + len(no)
        return {"triggers": triggers, "yes": yes, "no": no, "censored": censored,
                "k": len(yes), "n": n, "rate": (len(yes) / n) if n else None}

    @staticmethod
    def _team_ok(rule: str, trigger: Event, cand: Event) -> bool:
        if rule == "any":
            return True
        same = trigger.team_side == cand.team_side
        return same if rule == "same" else (not same and cand.team_side is not None)

    def followed_by(self, spec: FollowedBySpec) -> ToolResult:
        self._spend()
        self._validate(spec.trigger)
        if spec.predicate.type_code not in set(self.b.event_types()):
            raise ToolError("unknown_event_type", {"unknown": [spec.predicate.type_code],
                                                   "known": sorted(self.b.event_types())})
        r = self._followed(spec)
        data = {"n_triggers": len(r["triggers"]), "n_censored": len(r["censored"]), "k": r["k"], "n": r["n"],
                "rate": r["rate"]}
        return self._finish("followed_by", spec.model_dump(), data, r["triggers"], refs=[e.ref for e in r["yes"]])

    def compare_cohorts(self, group: FollowedBySpec, baseline: FollowedBySpec, *,
                        min_effect_pp: float | None = None) -> ToolResult:
        self._spend()
        for s in (group, baseline):
            self._validate(s.trigger)
        a, b = self._followed(group), self._followed(baseline)
        warnings = []
        if {e.ref for e in a["triggers"]} & {e.ref for e in b["triggers"]}:
            raise ToolError("groups_overlap", {"hint": "the baseline must not contain the group's events"})
        v = decide_proportions(a["k"], a["n"], b["k"], b["n"], self.policy, min_effect_pp=min_effect_pp)
        events = a["triggers"] + b["triggers"]
        if a["n"] >= 1 and b["n"] >= 1:
            confident = [e for e in self._events if e.confidence >= LOW_CONF]
            a2, b2 = self._followed(group, confident), self._followed(baseline, confident)
            v2 = decide_proportions(a2["k"], a2["n"], b2["k"], b2["n"], self.policy, min_effect_pp=min_effect_pp)
            v = with_sensitivity(v, v2)
        quality = self._quality(events)
        v = add_quality_caveat(v, quality["low_conf_share"], self.policy)
        if a["censored"] or b["censored"]:
            warnings.append("censored_windows_excluded")
        data = {"group": {"k": a["k"], "n": a["n"], "rate": a["rate"]},
                "baseline": {"k": b["k"], "n": b["n"], "rate": b["rate"]},
                "diff_pp": v.diff_pp, "ci_low_pp": v.ci_low_pp, "ci_high_pp": v.ci_high_pp,
                "p_value": v.p_value, "verdict": v.label, "reason": v.reason, "caveats": list(v.caveats),
                "policy_version": v.policy_version}
        args = {"group": group.model_dump(), "baseline": baseline.model_dump(), "min_effect_pp": min_effect_pp}
        return self._finish("compare_cohorts", args, data, events, refs=[e.ref for e in a["yes"]], warnings=warnings)

    def get_metric(self, name: str, *, scope: str | None = None, team_side: str | None = None) -> ToolResult:
        self._spend()
        rows = self.b.metrics(name, scope, team_side)
        if not rows:
            raise ToolError("unknown_metric", {"name": name})
        return self._finish("get_metric", {"name": name, "scope": scope, "team_side": team_side},
                            {"rows": rows[:MAX_ROWS]}, [], n=len(rows))

    def state_at_events(self, flt: EventFilter, *, side: str = "own", shift_ms: int = 0,
                        field: str = "width_cm") -> ToolResult:
        self._spend()
        self._validate(flt)
        if field not in ("centroid_x_cm", "centroid_y_cm", "def_line_cm", "width_cm", "depth_cm", "hull_area_cm2"):
            raise ToolError("bad_field", {"field": field})
        vals, used = [], []
        for e in self._select(flt):
            if e.team_side is None:
                continue
            target = e.team_side if side == "own" else ("B" if e.team_side == "A" else "A")
            row = self.b.team_state(target, max(0, e.t_ms + shift_ms))
            if row and row.get(field) is not None:
                vals.append(row[field])
                used.append(e)
        data = {"n": len(vals), "mean": (sum(vals) / len(vals)) if vals else None,
                "min": min(vals) if vals else None, "max": max(vals) if vals else None}
        return self._finish("state_at_events", {"flt": flt.model_dump(), "side": side, "shift_ms": shift_ms,
                                                "field": field}, data, used)

    def to_clips(self, refs: list[str], *, before_ms: int = 4000, after_ms: int = 6000,
                 limit: int = 20) -> ToolResult:
        self._spend()
        by_ref = {e.ref: e for e in self._events}
        unknown = [r for r in refs if r not in by_ref]
        if unknown:
            raise ToolError("unknown_event_ref", {"unknown": unknown[:10]})
        clips = []
        for r in refs[:max(1, min(limit, 50))]:
            e = by_ref[r]
            clips.append({"event_ref": r, "t_start_ms": max(0, e.t_ms - before_ms), "t_end_ms": e.t_ms + after_ms})
        return self._finish("to_clips", {"refs": refs, "before_ms": before_ms, "after_ms": after_ms, "limit": limit},
                            {"clips": clips}, [by_ref[c["event_ref"]] for c in clips])
