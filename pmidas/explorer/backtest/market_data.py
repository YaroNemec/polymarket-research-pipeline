"""HistoricalMarketData: the `venue.base.MarketData` protocol at a simulated clock.

What it shows at simulated time `now` is only what was known then:
- `markets()`: markets with start <= now < closed_time, as their open views (no closed time,
  winner, payout, resolution status, liquidity; a constant placeholder volume). Outcome prices
  are None in the universe (filling 30 000 of them per step would dominate the run): leaves
  read prices from the books, as the existing ones do. Markets handed to the strategy in the
  snapshot do carry the last known price (`with_prices`).
- `books()`: a SYNTHETIC book per token, built from the last tradable price known at `now`
  (`HistoricalData.last_known`): ask = price + half-spread rounded UP and bid = price -
  half-spread rounded DOWN to Polymarket's tick (0.01, or 0.001 beyond 4c/96c; the same rule
  as evaluation.buy_cost), `levels` levels of `depth` shares each. A price older than
  `max_price_age` gives no book (no fresh trading, no quote).
- `market(cid)`: the open view while it trades; closed (not accepting orders) from closed_time;
  resolved, with winner and payout, from closed_time + `resolution_delay`.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Sequence

from pmidas.explorer.backtest.data import HistoricalData, MarketRecord, to_dt, to_s
from pmidas.explorer.evaluation import MAX_ASK
from pmidas.models import BookLevel, Market, OrderBook

__all__ = ["BookModel", "HistoricalMarketData", "dynamic_tick", "synthetic_book"]

PRICE_DECIMALS = 6


@dataclass(frozen=True, slots=True)
class BookModel:
    half_spread: float = 0.01  # dollars per share between the history price and each side
    depth: float = 200.0  # shares per level (and the most a maker order fills per step)
    levels: int = 3
    max_price_age: timedelta = timedelta(days=2)

    def __post_init__(self) -> None:
        if not 0 <= self.half_spread < 0.5:
            raise ValueError("el medio spread debe estar en [0, 0.5)")
        if self.depth <= 0 or self.levels < 1:
            raise ValueError("la profundidad y los niveles deben ser positivos")


def dynamic_tick(price: float) -> float:
    """Polymarket's tick: 0.001 beyond 4c/96c, 0.01 elsewhere (as evaluation.buy_cost)."""
    return 0.001 if price > 0.96 or price < 0.04 else 0.01


def _ask_of(price: float, half_spread: float) -> float:
    raw = price + half_spread
    tick = dynamic_tick(raw)
    return min(round(math.ceil(round(raw / tick, 6)) * tick, PRICE_DECIMALS), MAX_ASK)


def synthetic_book(token_id: str, price: float, now: datetime, model: BookModel, *,
                   min_order_size: float = 5.0) -> OrderBook:
    """Book around a history price: never better for us than price -/+ the half-spread."""
    ask = _ask_of(price, model.half_spread)
    bid = round(1.0 - _ask_of(1.0 - price, model.half_spread), PRICE_DECIMALS)  # mirror: rounds DOWN
    tick = min(dynamic_tick(price + model.half_spread), dynamic_tick(price - model.half_spread))
    if ask - bid < tick - 1e-9:  # zero half-spread on a price that sits on the tick
        ask = round(bid + tick, PRICE_DECIMALS)
    asks = tuple(BookLevel(round(ask + k * tick, PRICE_DECIMALS), model.depth) for k in range(model.levels)
                 if ask + k * tick < 1.0 - 1e-9)
    bids = tuple(BookLevel(round(bid - k * tick, PRICE_DECIMALS), model.depth) for k in range(model.levels)
                 if bid - k * tick > 1e-9)
    return OrderBook(token_id, bids, asks, now, tick_size=tick, min_order_size=min_order_size)


class HistoricalMarketData:
    """MarketData over HistoricalData. `set_now` moves the clock; it only goes forward cheaply."""

    def __init__(self, data: HistoricalData, model: BookModel = BookModel(),
                 resolution_delay: timedelta = timedelta(hours=6)) -> None:
        self.data, self.model = data, model
        self.delay_s = int(resolution_delay.total_seconds())
        self._by_start = sorted(data.markets, key=lambda m: (m.start, m.idx))
        self._now = to_s(data.start)
        self._reset()

    # ------------------------------------------------------------------------------- clock

    def _reset(self) -> None:
        self._next = 0
        self._active: dict[str, MarketRecord] = {}
        self._closing: list[tuple[int, int, str]] = []
        self._advance(self._now)

    def _advance(self, now: int) -> None:
        while self._next < len(self._by_start) and self._by_start[self._next].start <= now:
            m = self._by_start[self._next]
            self._next += 1
            if m.close > now:
                self._active[m.condition_id] = m
                heapq.heappush(self._closing, (m.close, m.idx, m.condition_id))
        while self._closing and self._closing[0][0] <= now:
            _, _, cid = heapq.heappop(self._closing)
            self._active.pop(cid, None)

    def set_now(self, now: datetime) -> None:
        s = to_s(now)
        if s < self._now:
            self._now = s
            self._reset()
        else:
            self._now = s
            self._advance(s)

    def now(self) -> datetime:
        return to_dt(self._now)

    @property
    def now_s(self) -> int:
        return self._now

    # ----------------------------------------------------------------------------- reading

    def markets(self) -> list[Market]:
        """Tradable universe now, in order of listing (start time)."""
        return [m.open_view for m in self._active.values()]

    def market(self, condition_id: str) -> Market | None:
        m = self.data.by_cid.get(condition_id)
        if m is None or self._now < m.start:
            return None
        return self.view(m)

    def view(self, m: MarketRecord) -> Market:
        if self._now < m.close:
            return m.open_view
        closed = replace(m.open_view, closed=True, active=False, accepting_orders=False, closed_time=to_dt(m.close))
        if self._now < m.close + self.delay_s:
            return closed
        outcomes = tuple(replace(o, winner=_winner(m.payout(o.token_id)), payout=_split(m.payout(o.token_id)))
                         for o in closed.outcomes)
        return replace(closed, outcomes=outcomes)

    def is_settled(self, m: MarketRecord) -> bool:
        return self._now >= m.close + self.delay_s

    def is_open(self, m: MarketRecord) -> bool:
        return m.start <= self._now < m.close

    def last_price(self, token_id: str, *, fresh: bool = True) -> float | None:
        """Last tradable price known now (None if stale when `fresh`)."""
        age = self.model.max_price_age.total_seconds() if fresh else None
        hit = self.data.last_known(token_id, self._now, age)
        return None if hit is None else hit[0]

    def books(self, token_ids: Sequence[str]) -> dict:
        out = {}
        now = self.now()
        for t in token_ids:
            hit = self.data.by_token.get(t)
            if hit is None or not self.is_open(hit[0]):
                continue
            p = self.last_price(t)
            if p is None:
                continue
            out[t] = synthetic_book(t, p, now, self.model, min_order_size=hit[0].open_view.min_order_size)
        return out

    def with_prices(self, market: Market) -> Market:
        """The market with each outcome's last known price filled in (what a live adapter shows)."""
        outs = tuple(replace(o, price=self.last_price(o.token_id)) if o.price is None and o.winner is None else o
                     for o in market.outcomes)
        return replace(market, outcomes=outs)


def _winner(payout: float) -> bool | None:
    if payout >= 1.0 - 1e-9:
        return True
    if payout <= 1e-9:
        return False
    return None  # split resolutions: the payout says it, `winner` stays unknown (as the venue does)


def _split(payout: float) -> float | None:
    return None if payout >= 1.0 - 1e-9 or payout <= 1e-9 else payout
