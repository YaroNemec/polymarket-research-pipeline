"""Fees and net edge. Pure.

Polymarket charges takers `shares * rate * (p * (1 - p)) ** exponent` and makers nothing today
(docs/polymarket-api/pages/trading__fees.md). Rate and exponent come per market in `Market.fees`.
Every edge in this system is measured AFTER fees, per share, in dollars: a 0.02 edge means
the leaf expects 2 cents per share more than it pays, fees included.

Tick helpers live here too because every price that reaches the venue must sit on the
market tick, and rounding the wrong way is how a "max price" gets exceeded by half a cent.
"""

from __future__ import annotations

import math

from pmidas.models import EPS, FeeSchedule, Market, Side

PRICE_DECIMALS = 6  # enough for ticks down to 0.0001 without float noise


def fee_per_share(fees: FeeSchedule, price: float, *, maker: bool) -> float:
    return fees.maker_fee(1.0, price) if maker else fees.taker_fee(1.0, price)


def taker_fee(market: Market, shares: float, price: float) -> float:
    return market.fees.taker_fee(shares, price)


def net_edge(side: Side, fair: float, price: float, fees: FeeSchedule, *, maker: bool) -> float:
    """Expected profit per share after fees. BUY: fair - price - fee. SELL: price - fee - fair."""
    fee = fee_per_share(fees, price, maker=maker)
    return fair - price - fee if side == "BUY" else price - fee - fair


# ------------------------------------------------------------------------------------- ticks


def floor_to_tick(price: float, tick: float) -> float:
    return round(math.floor(price / tick + EPS) * tick, PRICE_DECIMALS)


def ceil_to_tick(price: float, tick: float) -> float:
    return round(math.ceil(price / tick - EPS) * tick, PRICE_DECIMALS)


def on_tick(price: float, tick: float) -> bool:
    return abs(price / tick - round(price / tick)) < 1e-6


def max_buy_price(fair: float, min_edge: float, fees: FeeSchedule, tick: float, *, maker: bool) -> float:
    """Highest price on the tick that still leaves `min_edge` per share after fees; 0 if none.

    price + fee(price) grows with price on [0, 1] for any rate <= 1, so walking down from the
    first candidate finds the answer in a step or two.
    """
    p = floor_to_tick(min(fair - min_edge, 1.0 - tick), tick)
    while p >= tick - EPS:
        if net_edge("BUY", fair, p, fees, maker=maker) >= min_edge - EPS:
            return p
        p = round(p - tick, PRICE_DECIMALS)
    return 0.0


def min_sell_price(fair: float, min_edge: float, fees: FeeSchedule, tick: float, *, maker: bool) -> float:
    """Lowest price on the tick where selling beats holding by `min_edge` after fees; 1 if none."""
    p = ceil_to_tick(max(fair + min_edge, tick), tick)
    while p <= 1.0 - tick + EPS:
        if net_edge("SELL", fair, p, fees, maker=maker) >= min_edge - EPS:
            return p
        p = round(p + tick, PRICE_DECIMALS)
    return 1.0


def kelly_fraction(fair: float, cost: float) -> float:
    """Full-Kelly fraction of bankroll for a share that pays 1 with probability `fair`.

    Buying at all-in `cost` (price plus fee): win (1 - cost)/cost per dollar with prob q,
    lose the dollar otherwise, so f* = (q - cost) / (1 - cost). Never negative.
    """
    if cost <= 0 or cost >= 1:
        return 0.0
    return max((fair - cost) / (1.0 - cost), 0.0)
