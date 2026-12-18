"""LiveBroker against a MOCK client only. Never the SDK client, never the network, never os.environ.

The arming check reads a mapping passed by the test (`environ=`), so no test ever puts
PMIDAS_LIVE=1 in the process environment.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from polymarket import PolymarketError

from pmidas.config import Secrets
from pmidas.models import PlannedOrder
from pmidas.venue.live import LiveBroker, LiveConfigError, LiveCredentials, LiveNotArmed, price_str, size_str

ARMED = {"PMIDAS_LIVE": "1"}
CREDS = LiveCredentials(private_key="0xmock", wallet="0xwallet")


class VenueError(PolymarketError):
    def __init__(self, msg, *, status=None, code=None, restriction=None):
        Exception.__init__(self, msg)
        self.status, self.code, self.restriction = status, code, restriction


class MockClient:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.place_response = SimpleNamespace(ok=True, order_id="0xabc", status="live",
                                              making_amount=Decimal("0"), taking_amount=Decimal("0"))
        self.place_error: Exception | None = None
        self.cancel_response = SimpleNamespace(canceled=("0xabc",), not_canceled={})
        self.cancel_error: Exception | None = None

    def get_balance_allowance(self, **kw):
        self.calls.append(("get_balance_allowance", kw))
        return SimpleNamespace(balance=12_500_000, allowances={})

    def list_positions(self, **kw):
        self.calls.append(("list_positions", kw))
        return [SimpleNamespace(asset_id="tok1", condition_id="0xc1", current_size=Decimal("20"), avg_price=Decimal("0.4")),
                SimpleNamespace(asset_id="tok2", condition_id="0xc2", current_size=Decimal("0"), avg_price=Decimal("0.1"))]

    def list_open_orders(self, **kw):
        self.calls.append(("list_open_orders", kw))
        return [SimpleNamespace(id="0xo1", asset_id="tok1", condition_id="0xc1", side="BUY", price=Decimal("0.35"),
                                original_size=Decimal("10"), size_matched=Decimal("4"),
                                created_at=datetime(2026, 12, 11, tzinfo=timezone.utc))]

    def place_limit_order(self, **kw):
        self.calls.append(("place_limit_order", kw))
        if self.place_error:
            raise self.place_error
        return self.place_response

    def cancel_order(self, **kw):
        self.calls.append(("cancel_order", kw))
        if self.cancel_error:
            raise self.cancel_error
        return self.cancel_response

    def get_closed_only_mode(self):
        return False


def broker(client=None):
    client = client or MockClient()
    return LiveBroker(CREDS, client_factory=lambda _c: client, environ=ARMED), client


def po(**kw):
    base = dict(token_id="tok1", condition_id="0xc1", side="BUY", price=0.92, shares=10.0, strategy="demo")
    return PlannedOrder(**{**base, **kw})


def test_refuses_without_the_arming_variable():
    assert os.environ.get("PMIDAS_LIVE") is None  # conftest guarantees it
    with pytest.raises(LiveNotArmed):
        LiveBroker(CREDS, client_factory=lambda _c: MockClient())
    with pytest.raises(LiveNotArmed):
        LiveBroker(CREDS, client_factory=lambda _c: MockClient(), environ={"PMIDAS_LIVE": "true"})


def test_client_is_created_lazily():
    made = []
    b = LiveBroker(CREDS, client_factory=lambda c: made.append(c) or MockClient(), environ=ARMED)
    assert made == []
    b.portfolio()
    assert made == [CREDS]


def test_portfolio_mapping():
    b, _ = broker()
    pf = b.portfolio()
    assert pf.cash_usd == 12.5
    assert list(pf.positions) == ["tok1"] and pf.positions["tok1"].shares == 20
    (o,) = pf.open_orders
    assert o.order_id == "0xo1" and o.shares == 6 and o.price == 0.35 and o.strategy == ""


def test_place_post_only_gtc():
    b, c = broker()
    r = b.place(po())
    assert r.ok and r.order_id == "0xabc" and r.status == "live" and r.filled_shares == 0
    name, kw = c.calls[-1]
    assert name == "place_limit_order"
    assert kw == {"asset_id": "tok1", "side": "BUY", "price": "0.92", "size": "10.00", "post_only": True,
                  "expiration": None}


def test_place_gtd_adds_the_venue_minute():
    b, c = broker()
    exp = datetime.now(timezone.utc) + timedelta(minutes=30)
    assert b.place(po(time_in_force="GTD", expires=exp)).ok
    assert c.calls[-1][1]["expiration"] == int(exp.timestamp()) + 60
    soon = datetime.now(timezone.utc) + timedelta(minutes=1)
    r = b.place(po(time_in_force="GTD", expires=soon))
    assert not r.ok and "3 minutos" in r.error


def test_only_limit_orders():
    b, c = broker()
    r = b.place(po(time_in_force="FOK"))
    assert not r.ok and not any(n == "place_limit_order" for n, _ in c.calls)


def test_rejection_and_venue_errors_become_results():
    b, c = broker()
    c.place_response = SimpleNamespace(ok=False, code="post_only_would_cross", message="crosses book")
    r = b.place(po())
    assert not r.ok and r.error.startswith("post_only_would_cross")
    c.place_error = VenueError("restarting", status=425, restriction="restarting")
    r = b.place(po())
    assert not r.ok and r.status == "error" and "restarting" in r.error and "425" in r.error


def test_bugs_are_not_swallowed():
    b, c = broker()
    c.place_error = KeyError("bug")
    with pytest.raises(KeyError):
        b.place(po())


def test_matched_fill_amounts():
    b, c = broker()
    c.place_response = SimpleNamespace(ok=True, order_id="0xm", status="matched",
                                       making_amount=Decimal("9.2"), taking_amount=Decimal("10"))
    assert b.place(po(post_only=False)).filled_shares == 10


def test_cancel():
    b, c = broker()
    assert b.cancel("0xabc")
    c.cancel_response = SimpleNamespace(canceled=(), not_canceled={"0xabc": "already matched"})
    assert not b.cancel("0xabc")
    c.cancel_error = VenueError("rate limited", status=429)
    assert not b.cancel("0xabc")


def test_credentials_from_secrets_never_leak():
    with pytest.raises(LiveConfigError) as e:
        LiveCredentials.from_secrets(Secrets({"POLYMARKET_PRIVATE_KEY": "0xsecret"}))
    assert "POLYMARKET_WALLET_ADDRESS" in str(e.value) and "0xsecret" not in str(e.value)
    with pytest.raises(LiveConfigError):
        LiveCredentials.from_secrets(Secrets({"POLYMARKET_PRIVATE_KEY": "0xk", "POLYMARKET_WALLET_ADDRESS": "0xw",
                                              "POLYMARKET_RELAYER_API_KEY": "r"}))
    creds = LiveCredentials.from_secrets(Secrets({"POLYMARKET_PRIVATE_KEY": "0xsecret",
                                                  "POLYMARKET_WALLET_ADDRESS": "0xw"}))
    assert "0xsecret" not in repr(creds)


def test_default_factory_is_blocked_in_tests():
    b = LiveBroker(CREDS, environ=ARMED)
    with pytest.raises(AssertionError):
        b.portfolio()


def test_number_formatting():
    assert price_str(0.92) == "0.92" and price_str(0.5) == "0.5" and price_str(0.001) == "0.001"
    assert size_str(10) == "10.00" and size_str(13.339) == "13.33"
