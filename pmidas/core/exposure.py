"""Marks, equity and exposure. Pure; shared by the trunk, risk and the runner.

One valuation everywhere, so the trunk sizes against the same numbers risk checks:
- mark of a token: payout if resolved, else book mid, else best bid, else the market's last
  price, else the position's entry price;
- exposure: positions at mark plus what resting BUY orders commit (they can fill any time),
  grouped by market (condition), by event (event_id, or the condition when there is none)
  and in total. Resting SELL orders do not reduce it: they may never fill.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from pmidas.models import Market, Outcome, Snapshot


def payout(outcome: Outcome) -> float | None:
    """What one share of a resolved outcome redeems for; None while unresolved."""
    if outcome.payout is not None:
        return float(outcome.payout)
    if outcome.winner is None:
        return None
    return 1.0 if outcome.winner else 0.0


def is_resolved(market: Market) -> bool:
    return any(payout(o) is not None for o in market.outcomes)


def mark(token_id: str, snap: Snapshot) -> float | None:
    market = snap.market_of(token_id)
    if market is not None:
        try:
            paid = payout(market.outcome(token_id))
        except KeyError:
            paid = None
        if paid is not None:
            return paid
    book = snap.books.get(token_id)
    if book is not None:
        if book.mid is not None:
            return book.mid
        if book.best_bid is not None:
            return book.best_bid
    if market is not None:
        price = market.outcome(token_id).price
        if price is not None:
            return price
    pos = snap.portfolio.positions.get(token_id)
    return pos.avg_price if pos else None


def marks(snap: Snapshot) -> dict[str, float]:
    """Marks for every token the portfolio holds or the snapshot has a book for."""
    out: dict[str, float] = {}
    for token in set(snap.portfolio.positions) | set(snap.books):
        m = mark(token, snap)
        if m is not None:
            out[token] = m
    return out


def equity(snap: Snapshot) -> float:
    return snap.portfolio.equity_usd(marks(snap))


def event_key(market: Market | None, condition_id: str) -> str:
    if market is not None and market.event_id:
        return f"event:{market.event_id}"
    return f"cond:{condition_id}"


@dataclass(frozen=True, slots=True)
class Exposure:
    by_market: dict[str, float] = field(default_factory=dict)  # condition_id -> USD
    by_event: dict[str, float] = field(default_factory=dict)  # event key -> USD
    by_token: dict[str, float] = field(default_factory=dict)  # token_id -> USD
    total: float = 0.0


def exposure(snap: Snapshot, *, exclude_orders: frozenset[str] = frozenset()) -> Exposure:
    """Exposure now, optionally as if the orders in `exclude_orders` were already cancelled."""
    mk = marks(snap)
    by_token: dict[str, float] = defaultdict(float)
    cid_of: dict[str, str] = {}
    for token, pos in snap.portfolio.positions.items():
        if pos.shares <= 0:
            continue
        by_token[token] += pos.shares * mk.get(token, pos.avg_price)
        cid_of[token] = pos.condition_id
    for o in snap.portfolio.open_orders:
        if o.side == "BUY" and o.order_id not in exclude_orders:
            by_token[o.token_id] += o.price * o.shares
            cid_of.setdefault(o.token_id, o.condition_id)
    by_market: dict[str, float] = defaultdict(float)
    by_event: dict[str, float] = defaultdict(float)
    for token, usd in by_token.items():
        cid = cid_of[token]
        by_market[cid] += usd
        by_event[event_key(snap.markets.get(cid) or snap.market_of(token), cid)] += usd
    return Exposure(dict(by_market), dict(by_event), dict(by_token), sum(by_token.values()))


def closing_deadline(market: Market) -> datetime | None:
    """When new buys stop making sense: the market end, or the game start for sports."""
    times = [t for t in (market.end_time, getattr(market, "game_start_time", None)) if t is not None]
    return min(times) if times else None
