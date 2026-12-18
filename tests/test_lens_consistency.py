"""Lens "consistencia" on synthetic wallets: classification, null model calibration, persistence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from pmidas.explorer import null_model as N
from pmidas.explorer.lenses import consistency as C
from pmidas.explorer.lenses import discover

MONTHS = [f"2025-{m:02d}" for m in range(7, 13)] + [f"2026-{m:02d}" for m in range(1, 12)]


def synth_positions(n_wallets: int, *, edge: float = 0.0, per_month: int = 8, seed: int = 1,
                    months: list[str] = MONTHS, prefix: str = "w") -> pd.DataFrame:
    """Wallets that buy at random prices; each position wins with prob price + edge."""
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n_wallets):
        for m in months:
            for _ in range(rng.poisson(per_month)):
                p = float(rng.choice([0.2, 0.5, 0.8, 0.95]))
                shares = float(rng.uniform(10, 100))
                win = rng.random() < min(p + edge, 0.999)
                start = datetime.fromisoformat(m + "-05").replace(tzinfo=UTC)
                rows.append({"wallet": f"{prefix}{i}", "token_id": f"{prefix}{i}-{len(rows)}", "month": m,
                             "avg_price": p, "shares": shares, "pnl": shares * (win - p), "event_id": f"e{len(rows)}",
                             "first_entry": start, "resolved_at": start + timedelta(days=3)})
    return pd.DataFrame(rows)


def test_classify_applies_each_threshold():
    pos = pd.DataFrame({
        "wallet": ["a"] * 6 + ["b"] * 6,
        "month": ["2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06"] * 2,
        "avg_price": 0.5, "shares": 10.0,
        "pnl": [5, 6, 4, 5, 7, 6] + [5, -6, 4, 5, 7, 6],
    })
    panel = N.build_panel(pos)
    res = N.classify(panel, N.observed_wm_pnl(panel), N.Rules(1, 6, 0.75, 2.0))
    flags = dict(zip(panel.wallets, res["consistent"]))
    assert flags == {"a": True, "b": False}  # b: 5/6 positive but t < 2
    res = N.classify(panel, N.observed_wm_pnl(panel), N.Rules(2, 6, 0.75, 2.0))
    assert not res["consistent"].any()  # one position a month is not an active month at 2


def test_build_panel_drops_uncovered_months_and_computes_fees():
    pos = pd.DataFrame({"wallet": ["a", "a", "a"], "month": ["2026-01", "2026-03", "2026-12"],
                        "avg_price": [0.5, 0.5, 0.5], "shares": [100.0, 100.0, 100.0], "pnl": [1.0, 2.0, 3.0],
                        "fee_rate": [0.05, None, 0.05], "fee_exp": [1.0, None, 1.0]})
    panel = N.build_panel(pos, start_month={"a": "2026-02"}, end_month="2026-11")
    assert list(panel.pos["month"]) == ["2026-03"]
    assert panel.pos["fee"].iloc[0] == 0.0  # unknown market: no fee
    panel = N.build_panel(pos, end_month="2026-11")
    assert panel.pos["fee"].iloc[0] == pytest.approx(100 * 0.05 * 0.25)


def test_zero_edge_traders_are_consistent_at_the_null_rate():
    """The null model's predicted share must match what zero-skill traders actually show."""
    pos = synth_positions(400, edge=0.0, seed=3)
    panel = N.build_panel(pos, end_month="2026-11")
    rules = N.Rules(5, 6, 0.6, 1.0)  # loose rules so the expected count is not tiny
    observed = N.classify(panel, N.observed_wm_pnl(panel), rules)["consistent"]
    sims = N.simulate(panel, (rules,), n_sims=200, fees=False, seed=9)
    w = np.ones(len(panel.wallets))
    mean, lo, hi = C.null_share(sims["consistent"][0], w)
    assert mean > 0.01  # the test means something
    expected, sd = mean * len(w), np.sqrt(len(w) * mean * (1 - mean))
    assert abs(observed.sum() - expected) < 4 * sd + 2


def test_real_edge_shows_up_against_the_null_and_in_pvalues():
    pos = synth_positions(150, edge=0.06, seed=5)
    panel = N.build_panel(pos, end_month="2026-11")
    observed = N.classify(panel, N.observed_wm_pnl(panel), N.PRIMARY)
    sims = N.simulate(panel, (N.PRIMARY,), n_sims=100, fees=False, seed=2)
    w = np.ones(len(panel.wallets))
    luck = C.null_share(sims["consistent"][0], w)[0]
    assert observed["consistent"].mean() > luck + 0.05
    p = N.null_pvalues(observed["total"], sims["totals"])
    assert (p < 0.05).mean() > 0.25 and np.median(p) < 0.2  # a null wallet has median 0.5
    edge_sims = N.simulate(panel, (N.PRIMARY,), n_sims=50, fees=False, edge=0.06, seed=4)
    assert C.null_share(edge_sims["consistent"][0], w)[0] > luck


def test_fees_make_zero_skill_traders_lose():
    pos = synth_positions(50, seed=8).assign(fee_rate=0.05, fee_exp=1.0)
    panel = N.build_panel(pos, end_month="2026-11")
    sims = N.simulate(panel, (N.PRIMARY,), n_sims=50, fees=True, seed=1)
    assert sims["totals"].mean() < 0


def test_persistence_finds_skill_that_persists():
    skilled = synth_positions(30, edge=0.08, per_month=10, seed=11, prefix="s")
    plain = synth_positions(270, edge=0.0, per_month=10, seed=12, prefix="z")
    panel = N.build_panel(pd.concat([skilled, plain]), end_month="2026-11")
    per = C.persistence(panel, split="2026-06", min_a=20, min_b=10)
    assert per["eligible"] == 300
    assert per["top"]["roi_b"].value > per["rest"]["roi_b"].value
    assert per["diff"].ci_low > 0


def test_capital_profile_counts_overlapping_positions():
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    pos = pd.DataFrame({"wallet": ["a"] * 3, "month": ["2026-01"] * 2 + ["2026-02"], "cost": [100.0, 50.0, 30.0],
                        "pnl": [10.0, -4.0, 2.0],
                        "first_entry": [t0, t0 + timedelta(days=1), t0 + timedelta(days=10)],
                        "resolved_at": [t0 + timedelta(days=5), t0 + timedelta(days=6), t0 + timedelta(days=12)]})
    cap = C.capital_profile(pos)
    assert cap.loc[0, "peak_capital"] == 150.0
    assert cap.loc[0, "median_position"] == 50.0
    assert cap.loc[0, "mean_month_pnl"] == 4.0  # (6 + 2) / 2 months


def test_analyze_end_to_end_on_synthetic_sample():
    pos = pd.concat([synth_positions(20, edge=0.08, seed=21, prefix="s"), synth_positions(100, seed=22, prefix="z")])
    weights = pd.Series(1.0, index=pd.unique(pos["wallet"]))
    data = {"positions": pos, "start_month": {}, "end_month": "2026-11", "weights": weights,
            "meta": {"since": "2026-07-01", "until": "2026-12-01"}, "frame": pd.DataFrame({"month": ["2026-07"]}),
            "period": ("2025-07", "2026-11")}
    res = C.analyze(data, n_sims=40, seed=1)
    assert res.lens == "consistencia" and "suerte" in res.answer
    summary = res.tables["resumen"][0]
    assert summary["wallets_muestra"] == 120
    assert summary["pct_consistentes"] >= summary["pct_suerte"]
    assert len(res.tables["sensibilidad"]) == 1 + len(N.SENSITIVITY)
    assert res.cards and res.cards[0].lens == "consistencia"


def test_lens_is_discovered():
    assert "consistencia" in discover(strict=True)


def test_bernstein_bound_is_valid_and_resolves_the_far_tail():
    null = synth_positions(300, edge=0.0, seed=31)
    panel = N.build_panel(null, end_month="2026-11")
    obs = N.classify(panel, N.observed_wm_pnl(panel), N.PRIMARY)["total"]
    pb = N.bernstein_pvalues(panel, obs)
    assert (pb < 0.05).mean() <= 0.05  # a bound: never more rejections than the level
    skilled = N.build_panel(synth_positions(20, edge=0.15, seed=32), end_month="2026-11")
    obs = N.classify(skilled, N.observed_wm_pnl(skilled), N.PRIMARY)["total"]
    assert np.median(N.bernstein_pvalues(skilled, obs)) < 0.05
    sims = N.simulate(skilled, (N.PRIMARY,), n_sims=50, fees=False, seed=3)
    assert N.null_pvalues(obs, sims["totals"]).min() == 1 / 51  # the floor of 50 replays
    refined = N.refine_pvalues(skilled, obs, np.ones(len(obs), dtype=bool), n_sims=3000, seed=4)
    assert np.median(refined) < 0.002  # more replays resolve what 50 could not
    assert np.median(N.combined_pvalues(skilled, obs, sims["totals"], refine_sims=3000)) < 0.005


def test_mixed_null_uses_the_realized_move_of_early_exits():
    pos = pd.DataFrame({"wallet": ["a"] * 12, "month": [f"2026-{m:02d}" for m in range(1, 13)],
                        "avg_price": 0.5, "shares": 1000.0, "pnl": 10.0})  # sold 1c higher, every month
    panel = N.build_panel(pos, end_month="2026-12")
    assert panel.pos["exited"].all()
    obs = N.classify(panel, N.observed_wm_pnl(panel), N.Rules(1, 6, 0.75, 2.0))["total"]
    strict = N.bernstein_pvalues(panel, obs, N.Rules(1, 6, 0.75, 2.0))
    mixed = N.bernstein_pvalues(panel, obs, N.Rules(1, 6, 0.75, 2.0), mixed=True)
    assert strict[0] > 0.5 and mixed[0] < 0.2  # a coin flip on 1000 shares hides a 1c scalper


def test_t_statistic_catches_a_steady_low_variance_winner():
    rng = np.random.default_rng(5)
    rows = []
    for m in range(1, 13):  # sells 1000 shares at +2c over a 0.50 entry most months; never resolves
        for i in range(6):
            rows.append({"wallet": "mm", "month": f"2026-{m:02d}", "avg_price": 0.5, "shares": 1000.0,
                         "pnl": 20.0 if rng.random() < 0.9 else -10.0})
    panel = N.build_panel(pd.DataFrame(rows), end_month="2026-12")
    obs = N.classify(panel, N.observed_wm_pnl(panel), N.PRIMARY)
    sims = N.simulate(panel, (N.PRIMARY,), n_sims=200, seed=1)
    p_total = N.combined_pvalues(panel, obs["total"], sims["totals"], refine_sims=0)
    p_both = N.combined_pvalues(panel, obs["total"], sims["totals"], refine_sims=2000,
                                observed_t=obs["t"], sim_t=sims["t"])
    assert p_total[0] > 0.1  # the total is small next to coin flips on the whole stake
    assert p_both[0] < 0.01  # winning 12 months in a row with that spread is not luck


def test_skill_flags_stay_rare_when_nobody_has_skill():
    """Benjamini-Hochberg over the combined p-values must not invent skill: on zero-edge data
    (some positions resolved, some sold with a random-sign move) almost no wallet is flagged."""
    pos = synth_positions(300, seed=41, prefix="z")
    rng = np.random.default_rng(42)
    sold = rng.random(len(pos)) < 0.4
    move = rng.uniform(0.01, 0.1, len(pos)) * np.where(rng.random(len(pos)) < 0.5, 1, -1)
    pos.loc[sold, "pnl"] = (move * pos["shares"])[sold]
    weights = pd.Series(1.0, index=pd.unique(pos["wallet"]))
    data = {"positions": pos, "start_month": {}, "end_month": "2026-11", "weights": weights,
            "meta": {"since": "2026-07-01", "until": "2026-12-01"}, "frame": pd.DataFrame({"month": ["2026-07"]}),
            "period": ("2025-07", "2026-11")}
    summary = C.analyze(data, n_sims=100, seed=3).tables["resumen"][0]
    assert summary["wallets_habilidad_muestra"] <= 3 and summary["wallets_habilidad_mixto_muestra"] <= 3
