"""PolymarketMarketData: the live read side (venue.base.MarketData) over the public APIs.

- markets(): the tradable universe (open, active, accepting orders), cached for a few minutes.
  Listing every open market takes minutes (about 80,000 in Dec 2026), so the universe can be
  narrowed server-side with `min_liquidity_usd` / `min_volume_usd`.
- market(id): any market, including closed and resolved ones with their winner (Gamma).
- books(ids): order books by token id in batches (CLOB POST /books).

V1 (CTF) and V2 markets are mapped the same way; `Market.protocol_version` tells them apart and
the token ids are the ones each version trades with (see venue/parse.py). Read only: nothing
here signs or sends orders.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime
from typing import Callable, Sequence

from pmidas.models import Market, OrderBook
from pmidas.venue.clob import ClobClient
from pmidas.venue.gamma import GammaClient, MarketFilter
from pmidas.venue.http import HttpClient

log = logging.getLogger(__name__)


def is_tradable(m: Market) -> bool:
    return m.active and not m.closed and m.accepting_orders and len(m.outcomes) >= 2


class PolymarketMarketData:
    """Implements venue.base.MarketData against Gamma + CLOB."""

    def __init__(
        self,
        http: HttpClient | None = None,
        *,
        universe_ttl_s: float = 300.0,
        min_liquidity_usd: float | None = None,
        min_volume_usd: float | None = None,
        include_tags: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._own_http = http is None
        self._http = http or HttpClient()
        self.gamma = GammaClient(self._http)
        self.clob = ClobClient(self._http)
        self._filter = MarketFilter(
            closed=False, liquidity_min=min_liquidity_usd, volume_min=min_volume_usd, include_tag=include_tags
        )
        self._ttl = universe_ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._universe: list[Market] | None = None
        self._by_condition: dict[str, Market] = {}
        self._fetched_at = 0.0

    def close(self) -> None:
        if self._own_http:
            self._http.close()

    # -------------------------------------------------------------------------- MarketData

    def now(self) -> datetime:
        return datetime.now(UTC)

    def markets(self) -> list[Market]:
        with self._lock:
            fresh = self._universe is not None and self._clock() - self._fetched_at < self._ttl
            if not fresh:
                started = self._clock()
                universe: list[Market] = []
                seen: set[str] = set()
                for page in self.gamma.iter_market_pages(self._filter):
                    for m in page.markets:
                        if is_tradable(m) and m.condition_id not in seen:
                            seen.add(m.condition_id)
                            universe.append(m)
                self._universe = universe
                self._by_condition = {m.condition_id: m for m in universe}
                self._fetched_at = self._clock()
                log.info("Universo operable: %d mercados (%.1f s)", len(universe), self._fetched_at - started)
            return list(self._universe or [])

    def market(self, condition_id: str) -> Market | None:
        found = self.gamma.markets_by_condition([condition_id])
        for m in found:
            if m.condition_id.lower() == condition_id.lower():
                return m
        return None

    def books(self, token_ids: Sequence[str]) -> dict[str, OrderBook]:
        return self.clob.books(token_ids)

    # ----------------------------------------------------------------------------- helpers

    def markets_by_condition(self, condition_ids: Sequence[str]) -> list[Market]:
        """Several markets at once (open or closed): settlement and reconciliation."""
        return self.gamma.markets_by_condition(condition_ids)

    def invalidate(self) -> None:
        with self._lock:
            self._universe = None
