"""Limits of the plan the model writes: codes are short snake_case words, and only comparisons have two groups."""

import json

import pytest
from pydantic import ValidationError

from af_agent.planner import Plan
from tests.unit.test_agent_tools import spec


def plan(**kw):
    return Plan.model_validate(kw | {})


HYP = {"kind": "hypothesis", "group": spec("A").model_dump(), "baseline": spec("B").model_dump()}


def test_a_long_assumption_value_is_refused():
    with pytest.raises(ValidationError):
        plan(**HYP, assumptions=[{"code": "window", "value": "x" * 61}])


def test_an_assumption_value_of_sixty_characters_is_accepted():
    assert plan(**HYP, assumptions=[{"code": "window", "value": "x" * 60}]).assumptions[0].value == "x" * 60


@pytest.mark.parametrize("code", ["Window ms", "window-ms", "Окно", "x" * 61])
def test_an_assumption_code_is_snake_case(code):
    with pytest.raises(ValidationError):
        plan(**HYP, assumptions=[{"code": code, "value": 1}])


@pytest.mark.parametrize(
    "reason", ["the question is about the weather in Almaty and the team of the coach", "Not about the match", "x" * 61]
)
def test_an_unsupported_reason_is_a_short_code(reason):
    with pytest.raises(ValidationError):
        plan(kind="unsupported", unsupported_reason=reason)


def test_an_unsupported_reason_code_is_accepted():
    assert plan(kind="unsupported", unsupported_reason="names_of_players").unsupported_reason == "names_of_players"


def test_a_descriptive_plan_must_not_carry_groups():
    with pytest.raises(ValidationError):
        plan(
            kind="descriptive",
            steps=[{"tool": "get_metric", "name": "pass_accuracy"}],
            group=HYP["group"],
            baseline=HYP["baseline"],
        )


def test_an_episodes_plan_must_not_carry_groups():
    with pytest.raises(ValidationError):
        plan(kind="episodes", steps=[{"tool": "to_clips", "flt": {"types": ["shot"]}}], group=HYP["group"])


def test_a_comparison_keeps_its_groups():
    assert plan(**HYP).group is not None
    assert json.loads(Plan.model_validate(HYP).model_dump_json())["kind"] == "hypothesis"


@pytest.mark.parametrize("limit", [0, 51])
def test_the_number_of_listed_events_is_between_one_and_fifty(limit):
    step = {"tool": "list_events", "flt": {"types": ["shot"]}, "limit": limit}
    with pytest.raises(ValidationError):
        plan(kind="descriptive", steps=[step])


@pytest.mark.parametrize("limit", [1, 50])
def test_the_number_of_listed_events_accepts_the_bounds(limit):
    step = {"tool": "list_events", "flt": {"types": ["shot"]}, "limit": limit}
    assert plan(kind="descriptive", steps=[step]).steps[0].limit == limit


@pytest.mark.parametrize("field, value", [("before_ms", 60_001), ("after_ms", -1), ("limit", 51)])
def test_the_clips_of_an_episodes_plan_are_within_their_limits(field, value):
    step = {"tool": "to_clips", "flt": {"types": ["shot"]}} | {field: value}
    with pytest.raises(ValidationError):
        plan(kind="episodes", steps=[step])
