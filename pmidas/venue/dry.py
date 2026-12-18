"""DryBroker: reads the account of another broker and never sends anything.

Defence in depth for the dry run: the executor already skips the broker in dry mode, and this
wrapper makes sure that even a bug upstream cannot place or cancel through it.
"""

from __future__ import annotations

from pmidas.models import OrderResult, PlannedOrder, Portfolio
from pmidas.venue.base import Broker


class DryBroker:
    mode = "dry"

    def __init__(self, inner: Broker):
        self.inner = inner

    def portfolio(self) -> Portfolio:
        return self.inner.portfolio()

    def place(self, order: PlannedOrder) -> OrderResult:
        return OrderResult(order, ok=True, status="dry", error="")

    def cancel(self, order_id: str) -> bool:
        return True

    def preflight(self) -> list[str]:
        check = getattr(self.inner, "preflight", None)
        return list(check()) if callable(check) else []

    def close(self) -> None:
        close = getattr(self.inner, "close", None)
        if callable(close):
            close()
