import json
import logging

import pytest

from af_agent.llm import LLMError
from af_agent.planner import Agent
from tests.unit.test_agent_tools import make, spec


class FakeLLM:
    """Returns queued replies; records every prompt so tests can inspect what the model saw."""

    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def complete(self, system, user, timeout_s=None):
        self.prompts.append((system, user))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def plan_json(**kw):
    base = {"kind": "hypothesis", "assumptions": [{"code": "window_ms", "value": 5000}],
            "group": spec("A").model_dump(), "baseline": spec("B").model_dump()}
    return json.dumps(base | kw)


def steps_json(*steps, kind="descriptive"):
    return json.dumps({"kind": kind, "steps": list(steps)})


SHOTS = {"tool": "aggregate", "flt": {"types": ["shot"]}, "group_by": "team_side"}


def main_id():
    ans = Agent(FakeLLM(plan_json(), "Done.")).ask("q", make())
    return next(r for r in ans.results if ans.results[r]["tool"] == "compare_cohorts")


def shots_id():
    ans = Agent(FakeLLM(plan_json(steps=[SHOTS]), "Done.")).ask("q", make())
    return next(r for r in ans.results if ans.results[r]["tool"] == "aggregate")


def test_happy_path_llm_text_with_placeholders():
    steps = plan_json(steps=[SHOTS])
    llm = FakeLLM(steps, f"There were {{{{{shots_id()}:$.data.rows.A}}}} shots by us.")
    ans = Agent(llm).ask("Do we concede shots after losing the ball?", make())
    assert ans.status == "answered" and ans.text_source == "llm"
    assert ans.text.startswith("Verdict: confirmed (the effect is above the threshold).")
    assert ans.text.endswith("There were 10 shots by us.") and ans.llm_calls == 2
    assert (ans.verdict, ans.reason) == ("confirmed", "effect_above_threshold")
    assert ans.assumptions == [{"code": "window_ms", "value": 5000}]


def test_without_extra_steps_no_model_call_is_made_for_the_text():
    llm = FakeLLM(plan_json())
    ans = Agent(llm).ask("q", make())
    assert ans.text_source == "template" and ans.llm_calls == 1 and len(llm.prompts) == 1


def test_facts_line_is_written_by_code_and_says_what_was_compared():
    ans = Agent(FakeLLM(plan_json(), "Done.")).ask("q", make())
    assert (
        "Group (possession_loss, our team; then shot by the other team within 5 s): 75.0% (30/40, 40 episodes)."
        in ans.text
    )
    assert (
        "Baseline (possession_loss, the opponent; then shot by the other team within 5 s): 25.0% (10/40, "
        "40 episodes)." in ans.text
    )


def test_invented_number_falls_back_to_template_after_retry(caplog):
    caplog.set_level(logging.INFO)
    llm = FakeLLM(plan_json(steps=[SHOTS]), "About 80 percent of the time.", "Roughly 3 of 4.")
    ans = Agent(llm).ask("question", make())
    assert ans.text_source == "template" and ans.llm_calls == 3 and ans.verdict == "confirmed"
    assert ans.text.startswith("Verdict: confirmed (the effect is above the threshold).")
    assert "bare_number" in llm.prompts[2][1]  # the second attempt is told what was wrong
    assert "bare_number" in caplog.text


def test_verdict_in_the_plan_is_refused_and_the_real_one_comes_from_code():
    llm = FakeLLM(plan_json(verdict="not_confirmed"), plan_json(), "ok")
    ans = Agent(llm).ask("q", make())
    assert ans.verdict == "confirmed" and "verdict" in llm.prompts[1][1]


def test_the_model_cannot_choose_the_threshold():
    ans = Agent(FakeLLM(plan_json(min_effect_pp=0), plan_json(min_effect_pp=0))).ask("q", make())
    assert ans.status == "error" and ans.error["code"] == "plan_invalid"


def test_planner_gets_the_schema_the_tools_and_whose_team_is_ours():
    llm = FakeLLM(plan_json(), "Done.")
    Agent(llm).ask("q", make())
    system, user = llm.prompts[0]
    for word in ("within_ms", "outcome_is", "to_clips", "state_at_events", "attr_min", "higher"):
        assert word in system, word
    assert json.loads(user)["data"]["our_side"] == "A"


def test_invalid_plan_gets_one_repair_attempt_with_the_error():
    llm = FakeLLM("not json", plan_json(), "Done.")
    ans = Agent(llm).ask("q", make())
    assert ans.status == "answered" and "previous_error" in llm.prompts[1][1]


def test_a_plan_that_cannot_be_computed_is_repaired_too():
    bad = plan_json(group=spec("A").model_copy(update={"trigger": {"types": ["goal"]}}).model_dump())
    llm = FakeLLM(bad, plan_json(), "Done.")
    ans = Agent(llm).ask("q", make())
    assert ans.status == "answered" and "possession_loss" in llm.prompts[1][1]  # the known types are listed
    ans = Agent(FakeLLM(bad, bad)).ask("q", make())
    assert ans.status == "error" and ans.error["code"] == "unknown_event_type"


def test_plan_invalid_twice_is_a_structured_error_and_is_logged(caplog):
    caplog.set_level(logging.INFO)
    ans = Agent(FakeLLM("nope", "still nope")).ask("a private question", make())
    assert ans.status == "error" and ans.error["code"] == "plan_invalid"
    assert "plan_invalid" in caplog.text and "a private question" not in caplog.text


def test_unsupported_question_is_reported_without_running_tools():
    ans = Agent(FakeLLM(json.dumps({"kind": "unsupported", "unsupported_reason": "needs_player_names"}))
                ).ask("How did Messi play?", make())
    assert (ans.status, ans.reason, ans.results) == ("unsupported", "needs_player_names", {})


@pytest.mark.parametrize("step", [{"tool": "drop_tables"}, {"tool": "aggregate", "bogus": 1},
                                  {"tool": "list_events", "limit": 10_000}])
def test_unknown_tools_and_arguments_are_refused(step):
    ans = Agent(FakeLLM(steps_json(step), steps_json(step))).ask("q", make())
    assert ans.status == "error" and ans.error["code"] == "plan_invalid" and ans.results == {}


def test_descriptive_plan_runs_steps_and_comparison_needs_both_groups():
    ans = Agent(FakeLLM(steps_json(SHOTS), "Done.")).ask("How many shots per team?", make())
    assert ans.status == "answered" and ans.verdict is None
    assert any(r["tool"] == "aggregate" for r in ans.results.values())
    half = json.dumps({"kind": "comparison", "group": spec("A").model_dump()})
    assert Agent(FakeLLM(half, half)).ask("q", make()).error["code"] == "plan_invalid"
    empty = json.dumps({"kind": "episodes"})
    assert Agent(FakeLLM(empty, empty)).ask("q", make()).error["code"] == "plan_invalid"


def test_a_failed_extra_step_does_not_throw_away_the_verdict():
    plan = json.loads(plan_json()) | {"steps": [{"tool": "get_metric", "name": "nope"}, SHOTS]}
    ans = Agent(FakeLLM(json.dumps(plan), "Done.")).ask("q", make())
    assert ans.status == "answered" and ans.verdict == "confirmed"
    assert ans.warnings == [{"code": "step_failed", "tool": "get_metric", "error": "unknown_metric"}]


def test_wording_model_sees_only_the_extra_steps_not_the_two_groups():
    llm = FakeLLM(plan_json(steps=[SHOTS]), "Done.")
    assert Agent(FakeLLM()).ask("x" * 501, make()).error["code"] == "bad_question_length"
    Agent(llm).ask("q", make())
    seen = json.loads(llm.prompts[1][1])["results"]
    assert list(seen) == [shots_id()] and seen[shots_id()]["tool"] == "aggregate"
    assert main_id() not in seen and "75.0%" not in llm.prompts[1][1] and "25.0%" not in llm.prompts[1][1]


def test_llm_text_that_states_a_verdict_is_rejected():
    llm = FakeLLM(plan_json(), "The hypothesis is not confirmed.", "Looks inconclusive to me.")
    ans = Agent(llm).ask("q", make())
    assert ans.text_source == "template" and ans.verdict == "confirmed"
    assert "inconclusive" not in ans.text


def test_template_of_a_descriptive_answer_shows_the_numbers():
    ans = Agent(FakeLLM(steps_json(SHOTS), "9 shots", "9 shots")).ask("How many shots per team?", make())
    assert ans.text_source == "template" and "our team: 10, the opponent: 30" in ans.text


def test_no_model_call_is_started_after_the_deadline():
    now = [0.0]

    class Slow(FakeLLM):
        def complete(self, system, user, timeout_s=None):
            now[0] += 100
            return super().complete(system, user)

    llm = Slow(plan_json(steps=[SHOTS]), "7 shots", "Done.")
    ans = Agent(llm, deadline_s=150, clock=lambda: now[0]).ask("q", make())
    assert ans.text_source == "template" and ans.verdict == "confirmed" and len(llm.prompts) == 2
    ans = Agent(Slow("not json", plan_json()), deadline_s=50, clock=lambda: now[0]).ask("q", make())
    assert ans.error == {"code": "llm_unavailable", "reason": "deadline"}


def test_reason_of_an_outage_is_reported():
    ans = Agent(FakeLLM(LLMError("rate_limited"), LLMError("rate_limited")), pause_s=0).ask("q", make())
    assert ans.error == {"code": "llm_unavailable", "reason": "rate_limited"}
