"""Power: the closed form against a simulated paired one-sided t test."""
import math

import numpy as np
import pytest
from scipy.stats import t as student_t

from bleedbench import power as P
from bleedbench.harness.stats import cp_upper


def test_families_needed_known_values_and_inverse():
    assert P.families_needed(1.0, 0.8) == 6            # (1.645 + 0.842)^2 * 0.64 + 1.645^2 / 2 = 5.31
    assert P.families_needed(0.5, 0.8) == 18
    for effect, sd in [(1.0, 0.8), (0.5, 1.2), (2.0, 3.0)]:
        n = P.families_needed(effect, sd)
        assert P.mde(n, sd) <= effect < P.mde(n - 1, sd)
    assert P.mde(1, 1.0) == math.inf
    with pytest.raises(ValueError):
        P.families_needed(0, 1.0)


@pytest.mark.parametrize("effect,sd", [(1.0, 0.8), (0.5, 0.8), (1.0, 2.0)])
def test_closed_form_gives_about_eighty_percent_power(effect, sd):
    n = P.families_needed(effect, sd)
    rng = np.random.default_rng(0)
    d = rng.normal(effect, sd, (20000, n))
    t = d.mean(1) / (d.std(1, ddof=1) / math.sqrt(n))
    hit = (t > student_t.ppf(1 - P.ALPHA, n - 1)).mean()
    assert 0.78 <= hit <= 0.90


def test_zero_event_families_is_the_smallest_count():
    for target in (0.2, 0.05, 0.01):
        n = P.zero_event_families(target)
        assert cp_upper(0, n) <= target < cp_upper(0, n - 1)
    assert P.zero_event_families(0.01) == 299
