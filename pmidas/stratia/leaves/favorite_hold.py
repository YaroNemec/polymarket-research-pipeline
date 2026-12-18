"""FAVORITE HOLD - NOT VALIDATED. Buy the clear favorite shortly before the scheduled end and
hold it until it resolves.

Idea (question 3 of the explorer): an outcome whose price sits between `min_price` and
`max_price` within `min_hours_to_end`..`max_hours_to_end` of the market's scheduled end may
win more often than its price says (the favourite-longshot bias). The leaf's fair value is the
book mid plus `premium`, and `premium` is MEASURED, never assumed: the backtest's walk-forward
(pmidas.explorer.backtest.walkforward.measure_premium) estimates on a training period how much
such favourites paid above their price, and only then runs the leaf on a later period.

With premium = 0 (the default) the leaf has no edge to offer: the trunk only bids below the mid
by the required edge, and fills come only when the price falls (adverse selection). That is on
purpose: a leaf without a measured number must not look profitable by construction.

No exit of its own: when the price leaves the range the leaf goes silent and the position is
held to resolution (the trunk sells only if the bid beats fair + exit_edge).

Pure: no network, no clock. `VALIDATED = False`: validating it is the user's decision.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from pmidas.models import Market, Signal, Snapshot

NAME = "favorite_hold"
VALIDATED = False  # the runner refuses unvalidated leaves in live mode


@dataclass(frozen=True, slots=True)
class FavoriteParams:
    min_price: float = 0.90  # book mid of the favourite, inclusive
    max_price: float = 0.98
    min_hours_to_end: float = 2.0  # hours left until the scheduled end_time
    max_hours_to_end: float = 48.0
    premium: float = 0.0  # fair = mid + premium; measured on a training period, 0 = no edge
    max_fair: float = 0.995  # a share that pays 1 is never worth 1 before it pays
    min_edge: float = 0.01  # required edge per share after fees (the trunk takes max with SAFETY_MIN_EDGE)
    confidence: float = 1.0  # scales the Kelly size
    include_neg_risk: bool = False  # CTF neg-risk markets need extra approvals in live
    exclude_categories: tuple[str, ...] = ()
    max_markets: int = 200  # books per run
    signal_ttl_minutes: float = 180.0

    def __post_init__(self) -> None:
        if not 0.5 <= self.min_price <= self.max_price < 1:
            raise ValueError("debe cumplirse 0.5 <= min_price <= max_price < 1 (solo favoritos)")
        if not 0 <= self.min_hours_to_end < self.max_hours_to_end:
            raise ValueError("debe cumplirse 0 <= min_hours_to_end < max_hours_to_end")
        if not -0.5 < self.premium < 0.5:
            raise ValueError("premium debe estar entre -0.5 y 0.5")
        if not 0 < self.max_fair < 1:
            raise ValueError("max_fair debe estar en (0, 1)")
        if self.max_markets < 1:
            raise ValueError("max_markets debe ser al menos 1")
        if not 0 <= self.confidence <= 1:
            raise ValueError("confidence debe estar en [0, 1]")


class FavoriteHold:
    name = NAME

    def __init__(self, params: FavoriteParams = FavoriteParams()):
        self.p = params
        self._excluded = {c.strip().lower() for c in params.exclude_categories}

    def _eligible(self, m: Market, now: datetime) -> bool:
        p = self.p
        if m.closed or not m.active or not m.accepting_orders or len(m.outcomes) != 2 or m.end_time is None:
            return False
        if m.neg_risk and not p.include_neg_risk:
            return False
        if m.category and m.category.strip().lower() in self._excluded:
            return False
        left = m.end_time - now
        return timedelta(hours=p.min_hours_to_end) <= left <= timedelta(hours=p.max_hours_to_end)

    def select(self, markets: Sequence[Market], now: datetime) -> list[Market]:
        chosen = [m for m in markets if self._eligible(m, now)]
        chosen.sort(key=lambda m: (m.end_time, m.condition_id))
        return chosen[: self.p.max_markets]

    def signals(self, snap: Snapshot) -> list[Signal]:
        p = self.p
        out: list[Signal] = []
        for m in sorted(snap.markets.values(), key=lambda m: m.condition_id):
            if not self._eligible(m, snap.now):
                continue
            for o in m.outcomes:
                book = snap.books.get(o.token_id)
                mid = book.mid if book else None
                if mid is None or not p.min_price <= mid <= p.max_price:
                    continue
                fair = min(mid + p.premium, p.max_fair)
                if not 0 < fair < 1:
                    continue
                hours = (m.end_time - snap.now).total_seconds() / 3600  # type: ignore[operator]
                out.append(Signal(
                    strategy=NAME, token_id=o.token_id, condition_id=m.condition_id, fair_price=fair,
                    confidence=p.confidence, min_edge=p.min_edge, resolves_by=m.end_time,
                    expires=snap.now + timedelta(minutes=p.signal_ttl_minutes),
                    reason=(f"NO VALIDADA: favorito a {mid:.3f} a {hours:.1f} h del fin; prima medida "
                            f"{p.premium:+.3f} -> justo {fair:.3f}"),
                ))
        return out


def build(params: Mapping[str, Any]) -> FavoriteHold:
    names = {f.name for f in fields(FavoriteParams)}
    unknown = set(params) - names
    if unknown:
        raise ValueError(f"opciones desconocidas: {', '.join(sorted(unknown))}")
    kw = dict(params)
    if "exclude_categories" in kw:
        kw["exclude_categories"] = tuple(kw["exclude_categories"])
    return FavoriteHold(FavoriteParams(**kw))
