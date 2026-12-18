"""DEMO LEAF - NOT VALIDATED. It exists to exercise the circuit, not to make money.

Idea: buy outcomes that trade above `min_price` a short time before the market ends, when
the ask still leaves a net edge against an ASSUMED win rate (`assumed_fair`).

Why it is not a strategy yet: `assumed_fair` is a number written in the config, not a measured
probability. Whether "near-certain" prices near the close really win that often (and what the
tail costs when they do not) is question 3 of the explorer, still unanswered. Until a backtest
with this same class says so, this leaf only feeds dry and paper runs: `VALIDATED = False`
makes the runner refuse it in live mode.

Pure: no network, no clock (time comes from the arguments).
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from pmidas.core.fees import net_edge
from pmidas.models import Market, Signal, Snapshot

NAME = "demo_near_certainty"
VALIDATED = False  # the runner refuses unvalidated leaves in live mode


@dataclass(frozen=True, slots=True)
class DemoParams:
    min_price: float = 0.90  # only outcomes whose ask is at least this
    max_price: float = 0.98  # ... and at most this
    assumed_fair: float = 0.97  # ASSUMED probability of winning: an untested hypothesis
    min_edge: float = 0.02  # required edge per share after the TAKER fee at the ask
    confidence: float = 0.5  # scales the Kelly size
    min_hours_to_close: float = 1.0
    max_hours_to_close: float = 72.0
    min_volume_usd: float = 10_000.0
    min_liquidity_usd: float = 1_000.0  # ignored when the adapter does not report liquidity
    max_markets: int = 40  # books to fetch per run
    include_neg_risk: bool = False  # CTF neg-risk markets need extra approvals in live
    exclude_categories: tuple[str, ...] = ("sports",)  # sports orders are cancelled at game start
    signal_ttl_minutes: float = 60.0

    def __post_init__(self) -> None:
        if not 0 < self.min_price <= self.max_price < 1:
            raise ValueError("debe cumplirse 0 < min_price <= max_price < 1")
        if not 0 < self.assumed_fair < 1:
            raise ValueError("assumed_fair debe estar en (0, 1)")
        if not 0 <= self.min_hours_to_close < self.max_hours_to_close:
            raise ValueError("debe cumplirse 0 <= min_hours_to_close < max_hours_to_close")
        if self.max_markets < 1:
            raise ValueError("max_markets debe ser al menos 1")


class DemoNearCertainty:
    name = NAME

    def __init__(self, params: DemoParams = DemoParams()):
        self.p = params

    def _eligible(self, m: Market, now: datetime) -> bool:
        p = self.p
        if m.closed or not m.active or not m.accepting_orders or len(m.outcomes) != 2 or m.end_time is None:
            return False
        if m.neg_risk and not p.include_neg_risk:
            return False
        if m.category and m.category.strip().lower() in {c.lower() for c in p.exclude_categories}:
            return False
        if m.volume_usd < p.min_volume_usd:
            return False
        if m.liquidity_usd is not None and m.liquidity_usd < p.min_liquidity_usd:
            return False
        left = m.end_time - now
        return timedelta(hours=p.min_hours_to_close) <= left <= timedelta(hours=p.max_hours_to_close)

    def select(self, markets: Sequence[Market], now: datetime) -> list[Market]:
        chosen = [m for m in markets if self._eligible(m, now)]
        chosen.sort(key=lambda m: (m.end_time, m.condition_id))
        return chosen[: self.p.max_markets]

    def signals(self, snap: Snapshot) -> list[Signal]:
        p = self.p
        out: list[Signal] = []
        for m in sorted(snap.markets.values(), key=lambda m: m.condition_id):
            if not self._eligible(m, snap.now):
                continue  # the snapshot also carries markets selected by other leaves
            for o in m.outcomes:
                book = snap.books.get(o.token_id)
                ask = book.best_ask if book else None
                if ask is None or not p.min_price <= ask <= p.max_price:
                    continue
                edge = net_edge("BUY", p.assumed_fair, ask, m.fees, maker=False)
                if edge < p.min_edge:
                    continue
                out.append(Signal(
                    strategy=NAME, token_id=o.token_id, condition_id=m.condition_id,
                    fair_price=p.assumed_fair, confidence=p.confidence, min_edge=p.min_edge,
                    resolves_by=m.end_time, expires=snap.now + timedelta(minutes=p.signal_ttl_minutes),
                    reason=(f"DEMO NO VALIDADA: ask {ask:g} a {(m.end_time - snap.now).total_seconds() / 3600:.1f} h "
                            f"del cierre; justo SUPUESTO {p.assumed_fair:g}; ventaja neta taker {edge:+.3f}"),
                ))
        return out


def build(params: Mapping[str, Any]) -> DemoNearCertainty:
    names = {f.name for f in fields(DemoParams)}
    unknown = set(params) - names
    if unknown:
        raise ValueError(f"opciones desconocidas: {', '.join(sorted(unknown))}")
    kw = dict(params)
    if "exclude_categories" in kw:
        kw["exclude_categories"] = tuple(kw["exclude_categories"])
    return DemoNearCertainty(DemoParams(**kw))
