"""BacktestBroker: the `venue.base.Broker` protocol over history, on the venue's own Ledger.

It shares `venue.ledger.Ledger` with PaperBroker and FakeBroker, so it rejects what the CLOB
rejects (tick, minimum size, balance, post-only crossing) and moves cash the same way. What
differs from PaperBroker is where fills come from, because here there are no real books:

- Maker (post-only, resting) orders fill only when a price that became known AFTER the order
  was placed, from a bucket that started after it was placed, goes THROUGH the limit by at
  least one tick: a BUY at L needs a later price <= L - tick, a SELL at L one >= L + tick.
  Touching L is not enough (we would be behind the queue) and nothing fills in the step the
  order is placed. Each point is used once per order. At most `depth` shares fill per token,
  side and step. The fill is at L and pays the maker fee (0 today).
- Taker orders (not post-only, used only by the engine's "taker" research mode) sweep the
  synthetic book at once: they pay the ask, level by level, plus the taker fee
  `shares * rate * (p (1 - p)) ** exponent` of the market's FeeSchedule. FAK/FOK rests nothing.
- At closed_time every open order of the market is cancelled (the venue stops matching); at
  closed_time + resolution delay holdings are redeemed at their payout (1/0 or a split).

Every fill and redemption is kept in `fills` / `settlements` for the metrics.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime

from pmidas.explorer.backtest.data import to_s
from pmidas.explorer.backtest.market_data import HistoricalMarketData, dynamic_tick
from pmidas.models import EPS, OrderResult, PlannedOrder, Portfolio
from pmidas.venue.ledger import Ledger

__all__ = ["BacktestBroker", "Fill", "Settlement"]


@dataclass(frozen=True, slots=True)
class Fill:
    t: datetime
    token_id: str
    condition_id: str
    side: str
    shares: float
    price: float
    fee: float
    kind: str  # maker | taker
    strategy: str = ""


@dataclass(frozen=True, slots=True)
class Settlement:
    t: datetime
    token_id: str
    condition_id: str
    shares: float
    payout: float  # per share

    @property
    def value(self) -> float:
        return self.shares * self.payout


class BacktestBroker:
    mode = "paper"

    def __init__(self, md: HistoricalMarketData, *, cash: float) -> None:
        self.md = md
        self.ledger = Ledger(cash=cash)
        self.fills: list[Fill] = []
        self.settlements: list[Settlement] = []
        self.placed = 0
        self.rejected: dict[str, int] = defaultdict(int)
        self._checked: dict[str, int] = {}  # order id -> last time (s) its fills were checked
        self._advanced: int | None = None

    # --------------------------------------------------------------------------- Broker

    def portfolio(self) -> Portfolio:
        now = self.md.now()
        self.advance(now)
        return self.ledger.portfolio(now)

    def place(self, order: PlannedOrder) -> OrderResult:
        now = self.md.now()
        market = self.md.market(order.condition_id)
        if market is None or market.closed or not market.accepting_orders:
            self.rejected["market_not_ready"] += 1
            return OrderResult(order, ok=False, status="rejected", error="market_not_ready: el mercado no acepta órdenes")
        book = self.md.books([order.token_id]).get(order.token_id)
        tick = (book.tick_size if book else None) or market.tick_size
        min_size = (book.min_order_size if book else None) or market.min_order_size
        err = self.ledger.check(order, tick=tick, min_size=min_size, book=book)
        if err:
            self.rejected[err.split(":")[0]] += 1
            return OrderResult(order, ok=False, status="rejected", error=err)
        self.placed += 1
        filled, avg = 0.0, None
        if not order.post_only and book is not None:
            filled, avg_px = book.sweep(order.side, order.shares, limit=order.price)
            if order.time_in_force == "FOK" and filled + EPS < order.shares:
                return OrderResult(order, ok=False, status="rejected", error="fok_not_filled")
            if filled > EPS:
                fee = market.fees.taker_fee(filled, avg_px)
                self.ledger.trade(order.token_id, order.condition_id, order.side, filled, avg_px, fee)
                self.fills.append(Fill(now, order.token_id, order.condition_id, order.side, filled, avg_px, fee,
                                       "taker", order.strategy))
                avg = avg_px
        rest = order.shares - filled
        if rest > EPS and order.time_in_force in ("GTC", "GTD"):
            lo = self.ledger.add(replace(order, shares=rest), now, prefix="bt")
            self._checked[lo.order_id] = to_s(now)
            return OrderResult(order, ok=True, order_id=lo.order_id, status="live" if filled <= EPS else "matched",
                               filled_shares=filled, avg_price=avg)
        self.ledger.seq += 1
        return OrderResult(order, ok=True, order_id=f"bt-{self.ledger.seq}",
                           status="matched" if filled > EPS else "unmatched", filled_shares=filled, avg_price=avg)

    def cancel(self, order_id: str) -> bool:
        self._checked.pop(order_id, None)
        return self.ledger.cancel(order_id)

    # ----------------------------------------------------------------------- simulation

    def advance(self, now: datetime) -> None:
        """Expire, cancel at the close, fill what later prices went through, redeem."""
        s = to_s(now)
        if self._advanced == s:
            return
        self._advanced = s
        led = self.ledger
        for oid in led.expire(now):
            self._checked.pop(oid, None)
        data = self.data
        for oid, o in list(led.orders.items()):
            m = data.by_cid.get(o.condition_id)
            if m is not None and s >= m.close:
                self.cancel(oid)

        used: dict[tuple[str, str], float] = defaultdict(float)
        ordered = sorted(led.orders.values(),
                         key=lambda o: (o.token_id, o.side, -o.price if o.side == "BUY" else o.price, o.created))
        for o in ordered:
            after = self._checked.get(o.order_id, to_s(o.created))
            self._checked[o.order_id] = s
            pts = data.known_between(o.token_id, after, s, min_ts=to_s(o.created))
            if len(pts) == 0:
                continue
            tick = dynamic_tick(o.price)
            crossed = (pts.min() <= o.price - tick + EPS) if o.side == "BUY" else (pts.max() >= o.price + tick - EPS)
            if not crossed:
                continue
            avail = self.md.model.depth - used[(o.token_id, o.side)]
            take = min(avail, o.shares)
            if take <= EPS:
                continue
            m = data.by_cid.get(o.condition_id)
            fee = m.open_view.fees.maker_fee(take, o.price) if m else 0.0
            oid, side, price, token, cid, strat = o.order_id, o.side, o.price, o.token_id, o.condition_id, o.strategy
            filled = led.fill(oid, take, price, fee)
            used[(token, side)] += filled
            if oid not in led.orders:
                self._checked.pop(oid, None)
            self.fills.append(Fill(now, token, cid, side, filled, price, fee, "maker", strat))

        for cid in sorted({h.condition_id for h in led.holdings.values()}):
            m = data.by_cid.get(cid)
            if m is None or not self.md.is_settled(m):
                continue
            for token, h in list(led.holdings.items()):
                if h.condition_id == cid and h.shares > EPS:
                    self.settlements.append(Settlement(now, token, cid, h.shares, m.payout(token)))
            led.settle(cid, {m.yes_token: m.payout_yes, m.no_token: 1.0 - m.payout_yes})

    @property
    def data(self):
        return self.md.data
