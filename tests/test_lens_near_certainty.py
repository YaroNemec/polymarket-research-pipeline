"""Near-certainty lens on synthetic stores, plus the statistics helpers it relies on."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from pmidas.explorer import stats as S
from pmidas.explorer.lenses import discover
from pmidas.explorer.lenses.near_certainty import LENS, is_deadline_question
from test_explorer_history import add_market, add_prices, flat_history, make_store

FAST = {"n_boot": 200, "min_events": 20, "horizons": "1d,3d", "decay_horizons": "1d,7d"}
DISC_END = datetime(2026, 1, 5, tzinfo=UTC)
OOS_END = datetime(2026, 7, 10, tzinfo=UTC)


def plant(store, prefix, n, first_end, price, lose_every=0, category="politics", **kw):
    """n independent markets whose favourite (Yes) trades at `price`; it loses one time in `lose_every`."""
    for i in range(n):
        end = first_end + timedelta(hours=11 * i)
        lost = lose_every and i % lose_every == lose_every - 1
        tok = add_market(store, f"{prefix}{i}", end=end, start=end - timedelta(days=8), category=category,
                         payout_yes=0.0 if lost else 1.0, **kw)
        add_prices(store, tok, flat_history(end - timedelta(days=8), end, price, timedelta(hours=12)))


# ----------------------------------------------------------------------------- statistics


def test_tail_aware_estimate_does_not_trust_a_clean_record():
    r = np.full(30, 1 / 0.98 - 1)  # 30 bets at 98c, all won
    boot = S.ratio_estimate(r, np.ones(30), np.arange(30))
    tail = S.tail_aware_estimate(r, np.arange(30))
    assert boot.ci_low > 0 and boot.p_value < 0.01  # the naive bootstrap is fooled
    assert tail.ci_low < 0 and tail.p_value > 0.5
    big = S.tail_aware_estimate(np.full(2000, 1 / 0.90 - 1), np.arange(2000))
    assert big.ci_low > 0  # with enough clean events at 90c the edge is real


def test_capped_portfolio_accounts_and_skips_when_capital_is_tied_up():
    out = S.capped_portfolio([0, 0, 10], [5, 5, 15], [0.1, -1.0, 0.1], ["a", "b", "c"], capital=100, max_fraction=0.5)
    # two stakes of 50 at t=0 (+5 and -50), then 50% of 55 at t=10
    assert out["taken"] == 3 and out["final"] == pytest.approx(55 + 27.5 * 0.1)
    assert out["max_drawdown"] == pytest.approx(1 - 55 / 105)  # peak 105 after the win, then 55
    one_event = S.capped_portfolio([0, 0], [5, 5], [0.1, 0.1], ["a", "a"], capital=100, max_fraction=0.05)
    assert one_event["taken"] == 1 and one_event["skipped"] == 1  # the event cap holds


def test_verdict_and_worst_period():
    assert S.holdout_verdict(S.Estimate(0.02, 0.01, 0.03, 50), True) == "prometedora"
    assert S.holdout_verdict(S.Estimate(0.02, 0.01, 0.03, 50), False) == "dudosa"
    assert S.holdout_verdict(S.Estimate(0.02, -0.01, 0.03, 50), True) == "dudosa"
    assert S.holdout_verdict(S.Estimate(-0.01, -0.02, 0.0, 50), True) == "descartada"
    assert S.holdout_verdict(S.Estimate(math.nan, math.nan, math.nan, 0), True) == "descartada"
    assert S.worst_period(["2026-01", "2026-01", "2026-02"], [1.0, -3.0, 0.5], [1, 1, 1]) == ("2026-01", -1.0)
    assert S.annualize_estimate(S.Estimate(0.01, 0.0, 0.02, 9), 3.65).value == pytest.approx(1.0)


# ----------------------------------------------------------------------------------- lens


def test_deadline_questions():
    yes = ["Will Russia capture all of Huliaipole by April 30?", "Grok 4.6 released by August 12, 2026?",
           "Will Lighter dip to $1.5 before 2027?", "Will Crude Oil (CL) hit (LOW) $85 by end of June?"]
    no = ["Will the Republican Party candidate win the 2026 Wyoming gubernatorial election by 30%-35%?",
          "Will there be no US government shutdown by January 31?", "Will Anthropic not IPO by December 31 2027?",
          "Will the total domestic gross for The Odyssey be between 530m and 550m by August 31?",
          "Lakers vs. Celtics"]
    assert all(is_deadline_question(q) for q in yes)
    assert not any(is_deadline_question(q) for q in no)


def test_finds_cheap_favourites_and_reports_their_tail(tmp_path):
    """Favourites at 93c that win 49 times in 50: about +4% per dollar after a 1c half-spread."""
    with make_store(tmp_path) as s:
        plant(s, "d", 250, DISC_END, 0.93, lose_every=50)
        plant(s, "o", 250, OOS_END, 0.93, lose_every=50)
        res = LENS.run(s, **FAST)
    assert discover(strict=True)["casi_seguros"] is LENS
    cards = {c.name: c for c in res.cards}
    card = cards["casi_seguros.p90.h1d.todas"]
    assert card.verdict == "prometedora"
    assert card.edge_per_dollar.value == pytest.approx(0.98 / 0.94 - 1, abs=1e-3)
    assert card.details["tasa_perdidas"] == pytest.approx(0.02) and "-100%" in card.worst_case
    assert card.max_drawdown > 0 and card.hold_days_median == pytest.approx(1.0)
    assert card.speed_dependence == "ninguna" and card.capacity_usd_per_day > 0
    assert cards["casi_seguros.p95.h1d.todas"].trades == 0 if "casi_seguros.p95.h1d.todas" in cards else True
    assert "Hoja demo" in res.answer and len(res.tables["hoja_demo"]) > 0
    by_price = res.tables["acierto_por_precio"]
    assert set(by_price.tramo_centavos) == {"93-95"}


def test_overpriced_favourites_are_discarded(tmp_path):
    """Priced 97c, they lose one time in 12: no card may look good."""
    with make_store(tmp_path) as s:
        plant(s, "d", 200, DISC_END, 0.97, lose_every=12)
        plant(s, "o", 200, OOS_END, 0.97, lose_every=12)
        res = LENS.run(s, **FAST)
    assert res.cards and all(c.verdict == "descartada" for c in res.cards)
    assert all(c.edge_per_dollar.value < 0 for c in res.cards)


def test_post_close_points_never_become_trades(tmp_path):
    """Markets resolved early (closed 2 days before the scheduled end) whose history goes on
    at 0.0005 after the close and ends with a settlement point. At 1 and 3 days before the
    scheduled end they were closed: buying "No at 99.95c" there would be a fake sure thing."""
    with make_store(tmp_path) as s:
        for prefix, first in (("d", DISC_END), ("o", OOS_END)):
            for i in range(60):
                end = first + timedelta(hours=11 * i)
                closed = end - timedelta(days=4)
                tok = add_market(s, f"{prefix}{i}", end=end, closed=closed, start=closed - timedelta(days=6),
                                 payout_yes=0.0)
                add_prices(s, tok, flat_history(closed - timedelta(days=6), closed, 0.5, timedelta(hours=3)))
                add_prices(s, tok, flat_history(closed, end + timedelta(days=1), 0.0005, timedelta(hours=3)))
                add_prices(s, tok, [(closed + timedelta(minutes=30), 0.0, 0)])
        res = LENS.run(s, **{**FAST, "decay_horizons": "1d"})
    assert res.cards == ()
    assert len(res.tables.get("variantes", [])) == 0


def test_deadline_variant_runs_on_by_date_markets(tmp_path):
    """"by <date>" markets with Yes at 20c that never happen: buying No late wins."""
    with make_store(tmp_path) as s:
        for prefix, first in (("d", DISC_END), ("o", OOS_END)):
            for i in range(120):
                end = first + timedelta(hours=11 * i)
                tok = add_market(s, f"{prefix}{i}", end=end, start=end - timedelta(days=9), payout_yes=0.0,
                                 question=f"Will thing {i} happen by December 31?")
                add_prices(s, tok, flat_history(end - timedelta(days=9), end, 0.20, timedelta(hours=12)))
        res = LENS.run(s, **FAST)
    names = [c.name for c in res.cards]
    assert "casi_seguros.plazo.h1d.p20_35.todas" in names
    assert res.tables["cobertura"][0]["mercados_con_plazo"] == 240


def test_tail_aware_p_value_goes_below_the_bootstrap_floor_when_the_evidence_is_strong():
    """Benjamini-Hochberg over 145 cells needs p < 0.0007; 1000 replicates stop at 0.001."""
    rng = np.random.default_rng(3)
    r = np.where(rng.random(3000) < 0.15, 1 / 0.08 - 1, -1.0)  # 8c tickets that win 15%: about +87%
    est = S.tail_aware_estimate(r, np.arange(3000), n_boot=1000)
    assert est.ci_low > 0 and est.p_value < 1e-4
    noise = S.tail_aware_estimate(np.where(rng.random(3000) < 0.08, 1 / 0.08 - 1, -1.0), np.arange(3000), n_boot=1000)
    assert noise.p_value > 0.01 or noise.ci_low < 0
