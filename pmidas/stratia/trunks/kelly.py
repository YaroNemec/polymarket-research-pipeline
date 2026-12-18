"""Fractional Kelly trunk: from fair values to target holdings. Pure.

For each token with a live signal (not expired, confidence > 0):
1. Exit first: if we hold it and selling at the best bid beats its fair value by `exit_edge`
   after fees, the target is 0 and selling is allowed down to the fair value (never below:
   below fair, holding is worth more than selling).
2. Otherwise buy up to `max_buy_price`: the highest tick price that still leaves the required
   edge (the leaf's `min_edge`, never less than SAFETY_MIN_EDGE) after fees.
3. Size = kelly_fraction * confidence * full Kelly at that worst-case price, applied to the
   leaf's budget. Then the caps cut it: per market, per event, total (SAFETY_*) and what is
   left of the leaf's budget in this run. Best edges get the room first.
4. Holdings are never trimmed down to Kelly: only the exit rule sells. A target below the
   current holding becomes "hold", so the plan does not churn when prices drift.

When several leaves speak about the same token, the most conservative one (lowest fair value)
decides and its budget pays: two optimistic opinions do not add up to a bigger bet.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from pmidas.core.exposure import event_key, exposure
from pmidas.core.fees import fee_per_share, kelly_fraction, max_buy_price, min_sell_price, net_edge
from pmidas.models import EPS, Signal, Snapshot, Target
from pmidas.stratia.base import Budget


@dataclass(frozen=True, slots=True)
class KellyParams:
    kelly_fraction: float = 0.25  # of full Kelly; full Kelly is too volatile to live with
    fees: str = "maker"  # fee assumed when pricing buys: "maker" (post-only, the default) or "taker"
    exit_edge: float = 0.01  # sell all when bid - fee - fair reaches this
    min_edge_floor: float = 0.0  # SAFETY_MIN_EDGE, injected by the registry

    def __post_init__(self) -> None:
        if not 0 < self.kelly_fraction <= 1:
            raise ValueError("kelly_fraction debe estar en (0, 1]")
        if self.fees not in ("maker", "taker"):
            raise ValueError("fees debe ser 'maker' o 'taker'")
        if self.exit_edge < 0:
            raise ValueError("exit_edge no puede ser negativo")


def _floor_shares(x: float) -> float:
    return math.floor(max(x, 0.0) * 100 + 1e-6) / 100


class KellyTrunk:
    name = "kelly"

    def __init__(self, params: KellyParams = KellyParams()):
        self.p = params

    def targets(self, signals: Sequence[Signal], snap: Snapshot, budget: Budget) -> list[Target]:
        maker = self.p.fees == "maker"
        live = [s for s in signals if s.confidence > 0 and 0 < s.fair_price < 1
                and (s.expires is None or s.expires > snap.now)]
        by_token: dict[str, Signal] = {}
        for s in sorted(live, key=lambda s: (s.token_id, s.fair_price, s.strategy)):
            by_token.setdefault(s.token_id, s)  # lowest fair value wins

        exp = exposure(snap)
        market_used, event_used, total_used = dict(exp.by_market), dict(exp.by_event), exp.total
        strategy_used: dict[str, float] = defaultdict(float)
        out: list[Target] = []
        buys: list[tuple[float, str, Signal, float, float]] = []

        for token, s in sorted(by_token.items()):
            market, book = snap.market_of(token), snap.books.get(token)
            if market is None or book is None:
                continue
            tick = book.tick_size or market.tick_size
            current = snap.portfolio.shares(token)
            bid = book.best_bid
            if current > EPS and bid is not None and \
                    net_edge("SELL", s.fair_price, bid, market.fees, maker=maker) >= self.p.exit_edge - EPS:
                floor = min_sell_price(s.fair_price, 0.0, market.fees, tick, maker=maker)
                out.append(Target(token, s.condition_id, 0.0, max_buy_price=0.0, min_sell_price=floor,
                                  strategy=s.strategy,
                                  reason=f"salida: valor justo {s.fair_price:.3f} bajo el bid {bid:g}"))
                continue
            need = max(s.min_edge, self.p.min_edge_floor)
            mbp = max_buy_price(s.fair_price, need, market.fees, tick, maker=maker)
            if mbp < tick - EPS:
                out.append(Target(token, s.condition_id, current, max_buy_price=0.0, strategy=s.strategy,
                                  reason=f"{s.strategy}: ningún precio deja ventaja >= {need:g} "
                                         f"con justo {s.fair_price:.3f}; se mantiene"))
                continue
            ask = book.best_ask
            edge_now = s.fair_price - (ask if ask is not None else mbp)
            buys.append((edge_now, token, s, mbp, need))

        for _, token, s, mbp, need in sorted(buys, key=lambda b: (-b[0], b[1])):
            market = snap.market_of(token)
            assert market is not None
            cid = s.condition_id
            ev = event_key(market, cid)
            current = snap.portfolio.shares(token)
            cost = mbp + fee_per_share(market.fees, mbp, maker=maker)
            f = kelly_fraction(s.fair_price, cost) * self.p.kelly_fraction * min(s.confidence, 1.0)
            bankroll = budget.per_strategy_usd.get(s.strategy, 0.0)
            own = exp.by_token.get(token, 0.0)
            rooms = {
                f"Kelly {f:.1%} de ${bankroll:.0f}": f * bankroll,
                f"tope por mercado ${budget.max_market_usd:g}": budget.max_market_usd - (market_used.get(cid, 0.0) - own),
                f"tope por evento ${budget.max_event_usd:g}": budget.max_event_usd - (event_used.get(ev, 0.0) - own),
                f"tope total ${budget.max_total_usd:g}": budget.max_total_usd - (total_used - own),
                f"presupuesto de {s.strategy}": bankroll - strategy_used[s.strategy],
            }
            binding, want_usd = min(rooms.items(), key=lambda kv: kv[1])
            want_usd = max(want_usd, 0.0)
            desired = _floor_shares(want_usd / cost)
            new_own = max(own, want_usd)
            market_used[cid] = market_used.get(cid, 0.0) - own + new_own
            event_used[ev] = event_used.get(ev, 0.0) - own + new_own
            total_used = total_used - own + new_own
            strategy_used[s.strategy] += new_own
            shares = max(current, desired)
            note = "ya se tiene más que eso: se mantiene" if desired <= current + EPS else f"objetivo ${want_usd:.2f}"
            out.append(Target(
                token, cid, shares, max_buy_price=mbp, min_sell_price=None, strategy=s.strategy,
                reason=(f"{s.strategy}: justo {s.fair_price:.3f}, compra hasta {mbp:g} (ventaja >= {need:g}); "
                        f"limita {binding}; {note}"),
            ))
        return out


def build(params: Mapping[str, Any], *, min_edge_floor: float = 0.0) -> KellyTrunk:
    allowed = {"kelly_fraction", "fees", "exit_edge"}
    unknown = set(params) - allowed - {"name"}
    if unknown:
        raise ValueError(f"opciones desconocidas en [trunk]: {', '.join(sorted(unknown))}")
    kw = {k: v for k, v in params.items() if k in allowed}
    return KellyTrunk(KellyParams(**kw, min_edge_floor=min_edge_floor))
