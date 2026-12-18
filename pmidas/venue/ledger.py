"""An in-memory account that behaves like the venue: shared by FakeBroker and PaperBroker.

It enforces what the CLOB enforces (docs/polymarket-api/pages/concepts__order-lifecycle.md and
trading__place-orders.md), with the same rejection codes the SDK uses, so a plan that works
here does not fail for a silly reason in live:
- price on the tick and inside (0, 1); size at least the market minimum;
- BUY needs free collateral: balance minus what open buys reserve;
- SELL needs free shares: holding minus what open sells reserve;
- a post-only order that would cross the book is rejected (`post_only_would_cross`).

Cash follows the model's convention: `cash` INCLUDES what open buys reserve; a fill moves it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from pmidas.core.fees import on_tick
from pmidas.models import EPS, OpenOrder, OrderBook, PlannedOrder, Portfolio, Position, Side


@dataclass(slots=True)
class LedgerOrder:
    order_id: str
    token_id: str
    condition_id: str
    side: Side
    price: float
    shares: float  # remaining
    original: float
    created: datetime
    strategy: str = ""
    expires: datetime | None = None
    post_only: bool = True


@dataclass(slots=True)
class Holding:
    condition_id: str
    shares: float
    avg_price: float


@dataclass(slots=True)
class Ledger:
    cash: float
    holdings: dict[str, Holding] = field(default_factory=dict)
    orders: dict[str, LedgerOrder] = field(default_factory=dict)
    seq: int = 0
    fees_paid: float = 0.0

    # --------------------------------------------------------------------------- reserves

    def reserved_cash(self) -> float:
        return sum(o.price * o.shares for o in self.orders.values() if o.side == "BUY")

    def free_cash(self) -> float:
        return self.cash - self.reserved_cash()

    def free_shares(self, token_id: str) -> float:
        held = self.holdings[token_id].shares if token_id in self.holdings else 0.0
        return held - sum(o.shares for o in self.orders.values() if o.side == "SELL" and o.token_id == token_id)

    # -------------------------------------------------------------------------- validation

    def check(self, order: PlannedOrder, *, tick: float, min_size: float, book: OrderBook | None) -> str | None:
        """Rejection 'code: message' as the venue would give it, or None if acceptable."""
        if not 0.0 < order.price < 1.0:
            return f"invalid_price: {order.price:g} fuera de (0, 1)"
        if not on_tick(order.price, tick):
            return f"invalid_tick: {order.price:g} no es múltiplo de {tick:g}"
        if order.shares + EPS < min_size:
            return f"invalid_size: {order.shares:g} bajo el mínimo {min_size:g}"
        if order.post_only and book is not None:
            if order.side == "BUY" and book.best_ask is not None and order.price >= book.best_ask - EPS:
                return "post_only_would_cross: invalid post-only order: order crosses book"
            if order.side == "SELL" and book.best_bid is not None and order.price <= book.best_bid + EPS:
                return "post_only_would_cross: invalid post-only order: order crosses book"
        if order.side == "BUY" and order.notional_usd > self.free_cash() + 1e-9:
            return f"not_enough_balance: hace falta ${order.notional_usd:.2f} y hay ${self.free_cash():.2f} libres"
        if order.side == "SELL" and order.shares > self.free_shares(order.token_id) + EPS:
            return (f"not_enough_balance: vende {order.shares:g} acc y hay "
                    f"{max(self.free_shares(order.token_id), 0.0):g} libres")
        return None

    # ----------------------------------------------------------------------------- changes

    def add(self, order: PlannedOrder, now: datetime, *, prefix: str) -> LedgerOrder:
        self.seq += 1
        lo = LedgerOrder(f"{prefix}-{self.seq}", order.token_id, order.condition_id, order.side, order.price,
                         order.shares, order.shares, now, order.strategy or "pmidas", order.expires,
                         order.post_only)
        self.orders[lo.order_id] = lo
        return lo

    def fill(self, order_id: str, shares: float, price: float, fee: float = 0.0) -> float:
        """Fill `shares` of an open order at `price`, paying `fee` in collateral. Returns shares filled."""
        o = self.orders[order_id]
        shares = min(shares, o.shares)
        if shares <= EPS:
            return 0.0
        self.trade(o.token_id, o.condition_id, o.side, shares, price, fee)
        o.shares -= shares
        if o.shares <= EPS:
            del self.orders[order_id]
        return shares

    def trade(self, token_id: str, condition_id: str, side: Side, shares: float, price: float, fee: float) -> None:
        """Move cash and shares for a fill. BUY fees add to the spend; SELL fees come off the proceeds."""
        self.fees_paid += fee
        h = self.holdings.get(token_id)
        if side == "BUY":
            self.cash -= shares * price + fee
            if h is None:
                self.holdings[token_id] = Holding(condition_id, shares, price)
            else:
                h.avg_price = (h.shares * h.avg_price + shares * price) / (h.shares + shares)
                h.shares += shares
        else:
            self.cash += shares * price - fee
            if h is not None:
                h.shares -= shares
                if h.shares <= EPS:
                    del self.holdings[token_id]

    def cancel(self, order_id: str) -> bool:
        return self.orders.pop(order_id, None) is not None

    def expire(self, now: datetime) -> list[str]:
        gone = [oid for oid, o in self.orders.items() if o.expires is not None and o.expires <= now]
        for oid in gone:
            del self.orders[oid]
        return gone

    def settle(self, condition_id: str, payouts: Mapping[str, float]) -> float:
        """Redeem every holding of a resolved market and drop its open orders. Returns cash paid."""
        paid = 0.0
        for token, h in list(self.holdings.items()):
            if h.condition_id == condition_id:
                value = h.shares * payouts.get(token, 0.0)
                self.cash += value
                paid += value
                del self.holdings[token]
        for oid in [oid for oid, o in self.orders.items() if o.condition_id == condition_id]:
            del self.orders[oid]
        return paid

    # ------------------------------------------------------------------------------- views

    def portfolio(self, now: datetime) -> Portfolio:
        positions = {t: Position(t, h.condition_id, round(h.shares, 6), h.avg_price)
                     for t, h in self.holdings.items() if h.shares > EPS}
        orders = tuple(
            OpenOrder(o.order_id, o.token_id, o.condition_id, o.side, o.price, round(o.shares, 6), o.created,
                      o.strategy)
            for o in sorted(self.orders.values(), key=lambda o: (o.created, o.order_id))
        )
        return Portfolio(cash_usd=round(self.cash, 6), positions=positions, open_orders=orders, timestamp=now)

    # ------------------------------------------------------------------------- persistence

    def to_dict(self) -> dict[str, Any]:
        return {
            "cash": self.cash, "seq": self.seq, "fees_paid": self.fees_paid,
            "holdings": {t: {"condition_id": h.condition_id, "shares": h.shares, "avg_price": h.avg_price}
                         for t, h in self.holdings.items()},
            "orders": [{
                "order_id": o.order_id, "token_id": o.token_id, "condition_id": o.condition_id, "side": o.side,
                "price": o.price, "shares": o.shares, "original": o.original,
                "created": o.created.isoformat(), "strategy": o.strategy,
                "expires": o.expires.isoformat() if o.expires else None, "post_only": o.post_only,
            } for o in self.orders.values()],
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Ledger":
        led = cls(cash=float(d["cash"]), seq=int(d.get("seq", 0)), fees_paid=float(d.get("fees_paid", 0.0)))
        for t, h in d.get("holdings", {}).items():
            led.holdings[t] = Holding(h["condition_id"], float(h["shares"]), float(h["avg_price"]))
        for o in d.get("orders", []):
            led.orders[o["order_id"]] = LedgerOrder(
                o["order_id"], o["token_id"], o["condition_id"], o["side"], float(o["price"]), float(o["shares"]),
                float(o.get("original", o["shares"])), datetime.fromisoformat(o["created"]),
                o.get("strategy", "pmidas"), datetime.fromisoformat(o["expires"]) if o.get("expires") else None,
                bool(o.get("post_only", True)),
            )
        return led
