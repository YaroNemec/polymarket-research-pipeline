from __future__ import annotations

from conftest import demo_world, order

from pmidas.core.executor import execute
from pmidas.models import PlannedOrder
from pmidas.venue.fake import FakeBroker


def po(price=0.90, shares=10.0, token="c1-Y"):
    return PlannedOrder(token, "c1", "BUY", price, shares, strategy="s")


def test_dry_never_touches_the_broker():
    b = FakeBroker(market_data=demo_world())
    ex = execute(b, ["o1"], [po()], dry=True, max_order_usd=10, out=lambda _: None)
    assert not ex.sent and b.calls == []


def test_each_order_isolated():
    calls = {"n": 0}

    def fail(o):
        calls["n"] += 1
        if calls["n"] == 1:
            return RuntimeError("se cayó la red")
        if calls["n"] == 2:
            return "not_enough_balance: sin saldo"
        return None

    b = FakeBroker(market_data=demo_world(), fail=fail)
    ex = execute(b, [], [po(0.90, 10), po(0.90, 10), po(0.90, 10)], dry=False, max_order_usd=10, out=lambda _: None)
    assert [r.ok for r in ex.orders] == [False, False, True]
    assert "RuntimeError" in ex.orders[0].error and "not_enough_balance" in ex.orders[1].error
    assert not ex.ok and len(ex.failures) == 2


def test_cancels_first_and_isolated():
    md = demo_world()
    b = FakeBroker(market_data=md, open_orders=[order("o1", "c1-Y", "BUY", 0.80, 10), order("o2", "c1-Y", "BUY", 0.80, 10)],
                   cancel_fails=["o1"])
    ex = execute(b, ["o1", "o2"], [po()], dry=False, max_order_usd=10, out=lambda _: None)
    assert b.calls[:2] == ["cancel", "cancel"] and b.calls[2] == "place"
    assert [c.ok for c in ex.cancels] == [False, True]
    assert ex.orders[0].ok


def test_per_order_cap_is_the_last_defence():
    b = FakeBroker(market_data=demo_world())
    ex = execute(b, [], [po(0.90, 20)], dry=False, max_order_usd=10, out=lambda _: None)
    assert not ex.orders[0].ok and "place" not in b.calls
