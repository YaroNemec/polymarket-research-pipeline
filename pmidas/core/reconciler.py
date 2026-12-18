"""The account as the broker reports it, against what the journal says pmidas did. Pure.

After a crash, a manual trade or a second copy running somewhere else, the account and the
journal disagree. That must be visible before anything else is decided:

- orphan orders: open at the venue but never placed by pmidas (manual, or another process).
  The planner never touches them and skips their tokens; by default they are only reported.
- unexpected positions: holdings in tokens pmidas never traded (manual buys, transfers).
  They count for equity and exposure caps, but no strategy manages them.

`tag_open_orders` is the other half: it marks the account's open orders that the journal
knows, so the planner can tell its own orders (which it may cancel) from everyone else's.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Mapping

from pmidas.models import EPS, OpenOrder, Portfolio, Position


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    orphan_orders: tuple[OpenOrder, ...] = ()
    unexpected_positions: tuple[Position, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.orphan_orders and not self.unexpected_positions

    def lines(self) -> list[str]:
        out: list[str] = []
        if self.orphan_orders:
            out.append(f"{len(self.orphan_orders)} orden(es) abierta(s) que pmidas no colocó: "
                       + ", ".join(f"{o.order_id} ({o.side} {o.shares:g} @ {o.price:g})" for o in self.orphan_orders))
        if self.unexpected_positions:
            out.append(f"{len(self.unexpected_positions)} posición(es) en tokens que pmidas nunca operó: "
                       + ", ".join(f"{p.token_id[:16]} ({p.shares:g} acc)" for p in self.unexpected_positions))
        return out


def tag_open_orders(pf: Portfolio, known: Mapping[str, str]) -> Portfolio:
    """Set `strategy` on the open orders the journal knows; leave the others untagged."""
    if not pf.open_orders:
        return pf
    tagged = tuple(
        replace(o, strategy=known[o.order_id] or "pmidas") if not o.strategy and o.order_id in known else o
        for o in pf.open_orders
    )
    return replace(pf, open_orders=tagged)


def reconcile(pf: Portfolio, known_orders: Mapping[str, str], traded_tokens: set[str]) -> ReconcileReport:
    """Compare the broker's portfolio with the journal. Call it with the UNTAGGED portfolio."""
    orphans = tuple(o for o in pf.open_orders if not o.strategy and o.order_id not in known_orders)
    unexpected = tuple(
        p for t, p in sorted(pf.positions.items()) if p.shares > EPS and t not in traded_tokens
    )
    return ReconcileReport(orphans, unexpected)
