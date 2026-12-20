"""Rule-based verdict (code, not LLM): three labels and a reason code."""

from __future__ import annotations

from dataclasses import dataclass, field

from af_agent.stats import fisher_exact, newcombe_diff

CONFIRMED, NOT_CONFIRMED, INSUFFICIENT = "confirmed", "not_confirmed", "insufficient"


@dataclass(frozen=True)
class VerdictPolicy:
    """Versioned thresholds; the values are tuned on real matches."""

    version: str = "v0"
    n_min: int = 5
    max_width_pp: float = 50.0
    min_effect_pp: float = 10.0
    low_conf_share_caveat: float = 1 / 3


@dataclass(frozen=True)
class Verdict:
    label: str
    reason: str
    diff_pp: float
    ci_low_pp: float
    ci_high_pp: float
    p_value: float
    policy_version: str
    caveats: tuple[str, ...] = field(default_factory=tuple)


def decide_proportions(k1: int, n1: int, k2: int, n2: int, policy: VerdictPolicy = VerdictPolicy(),
                       *, min_effect_pp: float | None = None) -> Verdict:
    """Group 1 (hypothesis) against the baseline (group 2): k/n proportions."""
    eff = policy.min_effect_pp if min_effect_pp is None else min_effect_pp
    if n1 < policy.n_min or n2 < policy.n_min:
        return Verdict(INSUFFICIENT, "few_episodes", 0.0, -100.0, 100.0, 1.0, policy.version)
    d, lo, hi = (x * 100 for x in newcombe_diff(k1, n1, k2, n2))
    p = fisher_exact(k1, n1, k2, n2)

    def v(label: str, reason: str) -> Verdict:
        return Verdict(label, reason, d, lo, hi, p, policy.version)

    if hi - lo > policy.max_width_pp:
        return v(INSUFFICIENT, "wide_ci")
    if lo > 0 and d >= eff:
        return v(CONFIRMED, "effect_above_threshold")
    if hi < eff:
        return v(NOT_CONFIRMED, "effect_below_threshold")
    return v(INSUFFICIENT, "inconclusive")


def with_sensitivity(full: Verdict, without_low_conf: Verdict) -> Verdict:
    """Recompute without low-confidence events. A label change means the result depends on recognition quality."""
    if full.label == without_low_conf.label:
        return full
    return Verdict(INSUFFICIENT, "depends_on_recognition_quality", full.diff_pp, full.ci_low_pp,
                   full.ci_high_pp, full.p_value, full.policy_version, full.caveats)


def add_quality_caveat(v: Verdict, low_conf_share: float, policy: VerdictPolicy = VerdictPolicy()) -> Verdict:
    if low_conf_share <= policy.low_conf_share_caveat:
        return v
    return Verdict(v.label, v.reason, v.diff_pp, v.ci_low_pp, v.ci_high_pp, v.p_value, v.policy_version,
                   (*v.caveats, "many_low_confidence_events"))
