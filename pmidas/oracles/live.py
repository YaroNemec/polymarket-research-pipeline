"""Public reads the oracle commands need: find a market, its current prices, the open markets.

Read only (Gamma and CLOB GET/POST /books). Nothing here signs or sends orders.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Iterator

from pmidas.models import Market, OrderBook
from pmidas.oracles.journal import MarketContext
from pmidas.venue.clob import ClobClient
from pmidas.venue.gamma import GammaClient, MarketFilter
from pmidas.venue.http import GAMMA_URL, HttpClient
from pmidas.venue.parse import parse_market

__all__ = ["contexts", "find_markets", "iter_open_markets"]

CONDITION = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _slugs(ref: str) -> list[str]:
    """Slugs to try for a market reference: a polymarket.com URL gives its last path parts."""
    ref = ref.strip()
    if "polymarket.com" in ref:
        path = re.sub(r"^https?://[^/]+", "", ref).split("?")[0].strip("/")
        parts = [p for p in path.split("/") if p and p not in ("event", "market", "es", "en")]
        return list(reversed(parts))  # market slug (if any) first, then the event slug
    return [ref]


def find_markets(http: HttpClient, ref: str) -> list[Market]:
    """Markets for a condition id, a market or event slug, or a polymarket.com link. An event
    slug returns every market of the event (the caller asks which one)."""
    if CONDITION.match(ref.strip()):
        return GammaClient(http).markets_by_condition([ref.strip()])
    for slug in _slugs(ref):
        rows = http.get_json(f"{GAMMA_URL}/markets", {"slug": slug}) or []
        markets = [m for m in (parse_market(r) for r in rows) if m.condition_id and m.outcomes]
        if markets:
            return markets
        events = http.get_json(f"{GAMMA_URL}/events", {"slug": slug}) or []
        found = [parse_market(r) for ev in events for r in (ev.get("markets") or [])]
        found = [m for m in found if m.condition_id and m.outcomes]
        if found:
            return sorted(found, key=lambda m: m.question)
    return []


def contexts(http: HttpClient, markets: list[Market]) -> tuple[dict[str, MarketContext], dict[str, OrderBook]]:
    """Per token: its market and current price (book mid; Gamma's last price if no book)."""
    tokens = [t for m in markets for t in m.token_ids]
    books = ClobClient(http).books(tokens) if tokens else {}
    out: dict[str, MarketContext] = {}
    for m in markets:
        for o in m.outcomes:
            mid = books[o.token_id].mid if o.token_id in books else None
            if mid is not None:
                out[o.token_id] = MarketContext(m, mid, "libro")
            elif o.price is not None:
                out[o.token_id] = MarketContext(m, float(o.price), "gamma")
            else:
                out[o.token_id] = MarketContext(m, None, None)
    return out, books


def iter_open_markets(http: HttpClient, now: datetime, *, days: float, volume_min: float) -> Iterator[Market]:
    """Open binary markets ending within `days`, with at least `volume_min` USD traded."""
    flt = MarketFilter(closed=False, end_date_min=now, end_date_max=now + timedelta(days=days),
                       volume_min=volume_min or None, include_tag=True)
    for page in GammaClient(http).iter_market_pages(flt):
        for m in page.markets:
            if len(m.outcomes) == 2 and m.active and not m.closed:
                yield m
