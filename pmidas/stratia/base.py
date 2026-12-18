"""Strategy contracts, named as in Midas for Binance: leaves have ideas, the trunk sizes them.

- Leaf : one idea per file. Picks markets (`select`) and gives fair values (`signals`).
- Trunk: turns signals into target holdings: sizing, per-strategy budgets, caps and exits.

Both are pure: same inputs, same outputs, no network, no clock, no randomness without a seed.
That is what lets the explorer backtest exactly the code that later runs live.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping, Protocol, Sequence

from pmidas.models import Market, Signal, Snapshot, Target


@dataclass(frozen=True, slots=True)
class Budget:
    """What the trunk may commit in this run, already capped by the SAFETY_* limits."""

    equity_usd: float
    free_cash_usd: float
    per_strategy_usd: Mapping[str, float] = field(default_factory=dict)  # capital per leaf
    max_market_usd: float = 0.0  # per condition
    max_event_usd: float = 0.0  # per event (all its markets)
    max_total_usd: float = 0.0  # all open exposure


class Leaf(Protocol):
    name: str

    def select(self, markets: Sequence[Market], now: datetime) -> list[Market]:
        """Cheap filter on metadata only: the markets this leaf wants books for."""
        ...

    def signals(self, snap: Snapshot) -> list[Signal]:
        """Fair values for the tokens this leaf has an opinion on. Empty list = no opinion."""
        ...


class Trunk(Protocol):
    def targets(self, signals: Sequence[Signal], snap: Snapshot, budget: Budget) -> list[Target]: ...
