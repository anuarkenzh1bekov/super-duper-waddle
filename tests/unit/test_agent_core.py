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
    res = {"abc": {"rate": 0.667, "n": 12, "nested": {"x": [7, 8]}}}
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
