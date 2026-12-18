"""Contract checks for pmidas.models: the shared types every layer builds on."""

from datetime import datetime, timezone

import pytest

from pmidas.models import (
    BookLevel,
    FeeSchedule,
    Market,
    OpenOrder,
    OrderBook,
    Outcome,
    Portfolio,
    Position,
    Snapshot,
)

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def book(bids, asks):
    return OrderBook("t1", tuple(BookLevel(p, s) for p, s in bids), tuple(BookLevel(p, s) for p, s in asks), NOW)


def test_fee_formula_matches_docs_table():
    # docs/polymarket-api/pages/trading__fees.md: 100 shares at $0.50 with rate 0.05 -> $1.25
    assert FeeSchedule(taker_rate=0.05).taker_fee(100, 0.50) == pytest.approx(1.25)
    assert FeeSchedule(taker_rate=0.01).taker_fee(100, 0.95) == pytest.approx(0.0475)
    assert FeeSchedule().maker_fee(100, 0.5) == 0.0


def test_book_top_of_book():
    b = book([(0.40, 10), (0.39, 50)], [(0.42, 5), (0.45, 100)])
    assert (b.best_bid, b.best_ask) == (0.40, 0.42)
    assert b.mid == pytest.approx(0.41)
    assert b.spread == pytest.approx(0.02)
    assert book([], []).mid is None


def test_sweep_walks_levels_and_respects_limit():
    b = book([(0.40, 10), (0.39, 50)], [(0.42, 5), (0.45, 100)])
    filled, avg = b.sweep("BUY", 10)
    assert filled == pytest.approx(10)
    assert avg == pytest.approx((5 * 0.42 + 5 * 0.45) / 10)
    assert b.sweep("BUY", 10, limit=0.43) == pytest.approx((5, 0.42))
    assert b.sweep("SELL", 20) == pytest.approx((20, (10 * 0.40 + 10 * 0.39) / 20))
    assert b.sweep("SELL", 5, limit=0.41) == (0.0, 0.0)


def test_market_outcome_helpers():
    m = Market("c1", "Will it rain?", "rain", (Outcome("y", "Yes"), Outcome("n", "No", winner=None)))
    assert m.token_ids == ("y", "n")
    assert m.complement("y").token_id == "n"
    assert not m.resolved
    resolved = Market("c2", "q", "s", (Outcome("y", "Yes", winner=True), Outcome("n", "No", winner=False)))
    assert resolved.resolved
    with pytest.raises(KeyError):
        m.outcome("zzz")


def test_portfolio_cash_and_equity():
    pf = Portfolio(
        cash_usd=100.0,
        positions={"y": Position("y", "c1", shares=10, avg_price=0.30)},
        open_orders=(OpenOrder("o1", "n", "c1", "BUY", 0.20, 50, NOW),),
        timestamp=NOW,
    )
    assert pf.reserved_usd == pytest.approx(10.0)
    assert pf.free_cash_usd == pytest.approx(90.0)
    assert pf.equity_usd({"y": 0.50}) == pytest.approx(105.0)
    assert pf.equity_usd({}) == pytest.approx(103.0)  # unmarked -> entry price
    snap = Snapshot(NOW, {"c1": Market("c1", "q", "s", (Outcome("y", "Yes"), Outcome("n", "No")))}, {}, pf)
    assert snap.market_of("n").condition_id == "c1"
    assert snap.market_of("zzz") is None
