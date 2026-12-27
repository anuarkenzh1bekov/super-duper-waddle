"""Rule-based verdict (code, not LLM): three labels and a reason code.

Triggers that come close together in one team share their windows, so they are not independent. They are counted
as clusters: the proportion is still the ratio of counts, but the interval is computed on effective counts, so a burst
of five triggers counts about as much as one episode when the outcome is the same. The thresholds are fixed rules
(not tuned on any match); a change of a rule means a new policy version.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from af_agent.stats import newcombe_diff, t_quantile

CONFIRMED, NOT_CONFIRMED, INSUFFICIENT = "confirmed", "not_confirmed", "insufficient"
EPS = 1e-9  # a difference of exactly the threshold must not depend on float rounding
EFFECT_MAY_BE_SMALLER = "effect_may_be_smaller"
MANY_LOW_CONF = "many_low_confidence_events"
MAX_COMPARISONS = 1000  # nobody asks more about one match; the search for the number stops here


@dataclass(frozen=True)
class VerdictPolicy:
    """Versioned thresholds. They are rules, not values fitted to matches; see docs/architecture.md."""

    version: str = "v1"
    n_min: int = 5  # clusters, not raw triggers, in each group
    max_width_pp: float = 50.0
    min_effect_pp: float = 10.0
    low_conf_share_caveat: float = 1 / 3


@dataclass(frozen=True)
class Arm:
    """One group on the scale of effective counts: k successes out of n effective trials, from `clusters` clusters."""

    k: float
    n: float
    clusters: int


def arm_of(clusters: Sequence[tuple[int, int]]) -> Arm:
    """Effective counts of one group. ``clusters`` holds (trials, successes) per cluster of that group.

    Ratio estimator p = k/n. The variance of the cluster sums is compared with the binomial variance; the design
    effect deff = max(1, var_cluster / var_binomial) shrinks n to n/deff. Singletons give deff 1. Without variation
    (p is 0 or 1) or with one cluster the variance is not known, so each cluster counts once."""
    pairs = [(m, y) for m, y in clusters if m > 0]
    c, n, k = len(pairs), sum(m for m, _ in pairs), sum(y for _, y in pairs)
    if n == 0:
        return Arm(0.0, 0.0, 0)
    p = k / n
    if c < 2 or p in (0.0, 1.0):
        n_eff = float(c)
    else:
        var_cluster = c / (c - 1) * sum((y - p * m) ** 2 for m, y in pairs) / (n * n)
        var_binomial = p * (1 - p) / (n - 1)
        n_eff = n / max(1.0, var_cluster / var_binomial)
    return Arm(p * n_eff, n_eff, c)


@dataclass(frozen=True)
class Verdict:
    label: str
    reason: str
    diff_pp: float
    ci_low_pp: float
    ci_high_pp: float
    policy_version: str
    caveats: tuple[str, ...] = field(default_factory=tuple)


def _interval(a: Arm, b: Arm, comparisons: int = 1) -> tuple[float, float, float]:
    """The difference in percentage points and its 95 % interval. With several ``comparisons`` of the same data the 5 % are shared
    between them (Bonferroni), so the interval gets wider."""
    # a small number of clusters makes the interval wider: the t quantile for the degrees of freedom of each group
    z_a, z_b = (t_quantile(1 - 0.025 / comparisons, arm.clusters - 1) for arm in (a, b))
    d, lo, hi = newcombe_diff(a.k, a.n, b.k, b.n, z_a, z_b)
    return d * 100, lo * 100, hi * 100


def decide_arms(
    a: Arm, b: Arm, policy: VerdictPolicy = VerdictPolicy(), *, min_effect_pp: float | None = None
) -> Verdict:
    """Group a (hypothesis) against the baseline b, on effective counts."""
    eff = policy.min_effect_pp if min_effect_pp is None else min_effect_pp
    if a.clusters < policy.n_min or b.clusters < policy.n_min:
        return Verdict(INSUFFICIENT, "few_episodes", 0.0, -100.0, 100.0, policy.version)
    d, lo, hi = _interval(a, b)

    def v(label: str, reason: str, *caveats: str) -> Verdict:
        return Verdict(label, reason, d, lo, hi, policy.version, caveats)

    if hi - lo > policy.max_width_pp:
        return v(INSUFFICIENT, "wide_ci")
    if lo > EPS and d >= eff - EPS:
        # the whole interval is above zero, but it may still start below the threshold
        return v(CONFIRMED, "effect_above_threshold", *([EFFECT_MAY_BE_SMALLER] if lo < eff - EPS else []))
    if hi < eff - EPS:
        return v(NOT_CONFIRMED, "effect_below_threshold")
    return v(INSUFFICIENT, "inconclusive")


def most_comparisons(arms: Sequence[tuple[Arm, Arm]]) -> int:
    """How many comparisons may be made about the match with the difference of this confirmed one still not explained by chance.
    A verdict is given for one question. Who asks twenty about one match finds a difference that is not there much more often
    than the 5 % of one interval, so the answer says when there were more comparisons than this (see planner). ``arms``: every
    pair the verdict depends on."""
    def holds(n: int) -> bool:
        return all(_interval(a, b, n)[1] > EPS for a, b in arms)

    known, too_many = 1, MAX_COMPARISONS + 1
    while too_many - known > 1:
        middle = (known + too_many) // 2
        known, too_many = (middle, too_many) if holds(middle) else (known, middle)
    return known


def with_sensitivity(full: Verdict, without_low_conf: Verdict) -> Verdict:
    """Recompute without low-confidence events. A label change means the result depends on recognition quality."""
    if full.label == without_low_conf.label:
        return full
    reason = (
        "too_few_confident_episodes" if without_low_conf.reason == "few_episodes" else "depends_on_recognition_quality"
    )
    # the caveats of the full run described a result that is now insufficient: they do not carry over
    return Verdict(INSUFFICIENT, reason, full.diff_pp, full.ci_low_pp, full.ci_high_pp, full.policy_version)


def add_quality_caveat(v: Verdict, low_conf_share: float, policy: VerdictPolicy = VerdictPolicy()) -> Verdict:
    if low_conf_share <= policy.low_conf_share_caveat:
        return v
    return Verdict(
        v.label, v.reason, v.diff_pp, v.ci_low_pp, v.ci_high_pp, v.policy_version, (*v.caveats, MANY_LOW_CONF)
    )
