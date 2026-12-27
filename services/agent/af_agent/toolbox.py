"""The agent's read-only tools. They never write and they never see anything outside the backend's scope.

Every result carries a deterministic result_id and the numbers live under ``data`` so the text
verifier can substitute them by path. Row counts are capped; a capped result says so.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from typing import Any

from af_agent.model import CohortSpec, DataBackend, Event, EventFilter, ToolError, ToolResult
from af_agent.verdict import (
    CONFIRMED,
    Arm,
    VerdictPolicy,
    add_quality_caveat,
    arm_of,
    decide_arms,
    most_comparisons,
    with_sensitivity,
)
from af_agent.verifier import result_id
from af_sports import get_sport

MAX_ROWS = 200
MAX_CALLS = 12
LOW_CONF = 0.5
OUTCOME_CLUSTER_GAP_MS = 10_000  # outcome_is has no window: triggers this close share an episode
MORE_FOUND = "more_found_than_listed"  # rows of the data are missing, not only references to events
FIELD_UNITS = {"confidence": "share", "t_ms": "ms", "x_att_cm": "cm", "y_att_cm": "cm"}
STATE_UNITS = {"centroid_x_cm": "cm", "centroid_y_cm": "cm", "def_line_cm": "cm", "width_cm": "cm", "depth_cm": "cm",
               "hull_area_cm2": "cm2"}


def _args(m: Any) -> dict[str, Any]:
    return m.model_dump(exclude_none=True)


def share_of_itself(flt: EventFilter, group_by: str | None) -> str | None:
    """Why this share would always be 100 %: the share of a group is counted among the events of the filter, so without groups,
    or with a filter that leaves only one of them, the events are divided by themselves."""
    one_group = {"team_side": flt.team_side is not None, "period_no": flt.period_no is not None,
                 "type_code": len(set(flt.types or [])) == 1, None: True}.get(group_by, False)
    return ("a share needs group_by and a filter that leaves more than one group; for the share of events that end with an"
            " outcome or are followed by something use the tool rate" if one_group else None)


class ToolBox:
    def __init__(self, backend: DataBackend, *, policy: VerdictPolicy | None = None,
                 max_calls: int = MAX_CALLS) -> None:
        self.b = backend
        self.policy = policy or VerdictPolicy()
        self.max_calls, self.calls = max_calls, 0
        self.results: dict[str, ToolResult] = {}
        self._events = sorted(backend.events(), key=lambda e: (e.t_ms, e.ref))
        self._periods = {p.period_no: p for p in backend.periods()}
        self._sport = get_sport(backend.sport)
        self._zones = {z.code: z for z in self._sport.zones}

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
        for zone in (f.zone, f.not_in_zone):
            if zone and zone not in self._zones:
                raise ToolError("unknown_zone", {"zone": zone, "known": sorted(self._zones)})
        defs = [t for t in self._sport.event_types if not f.types or t.code in f.types]
        for name, value in (f.attrs or {}).items():
            if all(t.attr_errors({name: value}) for t in defs):
                raise ToolError("unknown_attribute", {"attribute": name, "known": self._attributes()})
        for name in [*(f.attr_min or {}), *(f.attr_max or {})]:
            if not any(t.attrs_schema.get(name, {}).get("type") == "int" for t in defs):
                raise ToolError("unknown_attribute", {"attribute": name, "known": self._attributes()})

    def _validate_cohort(self, s: CohortSpec) -> None:
        self._validate(s.trigger)
        if s.predicate is not None:
            self._validate(EventFilter(types=[s.predicate.type_code]))

    def _attributes(self) -> dict[str, Any]:
        return {t.code: dict(t.attrs_schema) for t in self._sport.event_types if t.attrs_schema}

    def _in_zone(self, e: Event, zone: str) -> bool:
        if e.x_att_cm is None or e.y_att_cm is None:
            return False
        z = self._zones[zone]

        def inside(cm: int, size: int, lo: float, hi: float) -> bool:
            f = min(max(cm / size, 0.0), 1.0)  # a ball just over the line belongs to the nearest zone
            return lo <= f < hi or f == hi == 1.0  # zones that touch do not share their border

        return inside(e.x_att_cm, self.b.pitch_length_cm, *z.x) and inside(e.y_att_cm, self.b.pitch_width_cm, *z.y)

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
            if f.not_in_zone and (e.x_att_cm is None or e.y_att_cm is None or self._in_zone(e, f.not_in_zone)):
                continue
            if f.attrs and any(e.attrs.get(k) != v for k, v in f.attrs.items()):
                continue
            if f.attr_min and any(e.attrs.get(k) is None or e.attrs[k] < v for k, v in f.attr_min.items()):
                continue
            if f.attr_max and any(e.attrs.get(k) is None or e.attrs[k] > v for k, v in f.attr_max.items()):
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
                refs: list[str] | None = None, warnings: list[str] | None = None,
                rows_cut: bool = False) -> ToolResult:
        shown = refs if refs is not None else [e.ref for e in events]
        scope = {"sport": self.b.sport}
        res = ToolResult(
            result_id=result_id(tool, args, scope, self.b.correction_version()), tool=tool, scope=scope,
            args=args, data=data, n=len(events) if n is None else n, quality=self._quality(events),
            event_refs=shown[:MAX_ROWS], truncated=rows_cut or len(shown) > MAX_ROWS,
            warnings=[*(warnings or []), *([MORE_FOUND] if rows_cut else [])])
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
                "zones": sorted(self._zones), "event_types": sorted(self.b.event_types()),
                "attributes": self._attributes(), "metrics": self.b.metric_names(), "our_side": self.b.our_side}
        return self._finish("describe_data", {}, data, self._events)

    def aggregate(self, flt: EventFilter, *, op: str = "count", group_by: str | None = None,
                  field: str | None = None) -> ToolResult:
        self._spend()
        self._validate(flt)
        if op not in ("count", "share", "mean") or group_by not in (None, "type_code", "team_side", "period_no"):
            raise ToolError("bad_aggregate", {"ops": ["count", "share", "mean"],
                                              "group_by": ["type_code", "team_side", "period_no"]})
        if op == "share" and (why := share_of_itself(flt, group_by)):
            raise ToolError("bad_aggregate", {"hint": why})
        sel = self._select(flt)
        if op == "mean" and field not in FIELD_UNITS:
            raise ToolError("bad_aggregate", {"field": field, "known": sorted(FIELD_UNITS)})
        # groups without events are shown too: "0 shots" is an answer, a missing row is not
        expected = {"team_side": [flt.team_side] if flt.team_side else ["A", "B"], "type_code": flt.types or [],
                    "period_no": [flt.period_no] if flt.period_no else list(self._periods), None: ["all"]}[group_by]
        groups: dict[Any, list[Event]] = {key: [] for key in expected}
        for e in sel:
            key = getattr(e, group_by) if group_by else "all"
            groups.setdefault("unknown" if key is None else key, []).append(e)
        rows: dict[str, float | None] = {}
        for key, evs in groups.items():
            if op == "count":
                rows[str(key)] = len(evs)
            elif op == "share":
                rows[str(key)] = len(evs) / len(sel) if sel else None
            else:
                vals = [v for e in evs if (v := getattr(e, str(field))) is not None]
                rows[str(key)] = sum(vals) / len(vals) if vals else None
        args = {"flt": _args(flt), "op": op, "group_by": group_by, "field": field}
        data = {"rows": dict(sorted(rows.items())), "total": len(sel)}
        if op != "count":
            data["unit"] = "share" if op == "share" else FIELD_UNITS[str(field)]
        return self._finish("aggregate", args, data, sel)

    def _ordered(self, flt: EventFilter, order_by: str) -> list[Event]:
        self._validate(flt)
        sel = self._select(flt)
        return sorted(sel, key=lambda e: (-e.confidence, e.t_ms, e.ref)) if order_by == "confidence" else sel

    def list_events(self, flt: EventFilter, *, order_by: str = "time", limit: int = 50) -> ToolResult:
        self._spend()
        sel = self._ordered(flt, order_by)
        limit = max(1, min(limit, 50))
        rows = [{"ref": e.ref, "type": e.type_code, "t_ms": e.t_ms, "team": e.team_side,
                 "outcome": e.outcome, "confidence": e.confidence} for e in sel[:limit]]
        return self._finish("list_events", {"flt": _args(flt), "order_by": order_by, "limit": limit}, {"rows": rows}, sel,
                            refs=[e.ref for e in sel[:limit]], rows_cut=len(sel) > limit)

    def _counted(self, spec: CohortSpec, pool: list[Event] | None = None) -> dict[str, Any]:
        """Split the events of the group into counted (yes), not counted (no) and left out (censored)."""
        triggers: list[Event] = []
        last_kept: dict[str | None, int] = {}
        for e in self._select(spec.trigger, pool):
            key = e.team_side
            if spec.dedupe_ms and key in last_kept and e.t_ms - last_kept[key] < spec.dedupe_ms:
                continue
            last_kept[key] = e.t_ms
            triggers.append(e)
        if spec.predicate is None:  # then outcome_is is given, see CohortSpec
            known = [e for e in triggers if e.outcome is not None]
            return self._split(triggers, [e for e in known if e.outcome == spec.outcome_is],
                               [e for e in known if e.outcome != spec.outcome_is], [])
        pred = spec.predicate
        candidates: dict[int | None, list[Event]] = defaultdict(list)  # by period, in the order of time
        for e in pool if pool is not None else self._events:
            if e.type_code == pred.type_code and (pred.outcome is None or e.outcome == pred.outcome):
                candidates[e.period_no].append(e)
        times = {no: [e.t_ms for e in evs] for no, evs in candidates.items()}
        followed: list[Event] = []
        not_followed: list[Event] = []
        censored: list[Event] = []
        for t in triggers:
            period = self._periods.get(t.period_no) if t.period_no is not None else None
            if period is not None and t.t_ms + pred.within_ms > period.t_end_ms:
                # The window runs past the end of the period. It is left out with or without a hit: to keep the
                # hits and drop only the misses would raise the rate.
                censored.append(t)
                continue
            at = times.get(t.period_no, [])
            window = slice(bisect_right(at, t.t_ms), bisect_right(at, t.t_ms + pred.within_ms))
            hit = any(self._team_ok(pred.team, t, c) for c in candidates.get(t.period_no, [])[window])
            (followed if hit else not_followed).append(t)
        yes, no = (followed, not_followed) if pred.occurs else (not_followed, followed)
        return self._split(triggers, yes, no, censored)

    @staticmethod
    def _split(triggers: list[Event], yes: list[Event], no: list[Event], censored: list[Event]) -> dict[str, Any]:
        n = len(yes) + len(no)
        return {"triggers": triggers, "yes": yes, "no": no, "censored": censored,
                "k": len(yes), "n": n, "rate": (len(yes) / n) if n else None}

    @staticmethod
    def _team_ok(rule: str, trigger: Event, cand: Event) -> bool:
        if rule == "any":
            return True
        same = trigger.team_side == cand.team_side
        return same if rule == "same" else (not same and cand.team_side is not None)

    def rate(self, spec: CohortSpec) -> ToolResult:
        self._spend()
        self._validate_cohort(spec)
        r = self._counted(spec)
        data = {"n_triggers": len(r["triggers"]), "n_censored": len(r["censored"]), "k": r["k"], "n": r["n"],
                "rate": r["rate"]}
        return self._finish("rate", {"spec": _args(spec)}, data, r["triggers"], refs=[e.ref for e in r["yes"]])

    def _min_effect_pp(self, spec: CohortSpec) -> float:
        """The smallest difference that matters. A share that is also a metric of the sport has its own threshold."""
        for m in self._sport.metrics:
            if (spec.outcome_is and m.share and m.share.outcome and spec.trigger.types == [m.share.type_code]
                    and m.min_effect is not None):
                return m.min_effect
        return self.policy.min_effect_pp

    def _clusters(self, group: CohortSpec, baseline: CohortSpec) -> tuple[dict[str, int], set[int]]:
        """Triggers of one team and period form an episode when their windows overlap: a predicate chains them (each
        is within the window of the one before). An outcome has no window: its episode takes the triggers within
        10 s of its first trigger. Over both groups. A cluster with triggers of both groups is mixed: it is left
        out of both, because one episode would count on each side."""
        chained = group.predicate is not None
        raw = {side: self._select(s.trigger) for side, s in (("group", group), ("baseline", baseline))}
        pool = sorted(
            [(e, side) for side in raw for e in raw[side]],
            key=lambda x: (str(x[0].team_side), x[0].period_no or 0, x[0].t_ms, x[0].ref),
        )
        gap = max(OUTCOME_CLUSTER_GAP_MS if s.predicate is None else s.predicate.within_ms for s in (group, baseline))
        cluster_of: dict[str, int] = {}
        sides: dict[int, set[str]] = defaultdict(set)
        cid, key, anchor, last = -1, None, 0, 0
        for e, side in pool:
            new_episode = key != (e.team_side, e.period_no) or e.team_side is None
            if new_episode or e.t_ms - (last if chained else anchor) >= gap:
                cid, anchor, key = cid + 1, e.t_ms, (e.team_side, e.period_no)
            last = e.t_ms
            cluster_of.setdefault(e.ref, cid)
            sides[cid].add(side)
        return cluster_of, {c for c, s in sides.items() if len(s) > 1}

    def _arm(self, counted: dict[str, Any], cluster_of: dict[str, int], mixed: set[int]) -> tuple[Arm, int, int, int]:
        """Effective counts of one group from its counted triggers. Also the counts the reader sees (without the mixed
        episodes) and the number of triggers left out as mixed."""
        per: dict[int, list[int]] = defaultdict(lambda: [0, 0])
        left, yes_refs = 0, {e.ref for e in counted["yes"]}
        for e in counted["yes"] + counted["no"]:
            c = cluster_of[e.ref]
            if c in mixed:
                left += 1
                continue
            per[c][0] += 1
            per[c][1] += e.ref in yes_refs
        used_n = sum(m for m, _ in per.values())
        return arm_of([(m, y) for m, y in per.values()]), sum(y for _, y in per.values()), used_n, left

    def compare_cohorts(self, group: CohortSpec, baseline: CohortSpec) -> ToolResult:
        self._spend()
        for s in (group, baseline):
            self._validate_cohort(s)
        if any(getattr(group, f) != getattr(baseline, f) for f in ("predicate", "outcome_is", "dedupe_ms")):
            raise ToolError("measures_differ", {"hint": "predicate, outcome_is and dedupe_ms must be the same in both groups"})
        min_effect_pp = self._min_effect_pp(group)
        a, b = self._counted(group), self._counted(baseline)
        warnings = []
        if {e.ref for e in a["triggers"]} & {e.ref for e in b["triggers"]}:
            raise ToolError("groups_overlap", {"hint": "the baseline must not contain the group's events"})
        cluster_of, mixed = self._clusters(group, baseline)
        arm_a, k_a, n_a, left_a = self._arm(a, cluster_of, mixed)
        arm_b, k_b, n_b, left_b = self._arm(b, cluster_of, mixed)
        if left_a or left_b:
            warnings.append("mixed_clusters_excluded")
        v = decide_arms(arm_a, arm_b, self.policy, min_effect_pp=min_effect_pp)
        events = a["triggers"] + b["triggers"]
        arms = [(arm_a, arm_b)]
        if a["n"] >= 1 and b["n"] >= 1:
            confident = [e for e in self._events if e.confidence >= LOW_CONF]
            a2, b2 = self._counted(group, confident), self._counted(baseline, confident)
            arms.append((self._arm(a2, cluster_of, mixed)[0], self._arm(b2, cluster_of, mixed)[0]))
            v = with_sensitivity(v, decide_arms(*arms[1], self.policy, min_effect_pp=min_effect_pp))
        up_to = most_comparisons(arms) if v.label == CONFIRMED else None
        quality = self._quality(events)
        v = add_quality_caveat(v, quality["low_conf_share"], self.policy)
        if a["censored"] or b["censored"]:
            warnings.append("censored_windows_excluded")
        data = {
            "group": {"k": k_a, "n": n_a, "rate": k_a / n_a if n_a else None, "episodes": arm_a.clusters},
            "baseline": {"k": k_b, "n": n_b, "rate": k_b / n_b if n_b else None, "episodes": arm_b.clusters},
            "diff_pp": v.diff_pp,
            "ci_low_pp": v.ci_low_pp,
            "ci_high_pp": v.ci_high_pp,
            "verdict": v.label,
            "reason": v.reason,
            "caveats": list(v.caveats),
            "min_effect_pp": min_effect_pp,
            "confirmed_up_to": up_to,  # see most_comparisons
            "policy_version": v.policy_version,
        }
        args = {"group": _args(group), "baseline": _args(baseline)}
        return self._finish("compare_cohorts", args, data, events, refs=[e.ref for e in a["yes"]], warnings=warnings)

    def get_metric(self, name: str, *, scope: str | None = None, team_side: str | None = None) -> ToolResult:
        self._spend()
        # read first: a recalculation that finishes while the rows are read must not hide the warning
        pending = ["metrics_pending"] if self.b.metrics_pending() else []
        rows = self.b.metrics(name, scope, team_side, MAX_ROWS + 1)
        if not rows:
            raise ToolError("unknown_metric", {"name": name, "scope": scope, "team_side": team_side,
                                               "known": [m["name"] for m in self.b.metric_names()]})
        return self._finish(
            "get_metric",
            {"name": name, "scope": scope, "team_side": team_side},
            {"rows": rows[:MAX_ROWS]},
            [],
            n=len(rows[:MAX_ROWS]),
            rows_cut=len(rows) > MAX_ROWS,
            warnings=pending,
        )

    def state_at_events(self, flt: EventFilter, *, side: str = "own", shift_ms: int = 0,
                        field: str = "width_cm") -> ToolResult:
        self._spend()
        self._validate(flt)
        if field not in STATE_UNITS:
            raise ToolError("bad_field", {"field": field, "known": sorted(STATE_UNITS)})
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
                "min": min(vals) if vals else None, "max": max(vals) if vals else None, "unit": STATE_UNITS[field]}
        return self._finish("state_at_events", {"flt": _args(flt), "side": side, "shift_ms": shift_ms,
                                                "field": field}, data, used)

    def to_clips(self, flt: EventFilter, *, order_by: str = "time", limit: int = 20, before_ms: int = 4000,
                 after_ms: int = 6000) -> ToolResult:
        self._spend()
        found = self._ordered(flt, order_by)
        sel = found[:max(1, min(limit, 50))]
        clips = [{"event_ref": e.ref, "t_start_ms": max(0, e.t_ms - before_ms), "t_end_ms": e.t_ms + after_ms}
                 for e in sel]
        return self._finish("to_clips", {"flt": _args(flt), "order_by": order_by, "limit": limit,
                                         "before_ms": before_ms, "after_ms": after_ms}, {"clips": clips}, sel,
                            rows_cut=len(found) > len(sel))
