"""Venue contracts: the read side (MarketData) and the account side (Broker).

Implementations
- venue/polymarket.py : PolymarketMarketData (public APIs, read only)
- venue/live.py       : LiveBroker (official SDK, real money; needs PMIDAS_LIVE=1 and --live)
- venue/paper.py      : PaperBroker (simulated fills against real books, persisted state)
- venue/fake.py       : FakeMarketData / FakeBroker (tests, deterministic)
- explorer            : a historical MarketData for backtests
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, Sequence

from pmidas.models import Market, Mode, OrderBook, OrderResult, PlannedOrder, Portfolio


class MarketData(Protocol):
    """Read side of a venue."""

    def now(self) -> datetime:
        """Current time as the venue sees it (UTC). Backtests return the simulated time."""
        ...

    def markets(self) -> list[Market]:
        """Tradable universe now: active markets that accept orders."""
        ...

    def market(self, condition_id: str) -> Market | None:
        """One market, including closed and resolved ones (settlement, reconciliation)."""
        ...

    def books(self, token_ids: Sequence[str]) -> dict[str, OrderBook]:
        """Order books by token_id. Tokens without a book are left out."""
        ...


class Broker(Protocol):
    """Account side of a venue: dry (no-op), paper (simulated) or live (real money)."""

    mode: Mode

    def portfolio(self) -> Portfolio: ...

    def place(self, order: PlannedOrder) -> OrderResult:
        """Send one order. Must not raise for venue rejections: return ok=False with the error."""
        ...

    def cancel(self, order_id: str) -> bool: ...
