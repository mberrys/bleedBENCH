"""How many families a hold-out needs, and what a given number of families can detect.

The judge resamples families, so the family is the unit here. `sd_family_delta` is the spread of
per-family mean differences (method minus incumbent) from a dev run: `judge.paired` reports it as
`sd_family`. The test is one-sided at alpha = 1 - level (0.05 by default) with 80 percent power,
the level the registered pass rule uses.

This treats each family mean as one equally weighted observation. The registered statistic
weights pages, so a family with more pages counts for more; when family sizes are very uneven
the calculation is an approximation and the hold-out has fewer effective families than it counts.
"""
from __future__ import annotations

import math

from scipy.stats import norm

from .harness.stats import cp_upper

ALPHA = 0.05
POWER = 0.80


def _z(alpha: float, power: float) -> tuple[float, float]:
    return float(norm.ppf(1 - alpha)), float(norm.ppf(power))


def families_needed(effect: float, sd_family_delta: float, alpha: float = ALPHA, power: float = POWER) -> int:
    """Families for a one-sided paired test to detect a per-family mean difference of `effect`.

    Normal approximation with Guenther's small-sample correction, which tracks the paired t test:
    n = ((z_{1-alpha} + z_{power}) * sd / effect)^2 + z_{1-alpha}^2 / 2, rounded up.
    """
    if effect <= 0 or sd_family_delta <= 0:
        raise ValueError("effect and sd_family_delta must be positive")
    za, zb = _z(alpha, power)
    return max(2, math.ceil(((za + zb) * sd_family_delta / effect) ** 2 + za ** 2 / 2))


def mde(n_families: int, sd_family_delta: float, alpha: float = ALPHA, power: float = POWER) -> float:
    """Smallest per-family mean difference `n_families` detect: the inverse of families_needed."""
    za, zb = _z(alpha, power)
    room = n_families - za ** 2 / 2
    return math.inf if room <= 0 else (za + zb) * sd_family_delta / math.sqrt(room)


def zero_event_families(target: float, conf: float = 0.95) -> int:
    """Smallest family count whose Clopper-Pearson upper bound on zero events is at most `target`."""
    if not 0 < target < 1:
        raise ValueError("target must be in (0, 1)")
    n = max(1, math.floor(math.log(1 - conf) / math.log(1 - target)) - 1)
    while cp_upper(0, n, conf) > target:
        n += 1
    return n
