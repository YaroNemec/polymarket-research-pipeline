"""Plan of one run: from targets and a snapshot to cancels and post-only limit orders. Pure.

The trunk decides HOW MUCH to hold of each token. The planner decides HOW to get there, the way
`scripts/rebalance_plan.py` does in Midas for Binance:

 1. Everything is read before planning and the dry run prints this same plan: what each token
    does (HOLD, BUY, SELL, SKIP) and why, in plain words.
 2. Orders are post-only limit orders on the market tick: makers pay no fee and never race.
    A BUY never goes above `Target.max_buy_price`; a SELL never below `Target.min_sell_price`
    (None = the trunk does not allow selling to reach the target).
 3. Resting orders that still serve (same side, price within `reprice_ticks`, not more than
    needed) are kept, so they keep their queue position; the rest are cancelled first.
 4. Each order is at most the per-order cap and at least the market minimum. A total that does
    not fit is split in EVEN orders ($45 with a $20 cap is 3 x $15, not 20+20+5: the small rest
    would fall under the minimum and silently stay unplaced).
 5. Buys never spend more than the free cash (plus what cancelled buys release); when they ask
    for more, every buy is cut in proportion, which keeps the mix the trunk chose.
 6. A token that cannot trade with the current caps (minimum size above the per-order cap, no
    book, closed market...) is reported as SKIP with a warning instead of failing the run.
 7. Open orders pmidas does not recognise (no strategy tag: manual orders or another process)
    are never touched; their token is skipped until a human looks at it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal, Sequence

from pmidas.core.fees import ceil_to_tick, floor_to_tick
from pmidas.models import EPS, LegPlan, Market, OpenOrder, OrderBook, PlannedOrder, Side, Snapshot, Target

SIZE_STEP = 0.01  # share precision sent to the CLOB (2 decimals)


@dataclass(frozen=True, slots=True)
class PlannerParams:
    max_order_usd: float  # SAFETY_MAX_ORDER_USD: notional cap per order
    price_policy: Literal["improve", "join"] = "improve"
    reprice_ticks: int = 1
    order_ttl: timedelta | None = None  # None = GTC; else GTD expiring now + ttl
    post_only: bool = True


@dataclass(frozen=True, slots=True)
class Plan:
    legs: tuple[LegPlan, ...]
    free_cash_usd: float  # free cash before the plan
    released_usd: float  # cash that the planned BUY cancels release
    buy_budget_usd: float  # free + released: what new buys may commit
    foreign_orders: tuple[OpenOrder, ...] = ()  # open orders pmidas did not place

    @property
    def orders(self) -> tuple[PlannedOrder, ...]:
        """All new orders, sells first (they reduce exposure), each side in leg order."""
        sells = [o for leg in self.legs for o in leg.orders if o.side == "SELL"]
        buys = [o for leg in self.legs for o in leg.orders if o.side == "BUY"]
        return tuple(sells + buys)

    @property
    def cancels(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for leg in self.legs:
            for oid in leg.cancels:
                seen.setdefault(oid, None)
        return tuple(seen)

    @property
    def buy_usd(self) -> float:
        return sum(o.notional_usd for o in self.orders if o.side == "BUY")

    @property
    def warnings(self) -> list[str]:
        return [f"{leg.token_id}: {leg.warning}" for leg in self.legs if leg.warning]


# ------------------------------------------------------------------------------ size arithmetic


def _steps(x: float) -> int:
    return max(int(math.floor(x / SIZE_STEP + 1e-6)), 0)


def split_even(total: float, max_per_order: float, min_size: float) -> tuple[list[float], float]:
    """Split `total` shares in even orders of at most `max_per_order` and at least `min_size`.

    Returns (order sizes, shares left out). Even orders when they all reach the minimum;
    otherwise full orders plus the rest only if the rest reaches the minimum.
    """
    total_steps, max_steps, min_steps = _steps(total), _steps(max_per_order), _steps(min_size - EPS) or 1
    if total_steps < 1 or max_steps < 1 or max_steps < min_steps:
        return [], max(total, 0.0)
    n = math.ceil(total_steps / max_steps)
    base, extra = divmod(total_steps, n)
    if base >= min_steps:
        sizes = [base + (1 if i < extra else 0) for i in range(n)]
    else:
        full, rest = divmod(total_steps, max_steps)
        sizes = [max_steps] * full + ([rest] if rest >= min_steps else [])
    placed = sum(sizes)
    return [round(s * SIZE_STEP, 2) for s in sizes], round((total_steps - placed) * SIZE_STEP, 2)


# ------------------------------------------------------------------------------------ pricing


def maker_price(side: Side, book: OrderBook, tick: float, limit: float, policy: str) -> float | None:
    """Post-only price: best quote (or one tick better), capped by `limit`, never crossing.

    BUY: <= limit and < best ask. SELL: >= limit and > best bid. None if no such price.
    """
    bid, ask = book.best_bid, book.best_ask
    step = tick if policy == "improve" else 0.0
    if side == "BUY":
        cand = bid + step if bid is not None else limit
        price = min(cand, limit)
        if ask is not None and price >= ask - EPS:
            price = ask - tick
        price = floor_to_tick(price, tick)
        return price if price >= tick - EPS else None
    cand = ask - step if ask is not None else limit
    price = max(cand, limit)
    if bid is not None and price <= bid + EPS:
        price = bid + tick
    price = ceil_to_tick(price, tick)
    return price if price <= 1.0 - tick + EPS else None


# ------------------------------------------------------------------------------- one token


def _fmt(x: float) -> str:
    return f"{x:,.2f}"


def plan_leg(
    token_id: str,
    target: Target | None,
    snap: Snapshot,
    params: PlannerParams,
    *,
    mine: Sequence[OpenOrder] = (),
    foreign: Sequence[OpenOrder] = (),
    buy_limit_usd: float = math.inf,
) -> LegPlan:
    """Plan of ONE token. `buy_limit_usd` caps the cash new buy orders may commit."""
    pf = snap.portfolio
    current = pf.shares(token_id)
    market: Market | None = snap.market_of(token_id)
    pos = pf.positions.get(token_id)
    cid = (target.condition_id if target else None) or (market.condition_id if market else None) \
        or (pos.condition_id if pos else None) or (mine[0].condition_id if mine else "")
    want = target.shares if target else current
    base = dict(token_id=token_id, condition_id=cid, current_shares=current, target_shares=want)
    all_mine = tuple(o.order_id for o in mine)

    if foreign:
        why = (f"hay {len(foreign)} orden(es) abierta(s) que pmidas no reconoce en este token (manuales u "
               f"otra instancia): no se toca hasta revisarlas")
        return LegPlan(action="SKIP", reason=why, warning=why, **base)
    if target is None:
        note = f"; se cancelan {len(mine)} orden(es) propia(s) que ya no tienen objetivo" if mine else ""
        return LegPlan(action="HOLD", reason=f"sin objetivo: se conserva la posición{note}", cancels=all_mine, **base)
    if market is None:
        return LegPlan(action="SKIP", reason="el mercado no está en el snapshot", cancels=all_mine,
                       warning="mercado desconocido", **base)
    if market.closed or not market.accepting_orders or not market.active:
        return LegPlan(action="SKIP", reason="el mercado está cerrado o no acepta órdenes", **base)
    book = snap.books.get(token_id)
    if book is None:
        return LegPlan(action="SKIP", reason="sin libro de órdenes para este token", cancels=all_mine,
                       warning="sin libro", **base)

    tick = book.tick_size or market.tick_size
    min_size = book.min_order_size or market.min_order_size
    delta = want - current
    if delta > EPS:
        side: Side = "BUY"
        limit = floor_to_tick(target.max_buy_price, tick)
    elif delta < -EPS and target.min_sell_price is not None:
        side = "SELL"
        limit = ceil_to_tick(target.min_sell_price, tick)
    else:
        why = ("objetivo alcanzado" if abs(delta) <= EPS else
               f"el objetivo baja de {_fmt(current)} a {_fmt(want)} acciones pero el tronco no autoriza vender")
        cancels = all_mine
        note = f"; se cancelan {len(cancels)} orden(es) que ya no sirven" if cancels else ""
        return LegPlan(action="HOLD", reason=why + note, cancels=cancels, **base)

    need = abs(delta)
    price = maker_price(side, book, tick, limit, params.price_policy)
    if price is None:
        verb = "comprar a <=" if side == "BUY" else "vender a >="
        why = (f"no hay precio post-only para {verb} {limit:g} sin cruzar el libro "
               f"(bid {book.best_bid}, ask {book.best_ask})")
        return LegPlan(action="SKIP", reason=why, cancels=all_mine, **base)

    # Keep resting orders that still serve, oldest first (they hold queue priority).
    tol = params.reprice_ticks * tick + EPS
    kept: list[OpenOrder] = []
    kept_shares = 0.0
    for o in sorted(mine, key=lambda o: (o.created, o.order_id)):
        in_limit = o.price <= limit + EPS if side == "BUY" else o.price >= limit - EPS
        if o.side == side and in_limit and abs(o.price - price) <= tol and kept_shares + o.shares <= need + EPS:
            kept.append(o)
            kept_shares += o.shares
    kept_ids = {o.order_id for o in kept}
    cancels = tuple(o.order_id for o in mine if o.order_id not in kept_ids)
    remaining = need - kept_shares
    head = f"Δ {delta:+,.2f} acc"
    kept_note = f"; se conservan {len(kept)} orden(es) abierta(s) por {_fmt(kept_shares)} acc" if kept else ""
    cancel_note = f"; se cancelan {len(cancels)}" if cancels else ""

    if remaining < min_size - EPS:
        why = (f"{head}: cubierto por las órdenes abiertas{kept_note}{cancel_note}" if kept else
               f"{head}: bajo el mínimo del mercado ({min_size:g} acc){cancel_note}")
        return LegPlan(action="HOLD", reason=why, cancels=cancels, **base)

    max_per_order = params.max_order_usd / price
    if max_per_order + EPS < min_size:
        why = (f"{head} pero el mínimo de {min_size:g} acc a {price:g} (${min_size * price:.2f}) supera el "
               f"tope por orden de ${params.max_order_usd:g}: inoperable con los seguros actuales")
        return LegPlan(action="SKIP", reason=why, warning=why, cancels=cancels, **base)

    cut_note = ""
    if side == "BUY":
        affordable = max(buy_limit_usd, 0.0) / price
        if remaining > affordable + EPS:
            cut_note = f"; recortada por efectivo libre (pedía {_fmt(remaining)} acc)"
            remaining = affordable
    sizes, left = split_even(remaining, max_per_order, min_size)
    if not sizes:
        why = f"{head}: lo operable ({_fmt(remaining)} acc) queda bajo el mínimo de {min_size:g} acc{cut_note}"
        return LegPlan(action="SKIP" if cut_note else "HOLD", reason=why + cancel_note,
                       warning=why if cut_note else "", cancels=cancels, **base)
    tail = f"; quedan {_fmt(left)} acc sin operar (bajo el mínimo)" if left > EPS else ""
    expires = snap.now + params.order_ttl if params.order_ttl else None
    reason = f"{head} -> {len(sizes)} orden(es) a {price:g}{kept_note}{cancel_note}{cut_note}{tail}"
    orders = tuple(
        PlannedOrder(
            token_id=token_id, condition_id=cid, side=side, price=price, shares=s,
            post_only=params.post_only, time_in_force="GTD" if expires else "GTC", expires=expires,
            strategy=target.strategy, reason=target.reason,
        )
        for s in sizes
    )
    return LegPlan(action=side, reason=reason, orders=orders, cancels=cancels,
                   warning=(cut_note + tail).lstrip("; "), **base)


# ------------------------------------------------------------------------------- all tokens


def _token_order(targets: Sequence[Target], snap: Snapshot, managed: Sequence[OpenOrder]) -> list[str]:
    seen: dict[str, None] = {}
    for t in targets:
        seen.setdefault(t.token_id, None)
    for token in sorted(snap.portfolio.positions):
        if snap.portfolio.positions[token].shares > EPS:
            seen.setdefault(token, None)
    for o in sorted(managed, key=lambda o: o.token_id):
        seen.setdefault(o.token_id, None)
    return list(seen)


def build_plan(targets: Sequence[Target], snap: Snapshot, params: PlannerParams) -> Plan:
    """Plan every token with a target, a position or an own open order."""
    by_token: dict[str, Target] = {}
    for t in targets:
        if t.token_id in by_token:
            raise ValueError(f"two targets for token {t.token_id}: the trunk must merge them")
        by_token[t.token_id] = t
    orders = snap.portfolio.open_orders
    managed = [o for o in orders if o.strategy]
    foreign = tuple(o for o in orders if not o.strategy)
    tokens = _token_order(targets, snap, managed)

    def leg(token: str, limit: float = math.inf) -> LegPlan:
        return plan_leg(
            token, by_token.get(token), snap, params,
            mine=[o for o in managed if o.token_id == token],
            foreign=[o for o in foreign if o.token_id == token],
            buy_limit_usd=limit,
        )

    legs = [leg(t) for t in tokens]
    cancelled = {oid for lg in legs for oid in lg.cancels}
    released = sum(o.price * o.shares for o in managed if o.side == "BUY" and o.order_id in cancelled)
    free = snap.portfolio.free_cash_usd
    budget = free + released
    demand = {lg.token_id: sum(o.notional_usd for o in lg.orders) for lg in legs if lg.action == "BUY"}
    total = sum(demand.values())
    if total > budget + EPS:
        scale = max(budget, 0.0) / total
        legs = [leg(lg.token_id, demand[lg.token_id] * scale) if lg.token_id in demand else lg for lg in legs]
    return Plan(tuple(legs), free_cash_usd=free, released_usd=released, buy_budget_usd=budget,
                foreign_orders=foreign)


# ------------------------------------------------------------------------------------ printing

ACTION_ES = {"HOLD": "MANTENER", "BUY": "COMPRAR", "SELL": "VENDER", "SKIP": "SALTAR"}


def _label(token_id: str, snap: Snapshot) -> str:
    m = snap.market_of(token_id)
    if m is None:
        return token_id[:12]
    try:
        outcome = m.outcome(token_id).label
    except KeyError:
        outcome = "?"
    q = m.question if len(m.question) <= 60 else m.question[:57] + "..."
    return f"{q} [{outcome}]"


def format_plan(plan: Plan, snap: Snapshot) -> list[str]:
    """The exact plan, one block per token, as the dry run prints it."""
    lines: list[str] = []
    for lg in plan.legs:
        mark = "(!) " if lg.warning else ""
        lines.append(f"    {_label(lg.token_id, snap)}")
        what = ACTION_ES.get(lg.action, lg.action)
        if lg.orders:
            shares = sum(o.shares for o in lg.orders)
            usd = sum(o.notional_usd for o in lg.orders)
            what += f" {_fmt(shares)} acc (~${usd:.2f}) en {len(lg.orders)} orden(es)"
        lines.append(f"      actual {_fmt(lg.current_shares)} -> objetivo {_fmt(lg.target_shares)} acc  "
                     f"{mark}{what}  · {lg.reason}")
        if lg.orders and lg.orders[0].reason:
            lines.append(f"      por qué: {lg.orders[0].reason}")
        for o in lg.orders:
            exp = f" hasta {o.expires:%Y-%m-%d %H:%M} UTC" if o.expires else ""
            lines.append(f"        {o.side} {_fmt(o.shares)} @ {o.price:g} (${o.notional_usd:.2f}) "
                         f"{'post-only ' if o.post_only else ''}{o.time_in_force}{exp}")
        for oid in lg.cancels:
            lines.append(f"        cancelar {oid}")
    if plan.foreign_orders:
        lines.append(f"    (!) {len(plan.foreign_orders)} orden(es) abierta(s) ajena(s): no se tocan")
    lines.append(f"    efectivo libre ${plan.free_cash_usd:.2f} + liberado por cancelaciones "
                 f"${plan.released_usd:.2f}; compras nuevas ${plan.buy_usd:.2f}")
    return lines

