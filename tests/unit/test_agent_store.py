"""A closed question is not changed again; a model call never takes longer than the time left for the question."""

import pytest

from af_agent.llm import LLMError
from af_agent.planner import Agent, Answer
from tests.agent_fakes import MemoryStore
from tests.unit.test_agent_planner import FakeLLM, plan_json
from tests.unit.test_agent_tools import make


def test_a_closed_question_is_not_finished_again():
    store = MemoryStore()
    hid = store.create("m", "q", None)
    assert store.fail("m", hid, "agent_restarted") is True
    assert store.finish("m", hid, Answer("answered", verdict="confirmed")) is False
    assert store.rows[hid]["status"] == "failed" and "answer" not in store.rows[hid]


def test_a_finished_question_is_not_failed_again():
    store = MemoryStore()
    hid = store.create("m", "q", None)
    assert store.finish("m", hid, Answer("answered")) is True
    assert store.fail("m", hid, "internal_error") is False
    assert store.rows[hid]["status"] == "done"


def test_no_model_call_gets_more_time_than_is_left_for_the_question():
    now, asked = [0.0], []

    class Clocked(FakeLLM):
        def complete(self, system, user, timeout_s=None):
            asked.append(timeout_s)
            now[0] += 100
            return super().complete(system, user, timeout_s)

    llm = Clocked(
        plan_json(steps=[{"tool": "aggregate", "flt": {"types": ["shot"]}, "group_by": "team_side"}]),
        "7 shots",
        "Done.",
    )
    Agent(llm, deadline_s=150, clock=lambda: now[0]).ask("q", make())
    assert asked[0] == pytest.approx(150) and asked[1] == pytest.approx(50)


class Flaky(FakeLLM):
    """Fails with the given reasons first, then gives the scripted answers."""

    def __init__(self, reasons, *answers, on_failure=lambda: None):
        super().__init__(*answers)
        self.reasons, self.requests, self.on_failure = list(reasons), 0, on_failure

    def complete(self, system, user, timeout_s=None):
        self.requests += 1
        if self.reasons:
            self.on_failure()
            raise LLMError(self.reasons.pop(0))
        return super().complete(system, user, timeout_s)


@pytest.mark.parametrize("reason", ["rate_limited", "provider_error", "timeout"])
def test_a_temporary_failure_is_tried_once_more_and_counted(reason):
    llm = Flaky([reason], plan_json())
    ans = Agent(llm, pause_s=0).ask("q", make())
    assert ans.status == "answered" and llm.requests == 2 and ans.llm_calls == 2


def test_two_failures_in_a_row_end_the_question():
    llm = Flaky(["provider_error", "provider_error"], plan_json())
    ans = Agent(llm, pause_s=0).ask("q", make())
    assert ans.error == {"code": "llm_unavailable", "reason": "provider_error"} and llm.requests == 2


@pytest.mark.parametrize("reason", ["bad_key", "bad_request", "unknown_model", "refused", "not_configured"])
def test_a_permanent_failure_is_not_tried_again(reason):
    llm = Flaky([reason], plan_json())
    assert Agent(llm, pause_s=0).ask("q", make()).error["reason"] == reason and llm.requests == 1


def test_a_failure_is_not_tried_again_when_the_time_left_is_too_short():
    llm = Flaky(["provider_error"], plan_json())
    ans = Agent(llm, deadline_s=4, pause_s=0).ask("q", make())  # a try needs at least 5 s
    assert ans.error["reason"] == "provider_error" and llm.requests == 1


def test_nothing_is_sent_again_after_the_consent_was_withdrawn_during_a_failed_request():
    backend = make()
    llm = Flaky(["rate_limited"], plan_json(), on_failure=lambda: setattr(backend, "allowed", False))
    ans = Agent(llm, pause_s=0).ask("q", backend)
    assert ans.error == {"code": "consent_required"} and llm.requests == 1 and ans.llm_calls == 1
