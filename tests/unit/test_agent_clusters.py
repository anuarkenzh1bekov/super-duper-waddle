"""Triggers that share their windows are one episode: cluster estimator, verdict edges and a seeded simulation.

The simulation generates the events (triggers and the shots that may follow them) and runs the real comparison on them,
so the clustering is tested as it runs in the service, not on a copy of its formulas.
"""

import math
import random

import pytest

from af_agent import verdict as V
from af_agent.model import CohortSpec, Event, EventFilter, Period, Predicate
from af_agent.stats import newcombe_diff
from af_agent.toolbox import ToolBox
from af_agent.verdict import Arm, arm_of, decide_arms, most_comparisons
from tests.agent_fakes import MemoryBackend, decide_proportions

FOREVER = [Period(1, 0, 10**9)]


def test_singletons_have_design_effect_one():
    arm = arm_of([(1, 1)] * 30 + [(1, 0)] * 10)
    assert (arm.k, arm.n, arm.clusters) == (pytest.approx(30), pytest.approx(40), 40)


def test_bursts_shrink_the_effective_count():
    # twelve episodes of five triggers each; every episode either happens or does not
    arm = arm_of([(5, 5)] * 6 + [(5, 0)] * 6)
    assert arm.clusters == 12 and arm.n < 60 / 2
    assert arm.k == pytest.approx(arm.n / 2)


@pytest.mark.parametrize("pairs, n, k", [([(3, 0), (4, 0)], 2, 0), ([(3, 3), (4, 4)], 2, 2)])
def test_without_variation_each_cluster_counts_once(pairs, n, k):
    arm = arm_of(pairs)
    assert (arm.n, arm.k) == (n, k)


@pytest.mark.parametrize("k1, n1, k2, n2", [(30, 60, 22, 60), (12, 40, 7, 40), (45, 100, 34, 100)])
def test_an_interval_that_includes_zero_is_not_confirmed(k1, n1, k2, n2):
    assert decide_proportions(k1, n1, k2, n2).label != V.CONFIRMED


def test_a_difference_of_exactly_the_threshold_does_not_depend_on_rounding():
    # 0.6 - 0.5 is 0.09999999999999998 in floats; the rule must still see a difference of 10 points
    v = decide_proportions(600, 1000, 500, 1000)
    assert (v.label, v.reason) == (V.CONFIRMED, "effect_above_threshold")
    assert v.caveats == (V.EFFECT_MAY_BE_SMALLER,)  # the interval starts below the threshold


def test_no_caveat_when_the_whole_interval_is_above_the_threshold():
    v = decide_proportions(950, 1000, 400, 1000)
    assert v.label == V.CONFIRMED and v.caveats == ()


def test_a_changed_label_drops_the_caveats_of_the_full_run():
    full = decide_proportions(600, 1000, 500, 1000)
    weak = decide_arms(Arm(3, 6, 6), Arm(4, 6, 6))
    s = V.with_sensitivity(full, weak)
    assert (s.label, s.reason, s.caveats) == (V.INSUFFICIENT, "depends_on_recognition_quality", ())


def test_too_few_confident_episodes_have_their_own_reason():
    full = decide_proportions(600, 1000, 500, 1000)
    weak = decide_arms(Arm(1, 2, 2), Arm(1, 2, 2))
    assert V.with_sensitivity(full, weak).reason == "too_few_confident_episodes"


def test_a_block_of_failures_in_one_stretch_counts_as_one_episode():
    # 100 passes a second apart; the first 90 succeed and the last 10 fail, so the failures form one episode
    ev = [Event(f"p{i}", "pass", i * 1000, "A", 1, "success" if i < 90 else "fail", 0.9) for i in range(100)]
    ev += [Event(f"q{i}", "pass", i * 1000, "A", 2, "success" if i % 2 else "fail", 0.9) for i in range(100)]
    spec = CohortSpec(trigger=EventFilter(types=["pass"], team_side="A", period_no=1), outcome_is="success")
    base = CohortSpec(trigger=EventFilter(types=["pass"], team_side="A", period_no=2), outcome_is="success")
    d = ToolBox(MemoryBackend("football", ev, FOREVER, event_types_=["pass"])).compare_cohorts(spec, base).data
    assert d["group"]["n"] == 100 and d["group"]["episodes"] <= 10
    assert d["verdict"] != V.CONFIRMED


def test_clusters_on_both_sides_are_left_out_and_say_so():
    ev = [
        Event("a", "possession_loss", 10_000, "A", 1, None, 0.9),
        Event("b", "possession_loss", 12_000, "A", 1, None, 0.9),
        Event("s", "shot", 13_000, "B", 1, "fail", 0.9),
    ]
    spec_a = CohortSpec(
        trigger=EventFilter(types=["possession_loss"], team_side="A", t_to_ms=11_000),
        predicate=Predicate(type_code="shot", within_ms=5000, team="opponent"),
    )
    spec_b = CohortSpec(
        trigger=EventFilter(types=["possession_loss"], team_side="A", t_from_ms=11_500),
        predicate=Predicate(type_code="shot", within_ms=5000, team="opponent"),
    )
    r = ToolBox(MemoryBackend("football", ev, FOREVER, event_types_=["possession_loss", "shot"])).compare_cohorts(
        spec_a, spec_b
    )
    assert "mixed_clusters_excluded" in r.warnings
    # the single episode of the group is also the baseline's, so no side keeps an episode of its own
    assert r.data["group"]["episodes"] == 0 and r.data["baseline"]["episodes"] == 0
    assert r.data["reason"] == "few_episodes"


# ---------------------------------------------------------------- simulation


def _events(rng, team_rates, burst_sizes, within_ms):
    """Triggers of each team in bursts 3 s apart, bursts two minutes apart. Shots of each team form a Poisson
    process, so a shot can serve the triggers of one burst at once, as in a real match."""
    events, n_ev = [], 0
    for team, p in team_rates.items():
        lam = -math.log(1 - p) / within_ms  # shots per ms that give a chance p of a shot in one window
        t, end = 100_000, 100_000 + 120_000 * (len(burst_sizes) + 1)
        for size in burst_sizes:
            for j in range(size):
                events.append(Event(f"{team}t{n_ev}", "possession_loss", t + 3000 * j, team, 1, None, 0.9))
                n_ev += 1
            t += 120_000
        s = 0.0
        while p > 0:
            s += rng.expovariate(lam) if lam > 0 else end
            if s > end:
                break
            events.append(Event(f"{team}s{n_ev}", "shot", int(s), team, 1, "fail", 0.9))
            n_ev += 1
    return events


def _spec(side, within_ms):
    return CohortSpec(
        trigger=EventFilter(types=["possession_loss"], team_side=side),
        predicate=Predicate(type_code="shot", within_ms=within_ms, team="same"),
    )


def _run(seed, team_rates, burst_sizes, within_ms=15_000):
    rng = random.Random(seed)
    ev = _events(rng, team_rates, burst_sizes, within_ms)
    backend = MemoryBackend("football", ev, FOREVER, event_types_=["possession_loss", "shot"])
    return ToolBox(backend).compare_cohorts(_spec("A", within_ms), _spec("B", within_ms)).data


def _bursts(seed, sizes_spec):
    """60 triggers per team in bursts of the given size (an int) or of random size 1..7 (None)."""
    if sizes_spec is not None:
        return [sizes_spec] * (60 // sizes_spec)
    rng = random.Random(seed)
    sizes, total = [], 0
    while total < 60:
        s = min(rng.randint(1, 7), 60 - total)
        sizes.append(s)
        total += s
    return sizes


def _false_rate(sizes_spec, within_ms, runs, seed0=1000):
    hits = sum(
        _run(seed0 + i, {"A": 0.3, "B": 0.3}, _bursts(seed0 + i, sizes_spec), within_ms)["verdict"] == V.CONFIRMED
        for i in range(runs)
    )
    return hits / runs


@pytest.mark.parametrize("sizes_spec, within_ms", [(1, 15_000), (3, 15_000), (5, 15_000), (3, 30_000), (None, 15_000)])
def test_without_an_effect_false_confirmations_stay_low(sizes_spec, within_ms):
    rate = _false_rate(sizes_spec, within_ms, runs=400)
    print(f"\nnull: bursts={sizes_spec} window={within_ms} false confirmed {rate:.3f}")
    assert rate <= 0.05


def test_with_a_real_effect_the_verdict_is_confirmed_for_single_triggers():
    confirmed = old = 0
    for i in range(200):
        d = _run(5000 + i, {"A": 0.6, "B": 0.25}, [1] * 60)
        confirmed += d["verdict"] == V.CONFIRMED
        old += _old_confirmed(d)
    print(f"\npower single triggers 60% vs 25%: new rule {confirmed / 200:.3f}, old rule {old / 200:.3f}")
    assert confirmed / 200 >= 0.8


def test_the_same_seed_gives_the_same_numbers():
    assert _run(7, {"A": 0.5, "B": 0.2}, [3] * 20) == _run(7, {"A": 0.5, "B": 0.2}, [3] * 20)


def test_the_interval_is_wider_for_bursts_than_for_single_triggers():
    single = _run(9, {"A": 0.6, "B": 0.25}, [1] * 60)
    burst = _run(9, {"A": 0.6, "B": 0.25}, [5] * 12)
    assert burst["ci_high_pp"] - burst["ci_low_pp"] > single["ci_high_pp"] - single["ci_low_pp"]


def _old_confirmed(d):
    """The earlier rule: every trigger counts as an independent observation, same thresholds."""
    diff, lo, hi = (
        x * 100 for x in newcombe_diff(d["group"]["k"], d["group"]["n"], d["baseline"]["k"], d["baseline"]["n"])
    )
    return d["group"]["n"] >= 5 and d["baseline"]["n"] >= 5 and hi - lo <= 50 and lo > 0 and diff >= 10


@pytest.mark.parametrize("sizes_spec", [1, 3, 5])
def test_the_clusters_lower_the_false_confirmations_against_the_old_rule(sizes_spec):
    old = new = 0
    runs = 400
    for i in range(runs):
        d = _run(1000 + i, {"A": 0.3, "B": 0.3}, _bursts(1000 + i, sizes_spec))
        old += _old_confirmed(d)
        new += d["verdict"] == V.CONFIRMED
    print(f"\nbursts={sizes_spec}: false confirmed old rule {old / runs:.3f}, new rule {new / runs:.3f}")
    assert new <= old


# ------------------------------------------------- losses of a team, as in a real match (seeded, fixed rates)


def _match(rng, n, pa, pb, within_ms, minutes=90):
    """n losses of team A at random times. While the ball is won back (outcome success) a shot of B follows with
    chance pa, otherwise with chance pb. Attack and defence come in phases of about a minute."""
    ts = sorted(rng.uniform(0, minutes * 60_000) for _ in range(n))
    events, z, next_z = [], False, 0.0
    for i, t in enumerate(ts):
        while t > next_z:
            z = rng.random() < 0.5
            next_z += rng.expovariate(1 / 60_000)
        events.append(Event(f"l{i}", "possession_loss", int(t), "A", 1, "success" if z else "fail", 0.95))
        if rng.random() < (pa if z else pb):
            events.append(Event(f"s{i}", "shot", int(t + rng.uniform(1000, within_ms - 1)), "B", 1, "fail", 0.95))
    return events


def _loss_verdict(seed, n, pa, pb, within_ms):
    rng = random.Random(seed)
    events = _match(rng, n, pa, pb, within_ms)
    backend = MemoryBackend("football", events, FOREVER, event_types_=["possession_loss", "shot"])
    tb = ToolBox(backend)
    pred = Predicate(type_code="shot", within_ms=within_ms, team="opponent")
    won, lost = (
        CohortSpec(trigger=EventFilter(types=["possession_loss"], team_side="A", outcome=o), predicate=pred)
        for o in ("success", "fail")
    )
    return tb.compare_cohorts(won, lost).data["verdict"]


def test_losses_without_an_effect_are_rarely_confirmed():
    rate = sum(_loss_verdict(2000 + i, 130, 0.15, 0.15, 15_000) == V.CONFIRMED for i in range(400)) / 400
    print(f"\nlosses 130, 15 s, no effect: false confirmed {rate:.3f}")
    assert rate <= 0.04


def test_losses_with_a_real_effect_are_found_in_most_matches():
    rate = sum(_loss_verdict(3000 + i, 130, 0.35, 0.10, 15_000) == V.CONFIRMED for i in range(400)) / 400
    print(f"\nlosses 130, 15 s, 35% vs 10%: confirmed {rate:.3f}")
    assert rate >= 0.6


# ------------------------------------------- bursts of unequal size: 12 to 15 episodes per group


def _unequal_bursts(rng):
    """Split the 60 triggers of a team into 12 to 15 bursts of unequal size."""
    k = rng.randint(12, 15)
    cuts = sorted(rng.sample(range(1, 60), k - 1))
    return [b - a for a, b in zip([0, *cuts], [*cuts, 60], strict=True)]


def test_unequal_bursts_with_12_to_15_episodes_keep_false_confirmations_low():
    sizes = [2, 8, 3, 6, 1, 9, 4, 5, 7, 2, 6, 3, 4]  # 13 episodes, 60 triggers
    assert sum(sizes) == 60
    hits = sum(_run(4000 + i, {"A": 0.3, "B": 0.3}, sizes)["verdict"] == V.CONFIRMED for i in range(150))
    rate = hits / 150
    print(f"\nunequal bursts (13 episodes), no effect: false confirmed {rate:.3f}")
    assert rate <= 0.04
    random_hits = sum(
        _run(6000 + i, {"A": 0.3, "B": 0.3}, _unequal_bursts(random.Random(6000 + i)))["verdict"] == V.CONFIRMED
        for i in range(150)
    )
    print(f"unequal bursts (12 to 15 episodes), no effect: false confirmed {random_hits / 150:.3f}")
    assert random_hits / 150 <= 0.04


def test_more_comparisons_ask_for_a_stronger_effect():
    def arm(k, n=60):
        return arm_of([(1, 1)] * k + [(1, 0)] * (n - k))

    pairs = {k: (arm(k), arm(10)) for k in (22, 28, 40)}
    assert all(decide_arms(*p, min_effect_pp=10.0).label == "confirmed" for p in pairs.values())
    weak, middle, strong = (most_comparisons([p]) for p in pairs.values())
    assert 1 <= weak < 10 < middle < strong == V.MAX_COMPARISONS
    assert most_comparisons([pairs[40], pairs[22]]) == weak  # the weakest pair decides
    assert decide_arms(*pairs[22], min_effect_pp=10.0).ci_low_pp == pytest.approx(V._interval(*pairs[22], 1)[1])


def test_many_questions_about_a_match_without_an_effect_seldom_leave_a_confirmed_one_without_a_warning():
    """36 different comparisons of one match, one after another, and no effect in any of them (the numbers in architecture.md)."""
    def arm(rng, p):
        return arm_of([(1, int(rng.random() < p)) for _ in range(rng.randint(20, 80))])

    matches, confirmed, unwarned = 200, 0, 0
    for seed in range(matches):
        rng, found = random.Random(seed), []
        for asked in range(1, 37):
            p = rng.uniform(0.2, 0.6)
            pair = arm(rng, p), arm(rng, p)
            if decide_arms(*pair, min_effect_pp=10.0).label == "confirmed":
                found.append(asked <= most_comparisons([pair]))
        confirmed, unwarned = confirmed + bool(found), unwarned + any(found)
    assert confirmed / matches > 0.4 and unwarned / matches < 0.12
