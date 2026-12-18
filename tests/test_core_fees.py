from __future__ import annotations

import pytest

from pmidas.core.fees import (ceil_to_tick, fee_per_share, floor_to_tick, kelly_fraction, max_buy_price,
                              min_sell_price, net_edge, on_tick)
from pmidas.models import FeeSchedule

SPORTS = FeeSchedule(taker_rate=0.05)


def test_fee_formula_matches_docs():
    # 100 shares at 0.50 with rate 0.05: 100 * 0.05 * 0.5 * 0.5 = 1.25
    assert SPORTS.taker_fee(100, 0.5) == pytest.approx(1.25)
    assert fee_per_share(SPORTS, 0.5, maker=True) == 0.0
    assert fee_per_share(SPORTS, 0.5, maker=False) == pytest.approx(0.0125)


def test_net_edge_buy_and_sell():
    assert net_edge("BUY", 0.97, 0.93, SPORTS, maker=True) == pytest.approx(0.04)
    assert net_edge("BUY", 0.97, 0.93, SPORTS, maker=False) == pytest.approx(0.04 - 0.05 * 0.93 * 0.07)
    assert net_edge("SELL", 0.50, 0.60, FeeSchedule(), maker=True) == pytest.approx(0.10)


def test_ticks():
    assert floor_to_tick(0.937, 0.01) == 0.93
    assert ceil_to_tick(0.931, 0.01) == 0.94
    assert floor_to_tick(0.93, 0.01) == 0.93  # float noise does not push it down
    assert on_tick(0.93, 0.01) and not on_tick(0.935, 0.01)
    assert on_tick(0.935, 0.001)


def test_max_buy_price_respects_edge_after_fees():
    p = max_buy_price(0.97, 0.02, SPORTS, 0.01, maker=False)
    assert net_edge("BUY", 0.97, p, SPORTS, maker=False) >= 0.02
    assert net_edge("BUY", 0.97, round(p + 0.01, 2), SPORTS, maker=False) < 0.02
    assert max_buy_price(0.97, 0.02, FeeSchedule(), 0.01, maker=True) == 0.95
    assert max_buy_price(0.01, 0.02, FeeSchedule(), 0.01, maker=True) == 0.0  # no price works


def test_min_sell_price():
    assert min_sell_price(0.50, 0.0, FeeSchedule(), 0.01, maker=True) == 0.50
    assert min_sell_price(0.995, 0.02, FeeSchedule(), 0.01, maker=True) == 1.0  # none: never sell


def test_kelly_fraction():
    assert kelly_fraction(0.6, 0.5) == pytest.approx(0.2)
    assert kelly_fraction(0.5, 0.6) == 0.0  # no edge, no bet
