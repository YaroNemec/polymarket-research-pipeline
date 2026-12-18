"""PaperBroker: simulated fills against the REAL books, conservative, state in state/paper.json.

Conservative on purpose, because paper results that are too good are how a bad strategy gets
promoted to live:
- A resting (maker) order fills only when the market moves THROUGH its price: a BUY at p
  fills when the best ask drops below p (a seller now offers less than our bid, so in reality
  they would have hit us first), a SELL at p when the best bid rises above p. Merely touching
  our price is not enough: in reality we would be behind the queue. The size filled is what
  crossed, never more; partial fills are normal.
- Fills are checked against the books seen at the start of each run, so moves that cross and
  come back between runs are missed (fewer fills, never more).
- Fees: makers pay the market's maker rate (0 today); a non-post-only order that crosses at
  placement sweeps the book as a taker and pays the taker fee.
- Settlement: when `MarketData.market()` reports a market resolved, holdings are redeemed at
  their payout (1/0, or the 50-50 / last-fair-price payout) and its open orders disappear.

The state is written atomically after every change. An unreadable state file is an error,
never a silent reset: that would erase the paper record.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from pmidas.core.exposure import is_resolved, payout
from pmidas.fsutil import write_json_atomic
from pmidas.models import EPS, Market, OrderResult, PlannedOrder, Portfolio
from pmidas.venue.base import MarketData
from pmidas.venue.ledger import Ledger

log = logging.getLogger(__name__)

STATE_VERSION = 1
HISTORY_KEEP = 1000


class PaperStateError(Exception):
    """state/paper.json exists but cannot be read."""


class PaperBroker:
    mode = "paper"

    def __init__(self, market_data: MarketData, *, state_path: Path | None, initial_cash: float,
                 persist: bool = True):
        self.md = market_data
        self.path = state_path
        self.persist = persist and state_path is not None
        self.initial_cash = initial_cash
        self.history: list[dict] = []
        self.events: list[str] = []  # what happened in this session, in Spanish, for the run output
        self._markets: dict[str, Market | None] = {}
        self.ledger = self._load()

    # --------------------------------------------------------------------------- state

    def _load(self) -> Ledger:
        if self.path is None or not self.path.exists():
            return Ledger(cash=self.initial_cash)
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self.initial_cash = float(data.get("initial_cash", self.initial_cash))
            self.history = list(data.get("history", []))
            return Ledger.from_dict(data["ledger"])
        except Exception as e:  # noqa: BLE001
            raise PaperStateError(
                f"{self.path} no se puede leer ({type(e).__name__}: {e}). No se reinicia solo: "
                f"revísalo, o muévelo a otro nombre para empezar una cartera de papel nueva."
            ) from e

    def _save(self) -> None:
        if not self.persist:
            return
        assert self.path is not None
        write_json_atomic(self.path, {
            "version": STATE_VERSION,
            "updated_utc": self.md.now().isoformat(timespec="seconds"),
            "initial_cash": self.initial_cash,
            "ledger": self.ledger.to_dict(),
            "history": self.history[-HISTORY_KEEP:],
        })

    def _log(self, now: datetime, kind: str, text: str, **data: object) -> None:
        self.events.append(text)
        self.history.append({"ts": now.isoformat(timespec="seconds"), "kind": kind, "text": text, **data})
        log.info("paper: %s", text)

    def _market(self, cid: str) -> Market | None:
        if cid not in self._markets:
            self._markets[cid] = self.md.market(cid)
        return self._markets[cid]

    # ------------------------------------------------------------------------ simulation

    def _advance(self, now: datetime) -> None:
        """Expire GTD orders, fill what the books crossed, settle resolved markets."""
        self._markets = {}
        for oid in self.ledger.expire(now):
            self._log(now, "expire", f"orden {oid} vencida (GTD)", order_id=oid)

        tokens = sorted({o.token_id for o in self.ledger.orders.values()})
        books = self.md.books(tokens) if tokens else {}
        used: dict[tuple[str, str], float] = defaultdict(float)  # liquidity already given to earlier orders
        ordered = sorted(self.ledger.orders.values(),
                         key=lambda o: (o.token_id, o.side, -o.price if o.side == "BUY" else o.price, o.created))
        for o in ordered:
            book = books.get(o.token_id)
            if book is None:
                continue
            if o.side == "BUY":
                crossed = sum(lv.size for lv in book.asks if lv.price < o.price - EPS)
            else:
                crossed = sum(lv.size for lv in book.bids if lv.price > o.price + EPS)
            avail = crossed - used[(o.token_id, o.side)]
            if avail <= EPS:
                continue
            market = self._market(o.condition_id)
            take = min(avail, o.shares)
            fee = market.fees.maker_fee(take, o.price) if market else 0.0
            oid, side, price = o.order_id, o.side, o.price
            filled = self.ledger.fill(oid, take, price, fee)
            used[(o.token_id, o.side)] += filled
            self._log(now, "fill", f"llenado {side} {filled:g} acc @ {price:g} ({oid}, maker)",
                      order_id=oid, side=side, shares=filled, price=price, fee=fee)

        cids = sorted({h.condition_id for h in self.ledger.holdings.values()}
                      | {o.condition_id for o in self.ledger.orders.values()})
        for cid in cids:
            m = self._market(cid)
            if m is None or not is_resolved(m):
                continue
            pays = {o.token_id: payout(o) or 0.0 for o in m.outcomes}
            paid = self.ledger.settle(cid, pays)
            self._log(now, "settle", f"mercado resuelto {cid[:16]}: se cobran ${paid:.2f}", condition_id=cid,
                      paid=paid, payouts=pays)

    # --------------------------------------------------------------------------- Broker

    def portfolio(self) -> Portfolio:
        now = self.md.now()
        self._advance(now)
        self._save()
        return self.ledger.portfolio(now)

    def place(self, order: PlannedOrder) -> OrderResult:
        now = self.md.now()
        market = self._market(order.condition_id)
        if market is None or market.closed or not market.accepting_orders or is_resolved(market):
            return OrderResult(order, ok=False, status="rejected",
                               error="market_not_ready: el mercado no acepta órdenes")
        book = self.md.books([order.token_id]).get(order.token_id)
        tick = (book.tick_size if book else None) or market.tick_size
        min_size = (book.min_order_size if book else None) or market.min_order_size
        err = self.ledger.check(order, tick=tick, min_size=min_size, book=book)
        if err:
            return OrderResult(order, ok=False, status="rejected", error=err)

        filled, cost = 0.0, 0.0
        if not order.post_only and book is not None:
            filled, avg = book.sweep(order.side, order.shares, limit=order.price)
            if order.time_in_force == "FOK" and filled + EPS < order.shares:
                return OrderResult(order, ok=False, status="rejected", error="fok_not_filled")
            if filled > EPS:
                fee = market.fees.taker_fee(filled, avg)
                self.ledger.trade(order.token_id, order.condition_id, order.side, filled, avg, fee)
                cost = avg
                self._log(now, "fill", f"llenado {order.side} {filled:g} acc @ {avg:g} (taker, comisión ${fee:.4f})",
                          side=order.side, shares=filled, price=avg, fee=fee)
        rest = order.shares - filled
        if rest > EPS and order.time_in_force in ("GTC", "GTD"):
            lo = self.ledger.add(_with_shares(order, rest), now, prefix="paper")
            oid, status = lo.order_id, "live" if filled <= EPS else "matched"
            self._log(now, "place", f"orden {oid} {order.side} {rest:g} @ {order.price:g}", order_id=oid)
        else:
            self.ledger.seq += 1
            oid, status = f"paper-{self.ledger.seq}", "matched" if filled > EPS else "unmatched"
        self._save()
        return OrderResult(order, ok=True, order_id=oid, status=status, filled_shares=filled,
                           avg_price=cost or None)

    def cancel(self, order_id: str) -> bool:
        ok = self.ledger.cancel(order_id)
        if ok:
            self._log(self.md.now(), "cancel", f"orden {order_id} cancelada", order_id=order_id)
            self._save()
        return ok


def _with_shares(order: PlannedOrder, shares: float) -> PlannedOrder:
    from dataclasses import replace

    return replace(order, shares=shares)
