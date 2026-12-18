"""Explorer statistics: cluster bootstrap, Wilson, Benjamini-Hochberg, drawdown, annualizing."""

from __future__ import annotations

import math

import numpy as np
import pytest

from pmidas.explorer import stats as S
from pmidas.explorer.lenses import base


def test_estimate_is_shared_with_the_lens_contract():
    assert base.Estimate is S.Estimate
    assert S.Estimate(0.1, 0.02, 0.2, 30).significant
    assert not S.Estimate(0.1, -0.02, 0.2, 30).significant


def test_ratio_is_sum_over_sum():
    est = S.ratio_estimate([1.0, -1.0, 2.0], [1.0, 1.0, 2.0])
    assert est.value == pytest.approx(0.5) and est.n == 3


def test_clusters_widen_the_interval_when_rows_repeat_one_event():
    rng = np.random.default_rng(1)
    per_event = rng.choice([-1.0, 1.0], size=60)
    pnl = np.repeat(per_event, 10)          # 10 perfectly correlated markets per event
    events = np.repeat(np.arange(60), 10)
    naive = S.mean_estimate(pnl, n_boot=1000)
    clustered = S.mean_estimate(pnl, events, n_boot=1000)
    assert clustered.n == 60 and naive.n == 600
    assert (clustered.ci_high - clustered.ci_low) > 2.5 * (naive.ci_high - naive.ci_low)


def test_zero_edge_coin_flips_are_rarely_called_significant():
    rng = np.random.default_rng(7)
    hits = sum(S.mean_estimate(rng.choice([-1.0, 1.0], size=300), n_boot=400, seed=i).significant
               for i in range(60))
    assert hits <= 9  # about 3 expected at the 95% level


def test_a_clear_edge_is_significant_with_a_small_p_value():
    est = S.ratio_estimate(np.full(50, 0.1), np.ones(50), np.arange(50) // 2)
    assert est.significant and est.p_value < 0.01 and est.n == 25


def test_degenerate_inputs_give_nan_bounds():
    empty = S.ratio_estimate([], [])
    assert empty.n == 0 and math.isnan(empty.value)
    one = S.ratio_estimate([1.0, 2.0], [1.0, 1.0], ["e", "e"])
    assert one.value == pytest.approx(1.5) and one.n == 1 and math.isnan(one.ci_low)
    assert math.isnan(S.ratio_estimate([1.0], [0.0]).value)
    with pytest.raises(ValueError):
        S.ratio_estimate([1.0, 2.0], [1.0, 1.0], ["only-one-label"])


def test_wilson_interval():
    lo, hi = S.wilson(5, 10)
    assert (lo, hi) == pytest.approx((0.2366, 0.7634), abs=1e-3)
    assert S.wilson(0, 10)[0] == pytest.approx(0.0) and S.wilson(10, 10)[1] == pytest.approx(1.0)
    assert all(math.isnan(x) for x in S.wilson(0, 0))


def test_benjamini_hochberg_keeps_the_step_up_set():
    keep = S.benjamini_hochberg([0.01, 0.04, 0.03, 0.20, math.nan], q=0.10)
    assert keep.tolist() == [True, True, True, False, False]
    assert not S.benjamini_hochberg([0.5, 0.9]).any()


def test_max_drawdown_and_annualize():
    assert S.max_drawdown([100, 120, 90, 130]) == pytest.approx(0.25)
    assert S.max_drawdown([]) == 0.0
    with pytest.raises(ValueError):
        S.max_drawdown([10, -5])
    assert S.annualize(0.01, 2) == pytest.approx(1.825)
    assert S.annualize(0.01, 0) == pytest.approx(0.01 * 365 * 24)
