from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import near_market

from pmidas.core.fees import kelly_fraction
from pmidas.models import Portfolio, Position, Signal, Snapshot
from pmidas.stratia.base import Budget
from pmidas.stratia.trunks.kelly import KellyParams, KellyTrunk, build
from pmidas.venue.fake import FAKE_NOW, make_book

BUDGET = Budget(equity_usd=1000, free_cash_usd=1000, per_strategy_usd={"s": 200, "t": 200},
                max_market_usd=25, max_event_usd=50, max_total_usd=200)


def snap(*, positions=None, bid=0.60, ask=0.62, cids=("c1",)):
    markets = {c: near_market(c, event_id="e1") for c in cids}
    books = {f"{c}-Y": make_book(f"{c}-Y", bids=[(bid, 100)], asks=[(ask, 100)]) for c in cids}
    return Snapshot(FAKE_NOW, markets, books, Portfolio(1000, positions or {}, (), FAKE_NOW))


def sig(fair=0.75, *, token="c1-Y", cid="c1", strategy="s", conf=1.0, edge=0.02, expires=None):
    return Signal(strategy, token, cid, fair, conf, edge, expires=expires)


def test_kelly_size_and_max_buy_price():
    from dataclasses import replace

    budget = replace(BUDGET, max_market_usd=1000, max_event_usd=1000, max_total_usd=1000)
    (t,) = KellyTrunk(KellyParams(kelly_fraction=0.25)).targets([sig(0.75)], snap(), budget)
    assert t.max_buy_price == pytest.approx(0.73)
    f = kelly_fraction(0.75, 0.73) * 0.25
    assert t.shares == pytest.approx(f * 200 / 0.73, abs=0.02)
    assert t.min_sell_price is None and "Kelly" in t.reason


def test_market_cap_binds():
    (t,) = KellyTrunk(KellyParams(kelly_fraction=1.0)).targets([sig(0.95)], snap(), BUDGET)
    assert t.shares * t.max_buy_price <= 25 + 0.01
    assert "tope por mercado" in t.reason


def test_event_cap_shared_across_markets():
    s = snap(cids=("c1", "c2", "c3"))
    signals = [sig(0.95, token=f"{c}-Y", cid=c) for c in ("c1", "c2", "c3")]
    targets = KellyTrunk(KellyParams(kelly_fraction=1.0)).targets(signals, s, BUDGET)
    assert sum(t.shares * t.max_buy_price for t in targets) <= 50 + 0.05


def test_exit_when_bid_beats_fair():
    pos = {"c1-Y": Position("c1-Y", "c1", 20, 0.5)}
    (t,) = KellyTrunk().targets([sig(0.55)], snap(positions=pos, bid=0.60, ask=0.62), BUDGET)
    assert t.shares == 0 and t.max_buy_price == 0 and t.min_sell_price == pytest.approx(0.55)
    assert "salida" in t.reason


def test_holdings_never_trimmed_without_exit():
    pos = {"c1-Y": Position("c1-Y", "c1", 500, 0.5)}
    (t,) = KellyTrunk().targets([sig(0.75)], snap(positions=pos), BUDGET)
    assert t.shares == 500 and t.min_sell_price is None


def test_no_edge_means_hold():
    (t,) = KellyTrunk().targets([sig(0.015)], snap(bid=0.01, ask=0.02), BUDGET)
    assert t.max_buy_price == 0 and t.shares == 0


def test_expired_and_zero_confidence_ignored():
    expired = sig(0.9, expires=FAKE_NOW - timedelta(minutes=1))
    watch = sig(0.9, conf=0.0)
    assert KellyTrunk().targets([expired, watch], snap(), BUDGET) == []


def test_most_conservative_leaf_wins():
    targets = KellyTrunk().targets([sig(0.90, strategy="s"), sig(0.70, strategy="t")], snap(), BUDGET)
    (t,) = targets
    assert t.strategy == "t" and t.max_buy_price <= 0.68


def test_min_edge_floor_from_safety():
    trunk = build({"name": "kelly"}, min_edge_floor=0.10)
    (t,) = trunk.targets([sig(0.75, edge=0.01)], snap(), BUDGET)
    assert t.max_buy_price <= 0.65


def test_build_rejects_unknown_options():
    with pytest.raises(ValueError):
        build({"name": "kelly", "fraccion": 0.5})
    with pytest.raises(ValueError):
        build({"kelly_fraction": 2.0})
