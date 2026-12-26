import math

import pytest

from af_agent import stats
from af_agent import verdict as V
from af_agent.verifier import VerifyError, render, result_id


def test_wilson_known_values():
    lo, hi = stats.wilson(5, 10)
    assert lo == pytest.approx(0.2366, abs=1e-3) and hi == pytest.approx(0.7634, abs=1e-3)
    assert stats.wilson(0, 0) == (0.0, 1.0)
    lo, hi = stats.wilson(10, 10)
    assert hi == pytest.approx(1.0) and lo > 0.7


def test_newcombe_brackets_difference_and_is_antisymmetric():
    d, lo, hi = stats.newcombe_diff(18, 20, 8, 20)
    assert d == pytest.approx(0.5) and lo < d < hi and lo > 0
    d2, lo2, hi2 = stats.newcombe_diff(8, 20, 18, 20)
    assert d2 == pytest.approx(-d) and lo2 == pytest.approx(-hi) and hi2 == pytest.approx(-lo)


def test_fisher_known_value_and_symmetry():
    # the classic "tea with milk" example: 3/4 vs 1/4, p = 0.4857
    assert stats.fisher_exact(3, 4, 1, 4) == pytest.approx(0.4857, abs=1e-3)
    assert stats.fisher_exact(3, 4, 1, 4) == pytest.approx(stats.fisher_exact(1, 4, 3, 4))
    assert stats.fisher_exact(5, 10, 5, 10) == pytest.approx(1.0)
    assert stats.fisher_exact(0, 10, 10, 10) < 1e-4


def test_bootstrap_is_reproducible_and_brackets():
    a, b = [1.0, 2, 3, 4, 5, 6], [0.0, 1, 2, 3, 4, 5]
    r1, r2 = stats.bootstrap_mean_diff(a, b), stats.bootstrap_mean_diff(a, b)
    assert r1 == r2 and r1[0] == pytest.approx(1.0) and r1[1] < 1.0 < r1[2]
    assert stats.bootstrap_mean_diff(a, b, seed=1) != r1
    with pytest.raises(ValueError):
        stats.bootstrap_mean_diff([], b)


def test_verdict_rules():
    assert V.decide_proportions(3, 4, 10, 40).reason == "few_episodes"
    assert V.decide_proportions(5, 6, 5, 6, ).reason == "wide_ci"
    c = V.decide_proportions(95, 100, 40, 100)
    assert (c.label, c.reason) == (V.CONFIRMED, "effect_above_threshold") and c.p_value < 0.001
    n = V.decide_proportions(50, 400, 52, 400)
    assert (n.label, n.reason) == (V.NOT_CONFIRMED, "effect_below_threshold")
    reverse = V.decide_proportions(20, 100, 60, 100)
    assert reverse.label == V.NOT_CONFIRMED  # a reverse effect does not confirm the hypothesis
    inc = V.decide_proportions(30, 60, 24, 60)
    assert (inc.label, inc.reason) == (V.INSUFFICIENT, "inconclusive")


def test_metric_specific_min_effect_changes_verdict():
    # an 18 pp lift clears the default 10 pp threshold but not a stricter 25 pp one
    default = V.decide_proportions(66, 100, 48, 100)
    strict = V.decide_proportions(66, 100, 48, 100, min_effect_pp=25)
    assert default.label == V.CONFIRMED
    assert (strict.label, strict.reason) == (V.INSUFFICIENT, "inconclusive")


def test_sensitivity_and_caveat():
    full = V.decide_proportions(95, 100, 40, 100)
    weak = V.decide_proportions(3, 6, 4, 6)
    assert V.with_sensitivity(full, full) is full
    s = V.with_sensitivity(full, weak)
    assert (s.label, s.reason) == (V.INSUFFICIENT, "depends_on_recognition_quality")
    assert V.add_quality_caveat(full, 0.2).caveats == ()
    assert V.add_quality_caveat(full, 0.5).caveats == ("many_low_confidence_events",)


def test_render_substitutes_and_rejects_invented_numbers():
    res = {"abc": {"rate": 0.667, "n": 12, "nested": {"x": [7, 8]}, "list": [1]}}
    assert render("Rate {{abc:$.rate}} of {{abc:$.n}} episodes, {{abc:$.nested.x[1]}}.", res) == \
        "Rate 66.7% of 12 episodes, 8."
    with pytest.raises(VerifyError) as e:
        render("About 70% of episodes", res)
    assert e.value.code == "bare_number"
    with pytest.raises(VerifyError) as e:
        render("Rate {{zzz:$.rate}}", res)
    assert e.value.code == "unknown_result"
    with pytest.raises(VerifyError) as e:
        render("Rate {{abc:$.missing}}", res)
    assert e.value.code == "path_not_found"
    with pytest.raises(VerifyError) as e:
        render("Rate {{abc:rate}}", res)
    assert e.value.code == "malformed_placeholder"


def test_result_id_is_deterministic_and_sensitive():
    a = result_id("aggregate", {"x": 1, "y": 2}, {"match": "m"}, 3)
    assert a == result_id("aggregate", {"y": 2, "x": 1}, {"match": "m"}, 3)
    assert a != result_id("aggregate", {"x": 1, "y": 2}, {"match": "m"}, 4)  # edits changed the id
    assert len(a) == 16 and math.isfinite(1)


@pytest.mark.parametrize("path, shown", [
    ("p_value", "0.034"), ("tiny.p_value", "<0.001"), ("small", "0.42"), ("mid", "12.3"), ("whole", "12"),
    ("diff_pp", "-3.5 pp"), ("share.rows.A", "42.0%"), ("m.rows[0].value", "81.5%"), ("d.rows[0].value", "9500 m"),
    ("w.mean", "40.0 m"), ("t_ms", "61:05"), ("none", "no data")])
def test_numbers_are_shown_with_their_unit_and_without_losing_meaning(path, shown):
    res = {"r": {"p_value": 0.0342, "tiny": {"p_value": 0.00001}, "small": 0.42, "mid": 12.34, "whole": 12.0,
                 "diff_pp": -3.5, "share": {"unit": "share", "rows": {"A": 0.42}},
                 "m": {"rows": [{"value": 81.5, "unit": "%"}]}, "d": {"rows": [{"value": 9500.0, "unit": "m"}]},
                 "w": {"unit": "cm", "mean": 4000}, "t_ms": 3_665_000, "none": None}}
    assert render("{{r:$." + path + "}}", res) == shown


def test_a_placeholder_must_point_to_one_value():
    with pytest.raises(VerifyError) as e:
        render("{{r:$.rows}}", {"r": {"rows": {"A": 1}}})
    assert e.value.code == "not_a_value"


@pytest.mark.parametrize("text", [
    "About twenty shots.", "It happened twice.", "Около двадцати ударов.", "Потеряли мяч трижды.", "Три удара.",
    "Примерно сорок процентов.", "Вдвое чаще.", "Жиырма соққы.", "Елу пайыз.", "Екі рет."])
def test_numbers_in_words_are_rejected_in_three_languages(text):
    with pytest.raises(VerifyError) as e:
        render(text, {}, from_model=True)
    assert e.value.code == "bare_number"


@pytest.mark.parametrize("text", [
    "The hypothesis is confirmed.", "This proves the point.", "Yes, it happens often.", "Гипотеза подтвердилась.",
    "Это доказывает, что вы правы.", "Да, так и есть.", "Данных недостаточно.", "Нет, это не так.",
    "Болжам расталды.", "Иә, солай.", "The difference is statistically significant."])
def test_a_verdict_in_the_text_is_rejected_in_three_languages(text):
    with pytest.raises(VerifyError) as e:
        render(text, {}, from_model=True)
    assert e.value.code == "verdict_in_text"


@pytest.mark.parametrize("text", [
    "In the second half we lost the ball more often in the final third.", "Во втором тайме он терял мяч чаще.",
    "Чаще всего это было на своей половине поля, в последней трети.", "Екінші таймда доп жиі жоғалды."])
def test_ordinary_words_are_not_taken_for_numbers(text):
    assert render(text, {}, from_model=True) == text


def test_numbers_of_the_wrong_team_are_rejected():
    res = {"c": {"tool": "aggregate", "args": {"group_by": "team_side"}, "data": {"rows": {"A": 5, "B": 9}}},
           "v": {"tool": "compare_cohorts", "args": {
               "group": {"trigger": {"team_side": "A"}, "outcome_is": "success", "predicate": None},
               "baseline": {"trigger": {"team_side": "B"}, "outcome_is": "success", "predicate": None}},
               "data": {"group": {"rate": 0.5}, "baseline": {"rate": 0.4}}}}
    ok = ["We shot {{c:$.data.rows.A}} times, the opponent {{c:$.data.rows.B}}.", "Team B: {{c:$.data.rows.B}} shots.",
          "Наша команда: {{c:$.data.rows.A}}. Соперник: {{c:$.data.rows.B}}.", "Rate {{v:$.data.group.rate}}."]
    bad = ["We shot {{c:$.data.rows.B}} times.", "Team B: {{c:$.data.rows.A}} shots.",
           "Соперник бил {{c:$.data.rows.A}} раз.", "Our pass accuracy is {{v:$.data.baseline.rate}}."]
    for text in ok:
        render(text, res, from_model=True, our_side="A")
    for text in bad:
        with pytest.raises(VerifyError) as e:
            render(text, res, from_model=True, our_side="A")
        assert e.value.code == "wrong_team", text
