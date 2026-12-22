import json

from af_agent.planner import Agent
from tests.unit.test_agent_tools import make, spec


class FakeLLM:
    """Returns queued replies; records every prompt so tests can inspect what the model saw."""

    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def complete(self, system, user):
        self.prompts.append((system, user))
        return self.replies.pop(0)


def plan_json(**kw):
    base = {"kind": "hypothesis", "assumptions": [{"code": "window_ms", "value": 5000}],
            "group": spec("A").model_dump(), "baseline": spec("B").model_dump()}
    return json.dumps(base | kw)


def rid_of(llm_prompt):
    return next(iter(json.loads(llm_prompt)["results"]))


def test_happy_path_llm_text_with_placeholders():
    llm = FakeLLM(plan_json(), "PLACEHOLDER")
    agent = Agent(llm)
    # first pass only to learn the deterministic result id, then the real run
    probe = agent.ask("Do we concede shots after losing the ball?", make())
    rid = next(r for r in probe.results if probe.results[r]["tool"] == "compare_cohorts")
    llm2 = FakeLLM(plan_json(), f"Yes, the group rate is {{{{{rid}:$.data.group.rate}}}}.")
    ans = Agent(llm2).ask("Do we concede shots after losing the ball?", make())
    assert ans.status == "answered" and ans.text_source == "llm"
    assert ans.text.startswith("Verdict: confirmed (reason: effect_above_threshold); group 75.0%")
    assert ans.text.endswith("Yes, the group rate is 75.0%.") and ans.llm_calls == 2
    assert (ans.verdict, ans.reason) == ("confirmed", "effect_above_threshold")
    assert ans.assumptions == [{"code": "window_ms", "value": 5000}]


def test_invented_number_falls_back_to_template_after_retry():
    llm = FakeLLM(plan_json(), "About 80 percent of the time.", "Roughly 3 of 4.")
    ans = Agent(llm).ask("question", make())
    assert ans.text_source == "template" and ans.llm_calls == 3
    assert ans.text.startswith("Verdict: confirmed (reason: effect_above_threshold)")
    assert ans.verdict == "confirmed"


def test_verdict_comes_from_code_not_from_the_llm():
    # the LLM tries to smuggle a verdict inside the plan; the schema ignores unknown fields
    ans = Agent(FakeLLM(plan_json(verdict="not_confirmed"), "ok")).ask("q", make())
    assert ans.verdict == "confirmed"


def test_invalid_plan_gets_one_repair_attempt_with_the_error():
    llm = FakeLLM("not json", plan_json(), "Done.")
    ans = Agent(llm).ask("q", make())
    assert ans.status == "answered" and "previous_error" in llm.prompts[1][1]


def test_plan_invalid_twice_is_a_structured_error():
    ans = Agent(FakeLLM("nope", "still nope")).ask("q", make())
    assert ans.status == "error" and ans.error["code"] == "plan_invalid"


def test_unsupported_question_is_reported_without_running_tools():
    ans = Agent(FakeLLM(json.dumps({"kind": "unsupported", "unsupported_reason": "needs_player_names"}))
                ).ask("How did Messi play?", make())
    assert (ans.status, ans.reason, ans.results) == ("unsupported", "needs_player_names", {})


def test_bad_tool_arguments_and_unknown_event_types_become_errors():
    bad = plan_json(group=spec("A").model_copy(update={"trigger": {"types": ["goal"]}}).model_dump())
    ans = Agent(FakeLLM(bad)).ask("q", make())
    assert ans.status == "error" and ans.error["code"] == "unknown_event_type"
    steps = json.dumps({"kind": "descriptive", "steps": [{"tool": "drop_tables", "args": {}}]})
    assert Agent(FakeLLM(steps)).ask("q", make()).error["code"] == "unknown_tool"
    steps = json.dumps({"kind": "descriptive", "steps": [{"tool": "aggregate", "args": {"bogus": 1}}]})
    assert Agent(FakeLLM(steps)).ask("q", make()).error["code"] == "bad_step_args"


def test_descriptive_plan_runs_steps_and_comparison_needs_both_groups():
    steps = json.dumps({"kind": "descriptive", "steps": [
        {"tool": "aggregate", "args": {"flt": {"types": ["shot"]}, "group_by": "team_side"}}]})
    ans = Agent(FakeLLM(steps, "Done.")).ask("How many shots per team?", make())
    assert ans.status == "answered" and ans.verdict is None
    assert any(r["tool"] == "aggregate" for r in ans.results.values())
    half = json.dumps({"kind": "comparison", "group": spec("A").model_dump()})
    assert Agent(FakeLLM(half)).ask("q", make()).error["code"] == "plan_missing_comparison"
    assert Agent(FakeLLM(json.dumps({"kind": "episodes"}))).ask("q", make()).error["code"] == "plan_without_steps"


def test_question_length_is_limited_and_the_model_never_sees_raw_results_numbers():
    llm = FakeLLM(plan_json(), "Done.")
    assert Agent(FakeLLM()).ask("x" * 501, make()).error["code"] == "bad_question_length"
    Agent(llm).ask("q", make())
    text_prompt = llm.prompts[1][1]
    assert "\"rate\"" not in text_prompt and "0.75" not in text_prompt  # only paths are shown, not values


def test_llm_text_that_states_a_verdict_is_rejected():
    llm = FakeLLM(plan_json(), "The hypothesis is not confirmed.", "Looks inconclusive to me.")
    ans = Agent(llm).ask("q", make())
    assert ans.text_source == "template" and ans.verdict == "confirmed"
    assert "inconclusive" not in ans.text
