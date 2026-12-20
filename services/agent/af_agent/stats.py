"""Statistics for comparing groups. Standard library only, fully deterministic."""

from __future__ import annotations

import math
import random

Z95 = 1.959963984540054


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson confidence interval for the proportion k/n."""
    if n <= 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


def newcombe_diff(k1: int, n1: int, k2: int, n2: int, z: float = Z95) -> tuple[float, float, float]:
    """Difference of proportions p1-p2 and its Newcombe interval (method 10, built on Wilson intervals)."""
    p1, p2 = k1 / n1, k2 / n2
    l1, u1 = wilson(k1, n1, z)
    l2, u2 = wilson(k2, n2, z)
    d = p1 - p2
    lo = d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2)
    hi = d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)
    return d, max(-1.0, lo), min(1.0, hi)


def fisher_exact(k1: int, n1: int, k2: int, n2: int) -> float:
    """Two-sided Fisher exact test for a 2x2 table."""
    total, succ = n1 + n2, k1 + k2

    def pmf(x: int) -> float:
        return math.comb(succ, x) * math.comb(total - succ, n1 - x) / math.comb(total, n1)

    lo, hi = max(0, n1 - (total - succ)), min(n1, succ)
    p_obs = pmf(k1)
    return min(1.0, sum(p for x in range(lo, hi + 1) if (p := pmf(x)) <= p_obs * (1 + 1e-9)))


def bootstrap_mean_diff(a: list[float], b: list[float], *, seed: int = 12345, n_boot: int = 2000,
                        alpha: float = 0.05) -> tuple[float, float, float]:
    """Difference of means mean(a)-mean(b) with a percentile bootstrap interval (fixed seed)."""
    if not a or not b:
        raise ValueError("both samples must be non-empty")
    rng = random.Random(seed)
    diffs = sorted(
        sum(rng.choices(a, k=len(a))) / len(a) - sum(rng.choices(b, k=len(b))) / len(b)
        for _ in range(n_boot))
    lo = diffs[int((alpha / 2) * n_boot)]
    hi = diffs[min(n_boot - 1, int((1 - alpha / 2) * n_boot))]
    return sum(a) / len(a) - sum(b) / len(b), lo, hi
