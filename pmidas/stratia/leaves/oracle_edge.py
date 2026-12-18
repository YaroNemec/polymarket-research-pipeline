"""ORACLE EDGE - NOT VALIDATED. Trade where a trusted oracle disagrees with the market.

An oracle (pmidas.oracles) turns outside data into a probability; the forecasting job writes
it to the oracle journal and the runner hands the fresh ones to this leaf in
`Snapshot.forecasts`. The leaf does not believe the oracle blindly. Its fair value blends both:

    fair = mid + weight * (oracle - mid)

`weight` is the trust weight `pmidas oracle backtest` measures (0 = the oracle adds nothing to
the price, 1 = the price adds nothing to the oracle). The trunk then buys a side only below
fair - min_edge after fees, sizes it with fractional Kelly and keeps the SAFETY_* caps.

Nothing is trusted by default: `oracles` is empty until the user names the oracles whose
journal, not only whose backtest, beat the market. Disagreements larger than
`max_disagreement` are skipped as probable parsing or data errors. Pure: no network, no clock.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from pmidas.models import Forecast, Market, Signal, Snapshot

NAME = "oracle_edge"
VALIDATED = False  # the runner refuses unvalidated leaves in live mode


@dataclass(frozen=True, slots=True)
class OracleEdgeParams:
    oracles: tuple[str, ...] = ()  # oracle names to trade; empty = no signals
    weight: float = 0.5  # trust in the oracle vs the price; measure it, do not guess it
    min_edge: float = 0.05  # required edge per share after fees
    max_age_hours: float = 12.0  # older forecasts are ignored
    min_hours_to_end: float = 2.0  # the last hours are a speed game
    max_days_to_end: float = 60.0
    max_disagreement: float = 0.35  # |oracle - mid| above this: probably an error, skip
    confidence: float = 0.5  # scales the Kelly size
    include_neg_risk: bool = False  # neg-risk sets need extra approvals in live
    signal_ttl_minutes: float = 180.0

    def __post_init__(self) -> None:
        if not 0 <= self.weight <= 1:
            raise ValueError("weight debe estar en [0, 1]")
        if not 0 < self.min_edge < 0.5:
            raise ValueError("min_edge debe estar en (0, 0.5)")
        if self.max_age_hours <= 0 or self.max_days_to_end <= 0 or self.min_hours_to_end < 0:
            raise ValueError("max_age_hours y max_days_to_end deben ser > 0 y min_hours_to_end >= 0")
        if not 0 < self.max_disagreement <= 1:
            raise ValueError("max_disagreement debe estar en (0, 1]")
        if not 0 <= self.confidence <= 1:
            raise ValueError("confidence debe estar en [0, 1]")


class OracleEdge:
    name = NAME

    def __init__(self, params: OracleEdgeParams = OracleEdgeParams()):
        self.p = params

    @property
    def forecast_oracles(self) -> tuple[str, ...]:
        """Read by the runner: which oracles' fresh forecasts to load into the snapshot."""
        return self.p.oracles

    def select(self, markets: Sequence[Market], now: datetime) -> list[Market]:
        return []  # the runner adds the markets that have fresh forecasts

    def _eligible(self, m: Market | None, now: datetime) -> bool:
        p = self.p
        if m is None or m.closed or not m.active or not m.accepting_orders or len(m.outcomes) != 2:
            return False
        if m.end_time is None or (m.neg_risk and not p.include_neg_risk):
            return False
        left = m.end_time - now
        return timedelta(hours=p.min_hours_to_end) <= left <= timedelta(days=p.max_days_to_end)

    def _opinions(self, snap: Snapshot) -> dict[str, list[Forecast]]:
        """Trusted, fresh forecasts per YES-side token (a forecast on the other token is flipped)."""
        p, out = self.p, {}
        trusted = set(p.oracles)
        for f in snap.forecasts:
            if f.oracle not in trusted or not 0 <= f.p <= 1:
                continue
            if snap.now - f.as_of > timedelta(hours=p.max_age_hours) or f.as_of > snap.now:
                continue
            if f.valid_until is not None and f.valid_until <= snap.now:
                continue
            m = snap.market_of(f.token_id)
            if not self._eligible(m, snap.now):
                continue
            first = m.outcomes[0].token_id  # type: ignore[union-attr]
            g = f if f.token_id == first else Forecast(
                f.oracle, f.condition_id, first, 1.0 - f.p, f.as_of, f.valid_until, f.sd, f.version, f.note)
            out.setdefault(first, []).append(g)
        return out

    def signals(self, snap: Snapshot) -> list[Signal]:
        p, out = self.p, []
        for token, fs in sorted(self._opinions(snap).items()):
            m = snap.market_of(token)
            book = snap.books.get(token)
            mid = book.mid if book else None
            if m is None or mid is None:
                continue
            latest = {f.oracle: f for f in sorted(fs, key=lambda f: f.as_of)}  # newest per oracle
            prob = sum(f.p for f in latest.values()) / len(latest)
            if abs(prob - mid) > p.max_disagreement:
                continue
            fair = min(max(mid + p.weight * (prob - mid), 0.001), 0.999)
            names = ", ".join(sorted(latest))
            note = "; ".join(f.note for f in latest.values() if f.note)[:160]
            expires = snap.now + timedelta(minutes=p.signal_ttl_minutes)
            for tok, value in ((token, fair), (m.complement(token).token_id, 1.0 - fair)):
                out.append(Signal(
                    strategy=NAME, token_id=tok, condition_id=m.condition_id, fair_price=value,
                    confidence=p.confidence, min_edge=p.min_edge, resolves_by=m.end_time, expires=expires,
                    reason=(f"NO VALIDADA: oráculo {names} {prob:.3f} vs mercado {mid:.3f}; peso {p.weight:.2f} "
                            f"-> justo del Sí {fair:.3f}" + (f" ({note})" if note else "")),
                ))
        return out


def build(params: Mapping[str, Any]) -> OracleEdge:
    names = {f.name for f in fields(OracleEdgeParams)}
    unknown = set(params) - names
    if unknown:
        raise ValueError(f"opciones desconocidas: {', '.join(sorted(unknown))}")
    kw = dict(params)
    if "oracles" in kw:
        kw["oracles"] = tuple(str(x) for x in kw["oracles"])
    return OracleEdge(OracleEdgeParams(**kw))
