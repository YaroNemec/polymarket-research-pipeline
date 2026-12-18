"""Deterministic venue for tests and demos: FakeMarketData and FakeBroker.

Realistic on purpose, like the fake exchange of Midas for Binance: it rejects what Polymarket
rejects (tick, minimum size, balance, post-only crossing), supports partial fills driven by
the test, and lets a test inject failures (a rejection or an exception) per order. No clock,
no network, no randomness: same calls, same results.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Mapping, Sequence

from pmidas.models import (
    BookLevel,
    FeeSchedule,
    Market,
    Mode,
    OpenOrder,
    OrderBook,
    OrderResult,
    Outcome,
    PlannedOrder,
    Portfolio,
)
from pmidas.venue.ledger import Holding, Ledger, LedgerOrder

FAKE_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------------- builders


def binary_market(
    cid: str,
    *,
    question: str | None = None,
    yes: str | None = None,
    no: str | None = None,
    end: datetime | None = None,
    event_id: str | None = None,
    category: str | None = None,
    tick: float = 0.01,
    min_size: float = 5.0,
    taker_rate: float = 0.0,
    neg_risk: bool = False,
    volume_usd: float = 50_000.0,
    liquidity_usd: float | None = 10_000.0,
    accepting_orders: bool = True,
    closed: bool = False,
) -> Market:
    """A Yes/No market with token ids `<cid>-Y` and `<cid>-N` unless given."""
    return Market(
        condition_id=cid, question=question or f"Will {cid} happen?", slug=cid,
        outcomes=(Outcome(yes or f"{cid}-Y", "Yes"), Outcome(no or f"{cid}-N", "No")),
        event_id=event_id, category=category, end_time=end, accepting_orders=accepting_orders,
        closed=closed, neg_risk=neg_risk, tick_size=tick, min_order_size=min_size,
        fees=FeeSchedule(taker_rate=taker_rate), volume_usd=volume_usd, liquidity_usd=liquidity_usd,
    )


def make_book(
    token_id: str,
    bids: Iterable[tuple[float, float]] = (),
    asks: Iterable[tuple[float, float]] = (),
    *,
    ts: datetime = FAKE_NOW,
    tick: float = 0.01,
    min_size: float = 5.0,
) -> OrderBook:
    """Book from (price, size) pairs; sorts bids high->low and asks low->high."""
    b = tuple(BookLevel(p, s) for p, s in sorted(bids, key=lambda x: -x[0]))
    a = tuple(BookLevel(p, s) for p, s in sorted(asks, key=lambda x: x[0]))
    return OrderBook(token_id, b, a, ts, tick_size=tick, min_order_size=min_size)


# ------------------------------------------------------------------------------- market data


class FakeMarketData:
    """MarketData from dicts. `markets()` returns only tradable ones, like the real adapter."""

    def __init__(self, markets: Sequence[Market] = (), books: Mapping[str, OrderBook] | None = None,
                 now: datetime = FAKE_NOW):
        self._markets: dict[str, Market] = {m.condition_id: m for m in markets}
        self._books: dict[str, OrderBook] = dict(books or {})
        self._now = now
        self.calls: list[tuple[str, object]] = []
        self.fail_markets: Exception | None = None

    def now(self) -> datetime:
        return self._now

    def markets(self) -> list[Market]:
        self.calls.append(("markets", None))
        if self.fail_markets is not None:
            raise self.fail_markets
        return [m for m in self._markets.values() if m.active and not m.closed and m.accepting_orders]

    def market(self, condition_id: str) -> Market | None:
        self.calls.append(("market", condition_id))
        return self._markets.get(condition_id)

    def books(self, token_ids: Sequence[str]) -> dict[str, OrderBook]:
        self.calls.append(("books", tuple(token_ids)))
        return {t: self._books[t] for t in token_ids if t in self._books}

    # test controls -----------------------------------------------------------------------

    def set_market(self, market: Market) -> None:
        self._markets[market.condition_id] = market

    def set_book(self, book: OrderBook) -> None:
        self._books[book.token_id] = book

    def drop_book(self, token_id: str) -> None:
        self._books.pop(token_id, None)

    def advance(self, **delta: float) -> None:
        self._now += timedelta(**delta)

    def resolve(self, condition_id: str, winner_token: str | None, *, payout: float | None = None) -> None:
        """Resolve a market: the winner pays 1, the rest 0; or every outcome pays `payout` (50-50)."""
        m = self._markets[condition_id]
        outs = tuple(
            replace(o, winner=None if payout is not None else (o.token_id == winner_token), payout=payout)
            for o in m.outcomes
        )
        self._markets[condition_id] = replace(m, outcomes=outs, closed=True, accepting_orders=False)


# -------------------------------------------------------------------------------------- broker

FailHook = Callable[[PlannedOrder], "str | Exception | None"]


class FakeBroker:
    """Ledger-backed broker. Orders rest until the test calls `fill`; nothing fills by itself.

    `cash` is the whole collateral balance, including what `open_orders` (BUY) reserve.

    `fail(order)` may return an error string (venue rejection, ok=False) or an exception
    instance (raised, as a network failure would). `cancel_fails` lists ids whose cancel fails.
    """

    def __init__(
        self,
        *,
        cash: float = 1000.0,
        positions: Mapping[str, tuple[str, float, float]] | None = None,  # token -> (cid, shares, avg)
        open_orders: Sequence[OpenOrder] = (),
        market_data: FakeMarketData | None = None,
        mode: Mode = "paper",
        fail: FailHook | None = None,
        cancel_fails: Iterable[str] = (),
        now: datetime = FAKE_NOW,
    ):
        self.mode = mode
        self.md = market_data
        self.ledger = Ledger(cash=cash)
        for token, (cid, shares, avg) in (positions or {}).items():
            self.ledger.holdings[token] = Holding(cid, shares, avg)
        for o in open_orders:  # resting orders from before (strategy "" = not placed by pmidas)
            self.ledger.orders[o.order_id] = LedgerOrder(o.order_id, o.token_id, o.condition_id, o.side, o.price,
                                                         o.shares, o.shares, o.created, o.strategy)
        self.fail = fail
        self.cancel_fails = set(cancel_fails)
        self._now = now
        self.placed: list[PlannedOrder] = []
        self.cancelled: list[str] = []
        self.calls: list[str] = []

    def now(self) -> datetime:
        return self.md.now() if self.md else self._now

    def portfolio(self) -> Portfolio:
        self.calls.append("portfolio")
        return self.ledger.portfolio(self.now())

    def place(self, order: PlannedOrder) -> OrderResult:
        self.calls.append("place")
        self.placed.append(order)
        if self.fail is not None:
            err = self.fail(order)
            if isinstance(err, Exception):
                raise err
            if err:
                return OrderResult(order, ok=False, status="rejected", error=err)
        market = self.md.market(order.condition_id) if self.md else None
        book = self.md.books([order.token_id]).get(order.token_id) if self.md else None
        tick = (book.tick_size if book else None) or (market.tick_size if market else 0.01)
        min_size = (book.min_order_size if book else None) or (market.min_order_size if market else 5.0)
        if market is not None and (market.closed or not market.accepting_orders):
            return OrderResult(order, ok=False, status="rejected", error="market_not_ready: mercado cerrado")
        err = self.ledger.check(order, tick=tick, min_size=min_size, book=book)
        if err:
            return OrderResult(order, ok=False, status="rejected", error=err)
        lo = self.ledger.add(order, self.now(), prefix="fake")
        return OrderResult(order, ok=True, order_id=lo.order_id, status="live")

    def cancel(self, order_id: str) -> bool:
        self.calls.append("cancel")
        self.cancelled.append(order_id)
        if order_id in self.cancel_fails:
            return False
        return self.ledger.cancel(order_id)

    # test controls -----------------------------------------------------------------------

    def fill(self, order_id: str, shares: float | None = None, price: float | None = None) -> float:
        """Fill (part of) a resting order at its own price unless `price` is given."""
        o = self.ledger.orders[order_id]
        return self.ledger.fill(order_id, o.shares if shares is None else shares, o.price if price is None else price)
