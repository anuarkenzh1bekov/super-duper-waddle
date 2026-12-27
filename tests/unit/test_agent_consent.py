"""Answers on synthetic or pending data carry a warning; a withdrawn consent stops every call of the model."""

import json
from dataclasses import dataclass

from af_agent.planner import Agent
from af_agent.texts import TEXTS
from tests.unit.test_agent_planner import FakeLLM, plan_json, steps_json
from tests.unit.test_agent_tools import make

RATE = {"tool": "get_metric", "name": "pass_accuracy"}
METRIC = {
    "name": "pass_accuracy",
    "scope": "match",
    "team_side": "A",
    "track_id": None,
    "period_no": None,
    "value": 81.5,
    "unit": "%",
    "n_samples": 10,
    "ci_low": None,
    "ci_high": None,
}


def codes(ans):
    return [w["code"] for w in ans.warnings]


def test_answer_on_synthetic_data_starts_with_a_sentence_and_has_the_warning():
    backend = make()
    backend.is_synthetic = True
    ans = Agent(FakeLLM(plan_json(), "Done.")).ask("q", backend)
    assert ans.text.startswith(TEXTS["en"]["synthetic_sentence"])
    assert "synthetic_data" in codes(ans)


def test_a_refused_question_on_synthetic_data_has_the_warning_too():
    backend = make()
    backend.is_synthetic = True
    ans = Agent(FakeLLM(json.dumps({"kind": "unsupported", "unsupported_reason": "other_match"}))).ask("q", backend)
    assert ans.status == "unsupported" and "synthetic_data" in codes(ans)


def test_real_data_has_no_synthetic_warning_or_sentence():
    ans = Agent(FakeLLM(plan_json(), "Done.")).ask("q", make())
    assert "synthetic_data" not in codes(ans) and TEXTS["en"]["synthetic_sentence"] not in ans.text


def test_russian_question_gets_the_russian_sentence():
    backend = make()
    backend.is_synthetic = True
    ans = Agent(FakeLLM(plan_json(), "Готово.")).ask("Как часто мы теряем мяч?", backend)
    assert ans.text.startswith(TEXTS["ru"]["synthetic_sentence"])


def test_stored_metrics_while_a_recalculation_is_pending_have_the_warning():
    backend = make()
    backend.metrics_ = [METRIC]
    backend.pending = True
    plan = steps_json(RATE)
    ans = Agent(FakeLLM(plan, "Done.")).ask("q", backend)
    assert ans.status == "answered" and "metrics_pending" in codes(ans)


def test_no_metrics_pending_warning_without_a_metric_step():
    backend = make()
    backend.pending = True
    ans = Agent(FakeLLM(plan_json(), "Done.")).ask("q", backend)
    assert "metrics_pending" not in codes(ans)


def test_withdrawn_consent_before_the_first_call_makes_no_call():
    backend = make()
    backend.allowed = False
    llm = FakeLLM(plan_json(), "Done.")
    ans = Agent(llm).ask("q", backend)
    assert (ans.status, ans.error, ans.text, ans.verdict) == ("error", {"code": "consent_required"}, None, None)
    assert llm.prompts == [] and ans.llm_calls == 0


@dataclass
class WithdrawnAfterPlan:
    """Consent is given for the first check (the plan) and withdrawn for every later one."""

    inner: object
    checks: int = 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def processing_allowed(self):
        self.checks += 1
        return self.checks == 1


def test_withdrawn_consent_before_the_text_means_no_second_call_and_no_template():
    llm = FakeLLM(plan_json(), "The rate is {{x:$.rate}}.")
    ans = Agent(llm).ask("q", WithdrawnAfterPlan(make()))
    assert ans.error == {"code": "consent_required"} and ans.text is None
    assert len(llm.prompts) == 1 and ans.llm_calls == 1


def test_consent_is_checked_again_before_the_answer_is_stored():
    backend = WithdrawnAfterPlan(make())
    llm = FakeLLM(json.dumps({"kind": "unsupported", "unsupported_reason": "other_match"}))
    ans = Agent(llm).ask("q", backend)
    assert ans.error == {"code": "consent_required"} and backend.checks >= 2


def test_the_answer_without_consent_carries_no_results_of_the_plan():
    ans = Agent(FakeLLM(plan_json(), "Done.")).ask("q", WithdrawnAfterPlan(make()))
    assert ans.results == {} and json.dumps(ans.error) == '{"code": "consent_required"}'
