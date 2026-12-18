"""Contract for explorer lenses.

A lens answers one question with data (for example "is a 90c favorite right 90% of the
time?") and returns strategy cards: candidate ways to make money, each with its measured
edge after fees, how many independent events back it, what it costs in capital and time,
and what can go wrong. The report ranks cards from every lens on the same scale.

Rules for every lens:
- Read only from the store (`pmidas.explorer.store`); never place orders.
- Count independent *events*, not markets: outcomes inside one event are correlated.
- Edges are net of fees and of a conservative execution cost (spread or no-fill risk).
- Use only information available at decision time (no look-ahead: final volume, closed
  time and the winner are known only after the fact).
- User-facing text (title, description, caveats, answer) is Spanish.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pmidas.explorer.stats import Estimate  # defined with the statistics that produce it

if TYPE_CHECKING:  # the store is written by the data layer; imported for type hints only
    from pmidas.explorer.store import ExplorerStore

__all__ = ["Estimate", "Lens", "LensResult", "SpeedDependence", "StrategyCard", "Verdict"]

Verdict = Literal["prometedora", "dudosa", "descartada"]
SpeedDependence = Literal["ninguna", "baja", "alta"]


@dataclass(frozen=True)
class StrategyCard:
    """One candidate strategy as measured by a lens."""

    lens: str
    name: str  # stable id, e.g. "near_certainty.p95_h7d.weather"
    title: str  # Spanish, one line
    description: str  # Spanish: the rule, precise enough to code as a leaf
    edge_per_dollar: Estimate  # net expected profit per $1 staked, after fees and costs
    events: int  # independent events behind the estimate
    trades: int
    hold_days_median: float | None  # capital tied up per trade
    annualized_return: Estimate | None  # on capital tied up, compounding not assumed
    worst_case: str  # Spanish: worst observed loss (trade, week or month)
    max_drawdown: float | None  # of a capped portfolio following the rule (fraction)
    capacity_usd_per_day: float | None  # rough $ deployable per day at that edge
    speed_dependence: SpeedDependence
    period: tuple[str, str]  # ISO dates covered by the data
    verdict: Verdict
    caveats: tuple[str, ...] = ()  # Spanish
    details: dict[str, Any] = field(default_factory=dict)  # free-form numbers for the report


@dataclass(frozen=True)
class LensResult:
    """Everything a lens found, ready for the report."""

    lens: str
    question: str  # Spanish
    answer: str  # Spanish, a few sentences with the main numbers
    cards: tuple[StrategyCard, ...] = ()
    tables: dict[str, Any] = field(default_factory=dict)  # name -> DataFrame or list of dicts
    caveats: tuple[str, ...] = ()  # Spanish


class Lens(Protocol):
    """A question answered with data from the store."""

    name: str
    question: str  # Spanish

    def run(self, store: ExplorerStore, **params: Any) -> LensResult: ...
