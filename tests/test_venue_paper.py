from __future__ import annotations

import json
from datetime import timedelta

import pytest
from conftest import demo_world, order

from pmidas.models import PlannedOrder
from pmidas.venue.dry import DryBroker
from pmidas.venue.fake import FAKE_NOW, FakeBroker, make_book
from pmidas.venue.paper import PaperBroker, PaperStateError


def buy(price=0.92, shares=10.0, **kw):
    return PlannedOrder("c1-Y", "c1", "BUY", price, shares, strategy="demo", **kw)


def paper(tmp_path, md=None, cash=100.0, persist=True):
    return PaperBroker(md or demo_world(), state_path=tmp_path / "paper.json", initial_cash=cash, persist=persist)


# ------------------------------------------------------------------------------------- paper


def test_post_only_rests_and_reserves(tmp_path):
    pb = paper(tmp_path)
    r = pb.place(buy())
    assert r.ok and r.status == "live" and r.order_id == "paper-1" and r.filled_shares == 0
    pf = pb.portfolio()
    assert pf.cash_usd == 100 and pf.free_cash_usd == pytest.approx(100 - 9.2)
    assert pf.open_orders[0].strategy == "demo"


def test_rejections_like_the_venue(tmp_path):
    pb = paper(tmp_path)
    assert "post_only_would_cross" in pb.place(buy(price=0.93)).error
    assert "invalid_tick" in pb.place(buy(price=0.925)).error
    assert "invalid_size" in pb.place(buy(shares=2)).error
    assert "not_enough_balance" in pb.place(buy(shares=200)).error


def test_touching_our_price_is_not_a_fill(tmp_path):
    md = demo_world()
    pb = paper(tmp_path, md)
    pb.place(buy(price=0.92))
    md.set_book(make_book("c1-Y", bids=[(0.91, 100)], asks=[(0.92, 100)]))  # ask touches our bid
    pf = pb.portfolio()
    assert not pf.positions and len(pf.open_orders) == 1


def test_fill_only_when_market_crosses_and_only_what_crossed(tmp_path):
    md = demo_world()
    pb = paper(tmp_path, md)
    pb.place(buy(price=0.92, shares=10))
    md.set_book(make_book("c1-Y", bids=[(0.90, 100)], asks=[(0.91, 4), (0.95, 100)]))
    pf = pb.portfolio()
    assert pf.positions["c1-Y"].shares == pytest.approx(4)  # partial: only 4 crossed
    assert pf.positions["c1-Y"].avg_price == 0.92  # at OUR price, never better
    assert pf.open_orders[0].shares == pytest.approx(6)
    assert pf.cash_usd == pytest.approx(100 - 4 * 0.92)


def test_sell_fill_when_bid_rises_above(tmp_path):
    md = demo_world()
    pb = paper(tmp_path, md)
    pb.place(buy(price=0.92, shares=10))
    md.set_book(make_book("c1-Y", bids=[(0.90, 100)], asks=[(0.91, 100)]))
    pb.portfolio()
    r = pb.place(PlannedOrder("c1-Y", "c1", "SELL", 0.95, 10, strategy="demo"))
    assert r.ok
    md.set_book(make_book("c1-Y", bids=[(0.96, 100)], asks=[(0.97, 100)]))
    pf = pb.portfolio()
    assert not pf.positions and pf.cash_usd == pytest.approx(100 - 9.2 + 9.5)


def test_settles_on_resolution(tmp_path):
    md = demo_world()
    pb = paper(tmp_path, md)
    pb.place(buy(price=0.92, shares=10))
    md.set_book(make_book("c1-Y", bids=[(0.90, 100)], asks=[(0.91, 100)]))
    pb.portfolio()
    pb.place(buy(price=0.90, shares=5))  # still resting when the market resolves
    md.resolve("c1", "c1-Y")
    pf = pb.portfolio()
    assert not pf.positions and not pf.open_orders
    assert pf.cash_usd == pytest.approx(100 - 9.2 + 10)
    assert any("resuelto" in e for e in pb.events)


def test_fifty_fifty_payout(tmp_path):
    md = demo_world()
    pb = paper(tmp_path, md)
    pb.place(buy(price=0.92, shares=10))
    md.set_book(make_book("c1-Y", bids=[(0.90, 100)], asks=[(0.91, 100)]))
    pb.portfolio()
    md.resolve("c1", None, payout=0.5)
    assert pb.portfolio().cash_usd == pytest.approx(100 - 9.2 + 5)


def test_gtd_expires(tmp_path):
    md = demo_world()
    pb = paper(tmp_path, md)
    pb.place(buy(time_in_force="GTD", expires=FAKE_NOW + timedelta(minutes=10)))
    md.advance(minutes=11)
    assert pb.portfolio().open_orders == ()


def test_taker_order_sweeps_with_fee(tmp_path):
    md = demo_world()
    from dataclasses import replace

    md.set_market(replace(md.market("c1"), fees=replace(md.market("c1").fees, taker_rate=0.05)))
    pb = paper(tmp_path, md)
    r = pb.place(buy(price=0.93, shares=10, post_only=False))
    assert r.ok and r.filled_shares == 10 and r.status == "matched"
    fee = 10 * 0.05 * 0.93 * 0.07
    assert pb.portfolio().cash_usd == pytest.approx(100 - 9.3 - fee)


def test_state_persists_atomically_and_reloads(tmp_path):
    md = demo_world()
    pb = paper(tmp_path, md)
    pb.place(buy())
    data = json.loads((tmp_path / "paper.json").read_text(encoding="utf-8"))
    assert data["ledger"]["orders"][0]["order_id"] == "paper-1"
    again = paper(tmp_path, md)
    assert again.portfolio().open_orders[0].order_id == "paper-1"
    assert again.cancel("paper-1") and not again.cancel("paper-1")


def test_no_persist_mode_writes_nothing(tmp_path):
    pb = paper(tmp_path, persist=False)
    pb.place(buy())
    assert not (tmp_path / "paper.json").exists()


def test_corrupt_state_is_an_error_not_a_reset(tmp_path):
    (tmp_path / "paper.json").write_text("{roto", encoding="utf-8")
    with pytest.raises(PaperStateError):
        paper(tmp_path)


# -------------------------------------------------------------------------------- fake + dry


def test_fake_broker_partial_fill_and_foreign_orders():
    md = demo_world()
    fb = FakeBroker(cash=50, market_data=md, open_orders=[order("x", "c1-Y", "BUY", 0.80, 10, strategy="")])
    assert fb.portfolio().free_cash_usd == pytest.approx(42)
    r = fb.place(buy())
    fb.fill(r.order_id, 4)
    pf = fb.portfolio()
    assert pf.positions["c1-Y"].shares == 4
    assert {o.order_id: o.shares for o in pf.open_orders} == {"x": 10, r.order_id: 6}


def test_dry_broker_never_sends(tmp_path):
    inner = FakeBroker(market_data=demo_world())
    d = DryBroker(inner)
    assert d.place(buy()).status == "dry" and d.cancel("x")
    assert inner.calls == []
    d.portfolio()
    assert inner.calls == ["portfolio"]
