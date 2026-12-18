from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import near_market, order

from pmidas.core.planner import PlannerParams, build_plan, format_plan, maker_price, plan_leg, split_even
from pmidas.models import Portfolio, Position, Snapshot, Target
from pmidas.venue.fake import FAKE_NOW, make_book

P = PlannerParams(max_order_usd=10.0)


def snap(*, cash=1000.0, positions=None, orders=(), books=None, markets=None):
    m = near_market("c1")
    markets = markets or {m.condition_id: m}
    books = books if books is not None else {"c1-Y": make_book("c1-Y", bids=[(0.50, 100)], asks=[(0.55, 100)])}
    pf = Portfolio(cash, positions or {}, tuple(orders), FAKE_NOW)
    return Snapshot(FAKE_NOW, markets, books, pf)


def tgt(shares, *, max_buy=0.60, min_sell=None, strategy="s"):
    return Target("c1-Y", "c1", shares, max_buy, min_sell, strategy, "test")


# --------------------------------------------------------------------------------- arithmetic


def test_split_even_chunks():
    assert split_even(40, 18.18, 5) == ([13.34, 13.33, 13.33], 0.0)
    assert split_even(10, 20, 5) == ([10.0], 0.0)
    sizes, left = split_even(21, 10, 5)
    assert sizes == [7.0, 7.0, 7.0] and left == 0
    sizes, left = split_even(13, 10, 5)  # 6.5 + 6.5 both above the minimum
    assert sizes == [6.5, 6.5]
    sizes, left = split_even(3, 10, 5)
    assert sizes == [] and left == 3


def test_split_even_rest_below_minimum():
    sizes, left = split_even(12, 10, 5)  # even split 6+6 works
    assert sizes == [6.0, 6.0]
    sizes, left = split_even(10.04, 10, 5.5)  # 5.02 + 5.02 < 5.5: one full order, rest left out
    assert sizes == [10.0] and left == pytest.approx(0.04)


def test_maker_price_never_crosses():
    b = make_book("t", bids=[(0.50, 10)], asks=[(0.51, 10)])
    assert maker_price("BUY", b, 0.01, 0.60, "improve") == 0.50  # bid+tick would cross the ask
    assert maker_price("SELL", b, 0.01, 0.40, "improve") == 0.51
    b2 = make_book("t", bids=[(0.50, 10)], asks=[(0.55, 10)])
    assert maker_price("BUY", b2, 0.01, 0.60, "improve") == 0.51
    assert maker_price("BUY", b2, 0.01, 0.60, "join") == 0.50
    assert maker_price("BUY", b2, 0.01, 0.45, "improve") == 0.45  # capped by the limit
    assert maker_price("SELL", b2, 0.01, 0.60, "improve") == 0.60


# --------------------------------------------------------------------------------- one leg


def test_buy_leg_on_tick_chunked_by_cap():
    leg = plan_leg("c1-Y", tgt(40), snap(), P)
    assert leg.action == "BUY"
    assert all(o.price == 0.51 and o.post_only and o.time_in_force == "GTC" for o in leg.orders)
    assert all(o.notional_usd <= 10.0 + 1e-9 for o in leg.orders)
    assert sum(o.shares for o in leg.orders) == pytest.approx(40)
    assert "orden(es) a 0.51" in leg.reason


def test_never_above_max_buy_price():
    leg = plan_leg("c1-Y", tgt(10, max_buy=0.47), snap(), P)
    assert leg.action == "BUY" and all(o.price <= 0.47 for o in leg.orders)


def test_below_minimum_is_hold():
    leg = plan_leg("c1-Y", tgt(3), snap(), P)
    assert leg.action == "HOLD" and not leg.orders and "mínimo" in leg.reason


def test_inoperable_when_cap_below_minimum():
    leg = plan_leg("c1-Y", tgt(40), snap(), PlannerParams(max_order_usd=2.0))
    assert leg.action == "SKIP" and "inoperable" in leg.reason and leg.warning


def test_sell_only_when_trunk_allows():
    pos = {"c1-Y": Position("c1-Y", "c1", 20, 0.4)}
    hold = plan_leg("c1-Y", tgt(0, max_buy=0.0), snap(positions=pos), P)
    assert hold.action == "HOLD" and "no autoriza vender" in hold.reason
    sell = plan_leg("c1-Y", tgt(0, max_buy=0.0, min_sell=0.52), snap(positions=pos), P)
    assert sell.action == "SELL"
    assert all(o.side == "SELL" and o.price >= 0.52 for o in sell.orders)
    assert sum(o.shares for o in sell.orders) == pytest.approx(20)


def test_keeps_good_resting_order_and_cancels_stale():
    good = order("o1", "c1-Y", "BUY", 0.51, 10)
    stale = order("o2", "c1-Y", "BUY", 0.40, 10)
    leg = plan_leg("c1-Y", tgt(10), snap(orders=[good, stale]), P, mine=[good, stale])
    assert leg.cancels == ("o2",)
    assert leg.action == "HOLD" and "cubierto" in leg.reason


def test_foreign_orders_skip_the_token():
    foreign = order("x1", "c1-Y", "BUY", 0.30, 10, strategy="")
    leg = plan_leg("c1-Y", tgt(40), snap(orders=[foreign]), P, foreign=[foreign])
    assert leg.action == "SKIP" and not leg.cancels and leg.warning


def test_no_book_or_closed_market_skips():
    assert plan_leg("c1-Y", tgt(40), snap(books={}), P).action == "SKIP"
    m = near_market("c1", closed=True)
    assert plan_leg("c1-Y", tgt(40), snap(markets={"c1": m}), P).action == "SKIP"


def test_gtd_when_ttl():
    leg = plan_leg("c1-Y", tgt(10), snap(), PlannerParams(max_order_usd=10, order_ttl=timedelta(minutes=30)))
    assert leg.orders[0].time_in_force == "GTD"
    assert leg.orders[0].expires == FAKE_NOW + timedelta(minutes=30)


# -------------------------------------------------------------------------------- whole plan


def test_free_cash_scales_buys_and_cancels_release_cash():
    mine = order("o1", "c1-Y", "BUY", 0.20, 50)  # reserves $10, far from the price: cancelled
    s = snap(cash=15.0, orders=[mine])
    plan = build_plan([tgt(60)], s, P)
    assert plan.cancels == ("o1",)
    assert plan.free_cash_usd == pytest.approx(5.0) and plan.released_usd == pytest.approx(10.0)
    assert plan.buy_usd <= 15.0 + 1e-6
    assert "recortada por efectivo libre" in plan.legs[0].reason


def test_untargeted_own_orders_are_cancelled_positions_kept():
    mine = order("o1", "c1-Y", "BUY", 0.51, 10)
    pos = {"c1-N": Position("c1-N", "c1", 5, 0.4)}
    plan = build_plan([], snap(orders=[mine], positions=pos), P)
    by_token = {lg.token_id: lg for lg in plan.legs}
    assert by_token["c1-Y"].cancels == ("o1",)
    assert by_token["c1-N"].action == "HOLD" and not by_token["c1-N"].orders


def test_duplicate_targets_rejected():
    with pytest.raises(ValueError):
        build_plan([tgt(10), tgt(20)], snap(), P)


def test_sells_come_first_and_format_is_spanish():
    m2 = near_market("c2", event_id="e2")
    s = snap(positions={"c2-Y": Position("c2-Y", "c2", 20, 0.4)},
             books={"c1-Y": make_book("c1-Y", bids=[(0.50, 100)], asks=[(0.55, 100)]),
                    "c2-Y": make_book("c2-Y", bids=[(0.60, 100)], asks=[(0.65, 100)])},
             markets={"c1": near_market("c1"), "c2": m2})
    targets = [tgt(10), Target("c2-Y", "c2", 0, 0.0, 0.55, "s", "salida")]
    plan = build_plan(targets, s, P)
    assert [o.side for o in plan.orders][0] == "SELL"
    text = "\n".join(format_plan(plan, s))
    assert "COMPRAR" in text and "VENDER" in text and "post-only" in text
