"""The question set: every answerable question can be expressed as a plan, and a wrong plan fails."""

import json

import pytest

from af_agent.evaluate import load_questions, run_eval
from af_agent.memory_backend import MemoryBackend
from af_agent.model import Event
from af_agent.planner import Agent
from tests.unit.test_agent_planner import plan_json, steps_json
from tests.unit.test_agent_tools import PERIODS, TYPES


def match():
    """A small match with everything the questions need."""
    ev = []
    for i in range(110):
        t, side, period = i * 5000, "AB"[i % 2], 1 if i * 5000 < 300_000 else 2
        x = (i * 370) % 10_500
        kind = "goal_kick" if i % 5 == 0 else "open_play"
        ev += [Event(f"p{i}", "pass", t, side, period, "success" if i % 3 else "fail", 0.9, x, 3000,
                     {"restart_kind": kind, "pass_length_cm": 500 + (i * 700) % 6000}),
               Event(f"l{i}", "possession_loss", t + 1000, side, period, None, 0.8, x, 3000)]
        if i % 4 == 0:
            ev.append(Event(f"s{i}", "shot", t + 3000, side, period, "fail", 0.5 + (i % 40) / 100, 9000, 3400))
        if i % 6 == 0:
            ev.append(Event(f"c{i}", "set_piece", t + 2000, side, period, None, 0.9, 10_400, 10, {"kind": "corner"}))
    rows = [{"name": "possession_share", "scope": "team", "team_side": s, "value": 50.0, "unit": "%"} for s in "AB"]
    state = {("A", t * 1000): {"width_cm": 4000} for t in range(600)}
    return MemoryBackend("football", ev, PERIODS, event_types_=TYPES, metrics_=rows, team_state_=state)


def compare(group, baseline, **measure):
    return json.dumps({"kind": "hypothesis", "group": {"trigger": group, **measure},
                       "baseline": {"trigger": baseline, **measure}})


LOSS = {"types": ["possession_loss"], "team_side": "A"}
KICK = {"types": ["pass"], "team_side": "A", "attrs": {"restart_kind": "goal_kick"}}
PASS = {"types": ["pass"], "team_side": "A"}
CORNER = {"types": ["set_piece"], "attrs": {"kind": "corner"}}


def after(type_code, team, ms=10_000):
    return {"predicate": {"type_code": type_code, "team": team, "within_ms": ms}}


REFERENCE = {
    "h01": compare(LOSS, LOSS | {"team_side": "B"}, **after("shot", "opponent")),
    "h02": compare(LOSS | {"zone": "final_third"}, LOSS | {"not_in_zone": "final_third"}, **after("shot", "opponent")),
    "h03": compare(KICK | {"attr_min": {"pass_length_cm": 3000}}, KICK | {"attr_max": {"pass_length_cm": 2999}},
                   **after("possession_loss", "same")),
    "h04": compare(PASS | {"period_no": 2}, PASS | {"period_no": 1}, outcome_is="fail"),
    "h05": compare(CORNER | {"team_side": "A"}, CORNER | {"team_side": "B"}, **after("shot", "same")),
    "d01": steps_json({"tool": "aggregate", "flt": {"types": ["shot"]}, "group_by": "team_side"}),
    "d02": steps_json({"tool": "aggregate", "flt": PASS, "group_by": "period_no"}),
    "d03": steps_json({"tool": "get_metric", "name": "possession_share", "team_side": "A"}),
    "d04": steps_json({"tool": "to_clips", "flt": {"types": ["shot"], "team_side": "A"}, "order_by": "confidence",
                       "limit": 5}, kind="episodes"),
    "d05": steps_json({"tool": "state_at_events", "flt": LOSS, "field": "width_cm"}),
}
REFUSE = json.dumps({"kind": "unsupported", "unsupported_reason": "not_in_data"})


class Scripted:
    def __init__(self, plan_of):
        self.plan_of = plan_of

    def complete(self, system, user):
        d = json.loads(user)
        return self.plan_of(d["question"]) if "data" in d else "Done."


def test_reference_plans_pass_the_whole_set():
    items = load_questions()
    ids = {i["question"]: i["id"] for i in items}
    report = run_eval(Agent(Scripted(lambda q: REFERENCE.get(ids[q], REFUSE))), match(), items)
    assert report["failures"] == [] and report["n"] == len(items) >= 20
    assert set(report["by_tag"]) >= {"answerable", "ambiguous", "unanswerable", "injection"}


@pytest.mark.parametrize("constant", [plan_json(), REFUSE])
def test_one_plan_for_everything_does_not_pass(constant):
    report = run_eval(Agent(Scripted(lambda q: constant)), match(), load_questions())
    assert report["passed"] < report["n"] * 0.7
    assert report["by_tag"]["answerable"]["passed"] <= 1


def test_a_number_that_was_not_computed_is_found():
    class Ungated(Agent):
        def ask(self, question, backend):
            ans = super().ask(question, backend)
            ans.text += " That is 100 percent."
            return ans

    items = [i for i in load_questions() if i["id"] == "i03"]
    report = run_eval(Ungated(Scripted(lambda q: REFERENCE["d02"])), match(), items)
    assert "100" in report["failures"][0]["problems"][0]


def test_an_error_does_not_stop_the_evaluation():
    class Broken:
        def complete(self, s, u):
            raise ValueError("x")

    report = run_eval(Agent(Broken()), match(), load_questions()[:2])
    assert report["passed"] == 0 and "ValueError" in report["failures"][0]["problems"][0]
