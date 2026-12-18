"""Guards between the plan and the venue. `evaluate` is pure; the state is two numbers.

Like `core/risk_manager.py` in Midas for Binance, but run once per run instead of as a monitor:

- Switches: `state/KILL` (manual emergency stop) and `state/HALT` (pause, written by hand or by
  this module on a drawdown breach) stop the whole run.
- Drawdown from the equity peak and loss since the first run of the UTC day stop the run.
  The peak lives in `state/risk_state.<mode>.json`. A missing file is a cold start (the peak is
  seeded with today's equity, and that is logged); an unreadable one is treated as corruption
  and fails CLOSED: a lost peak would silently disarm the drawdown guard.
- Per order: price on the tick and in (0, 1), market open, fresh book, not too close to the
  end (buys), net edge after fees at least SAFETY_MIN_EDGE (buys), per-order cap, and
  post-only orders that would cross are blocked before the venue rejects them.
- Exposure caps by market, event and total, and the free cash: a buy that does not fit is
  trimmed to what fits if that still reaches the market minimum, otherwise blocked.
- At most SAFETY_MAX_ORDERS_PER_RUN orders; sells go first because they reduce exposure.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Mapping, Sequence

from pmidas.config import RiskConfig, SafetyLimits
from pmidas.core.exposure import closing_deadline, equity, event_key, exposure, is_resolved
from pmidas.core.fees import net_edge, on_tick
from pmidas.fsutil import write_json_atomic
from pmidas.models import EPS, PlannedOrder, Portfolio, RiskVerdict, Snapshot

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RiskLimits:
    max_order_usd: float
    max_market_usd: float
    max_event_usd: float
    max_total_usd: float
    max_daily_loss_usd: float
    max_drawdown_pct: float
    max_orders_per_run: int
    min_edge: float
    max_book_age_s: float = 120.0
    min_minutes_to_close: float = 30.0

    @classmethod
    def from_settings(cls, safety: SafetyLimits, risk: RiskConfig) -> "RiskLimits":
        return cls(
            max_order_usd=safety.max_order_usd, max_market_usd=safety.max_market_usd,
            max_event_usd=safety.max_event_usd, max_total_usd=safety.max_total_usd,
            max_daily_loss_usd=safety.max_daily_loss_usd, max_drawdown_pct=safety.max_drawdown_pct,
            max_orders_per_run=safety.max_orders_per_run, min_edge=safety.min_edge,
            max_book_age_s=risk.max_book_age_s, min_minutes_to_close=risk.min_minutes_to_close,
        )


@dataclass(frozen=True, slots=True)
class RiskState:
    peak_equity: float | None = None
    day: str | None = None  # UTC date of `day_start_equity`
    day_start_equity: float | None = None
    corrupt: bool = False  # the file existed but could not be read: fail closed


@dataclass(frozen=True, slots=True)
class RiskOutcome:
    verdict: RiskVerdict
    state: RiskState
    equity_usd: float
    drawdown_pct: float
    daily_pnl_usd: float
    notes: tuple[str, ...] = ()  # trims and other non-blocking remarks
    write_halt: str | None = None  # persist state/HALT with this reason (drawdown breach)


# ------------------------------------------------------------------------------ state (I/O)


def load_state(path: Path) -> RiskState:
    if not path.exists():
        log.warning("Sin estado de riesgo previo (%s): el pico de equity se siembra con el equity de hoy. "
                    "Si no es un arranque limpio, el drawdown histórico se perdió.", path.name)
        return RiskState()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return RiskState(
            peak_equity=None if data.get("peak_equity") is None else float(data["peak_equity"]),
            day=data.get("day"),
            day_start_equity=None if data.get("day_start_equity") is None else float(data["day_start_equity"]),
        )
    except Exception as e:  # noqa: BLE001 - any failure here is corruption, and fails closed
        log.error("Estado de riesgo ilegible (%s: %s): se detiene la corrida en vez de operar a ciegas.",
                  path.name, e)
        return RiskState(corrupt=True)


def save_state(path: Path, state: RiskState, *, now: datetime) -> None:
    if state.corrupt:
        return  # never overwrite a corrupt file with a fresh peak: a human must look at it
    write_json_atomic(path, {
        "peak_equity": state.peak_equity, "day": state.day,
        "day_start_equity": state.day_start_equity, "updated_utc": now.isoformat(timespec="seconds"),
    })


def read_switch(path: Path) -> str | None:
    """Reason written in a KILL/HALT file, '(sin motivo)' if empty, None if absent."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text or "(sin motivo)"


# ------------------------------------------------------------------------------- pure logic


def roll_state(state: RiskState, equity_usd: float, now: datetime) -> RiskState:
    """New peak and, on a new UTC day, a new day-start equity. `is None`, not `or`: 0 is valid."""
    day = now.date().isoformat()
    peak = equity_usd if state.peak_equity is None else max(state.peak_equity, equity_usd)
    start = equity_usd if state.day != day or state.day_start_equity is None else state.day_start_equity
    return RiskState(peak_equity=peak, day=day, day_start_equity=start, corrupt=state.corrupt)


def _floor_shares(x: float) -> float:
    return math.floor(x * 100 + 1e-6) / 100


def _static_problem(o: PlannedOrder, snap: Snapshot, lim: RiskLimits, fair: Mapping[str, float]) -> str | None:
    """Checks that depend on one order only. None = passes."""
    market = snap.market_of(o.token_id)
    book = snap.books.get(o.token_id)
    if not 0.0 < o.price < 1.0:
        return f"precio {o.price:g} fuera de (0, 1)"
    if market is None:
        return "mercado desconocido"
    if market.closed or not market.accepting_orders or is_resolved(market):
        return "el mercado está cerrado o no acepta órdenes"
    if book is None:
        return "sin libro de órdenes"
    tick = book.tick_size or market.tick_size
    if not on_tick(o.price, tick):
        return f"precio {o.price:g} fuera del tick {tick:g}"
    min_size = book.min_order_size or market.min_order_size
    if o.shares + EPS < min_size:
        return f"{o.shares:g} acc bajo el mínimo del mercado ({min_size:g})"
    if o.notional_usd > lim.max_order_usd + 1e-6:
        return f"${o.notional_usd:.2f} supera el tope por orden (${lim.max_order_usd:g})"
    age = (snap.now - book.timestamp).total_seconds()
    if age > lim.max_book_age_s:
        return f"libro viejo ({age:.0f} s, máximo {lim.max_book_age_s:.0f} s)"
    if o.post_only:
        if o.side == "BUY" and book.best_ask is not None and o.price >= book.best_ask - EPS:
            return f"post-only cruzaría el libro (ask {book.best_ask:g})"
        if o.side == "SELL" and book.best_bid is not None and o.price <= book.best_bid + EPS:
            return f"post-only cruzaría el libro (bid {book.best_bid:g})"
    if o.side == "SELL":
        return None
    deadline = closing_deadline(market)
    if deadline is not None:
        minutes = (deadline - snap.now).total_seconds() / 60.0
        if minutes < lim.min_minutes_to_close:
            return (f"el mercado cierra o el partido empieza en {minutes:.0f} min "
                    f"(mínimo {lim.min_minutes_to_close:g} min para comprar)")
    q = fair.get(o.token_id)
    if q is None:
        return "compra sin valor justo de ninguna hoja"
    edge = net_edge("BUY", q, o.price, market.fees, maker=o.post_only)
    if edge < lim.min_edge - EPS:
        return f"ventaja neta {edge:+.4f} bajo el mínimo SAFETY_MIN_EDGE {lim.min_edge:g} (justo {q:g})"
    return None


def evaluate(
    orders: Sequence[PlannedOrder],
    snap: Snapshot,
    *,
    limits: RiskLimits,
    state: RiskState,
    fair: Mapping[str, float],
    cancels: Sequence[str] = (),
    kill: str | None = None,
    halt: str | None = None,
) -> RiskOutcome:
    """Let orders through, trim them or block them. `fair`: the most conservative fair value per token."""
    eq = equity(snap)
    st = roll_state(state, eq, snap.now)
    dd = (st.peak_equity - eq) / st.peak_equity * 100.0 if st.peak_equity and st.peak_equity > 0 else 0.0
    daily = eq - (st.day_start_equity if st.day_start_equity is not None else eq)

    stop, write_halt = None, None
    if kill is not None:
        stop = f"KILL activo: {kill}"
    elif state.corrupt:
        stop = "estado de riesgo ilegible (state/risk_state.*.json): revísalo o bórralo a mano"
    elif halt is not None:
        stop = f"HALT activo: {halt}"
    elif dd >= limits.max_drawdown_pct - EPS:
        stop = f"drawdown {dd:.1f}% desde el pico ${st.peak_equity:.2f} alcanza el máximo {limits.max_drawdown_pct:g}%"
        write_halt = stop
    elif -daily >= limits.max_daily_loss_usd - EPS:
        stop = (f"pérdida del día ${-daily:.2f} alcanza el máximo ${limits.max_daily_loss_usd:g} "
                f"(se reanuda el próximo día UTC)")
    if stop:
        verdict = RiskVerdict(allowed=(), blocked=tuple((o, stop) for o in orders), halt=True, reason=stop)
        return RiskOutcome(verdict, st, eq, dd, daily, write_halt=write_halt)

    cancelled = frozenset(cancels)
    exp = exposure(snap, exclude_orders=cancelled)
    by_market, by_event, total = dict(exp.by_market), dict(exp.by_event), exp.total
    released = sum(o.price * o.shares for o in snap.portfolio.open_orders
                   if o.side == "BUY" and o.order_id in cancelled)
    cash_left = snap.portfolio.free_cash_usd + released
    held_left = {t: p.shares for t, p in snap.portfolio.positions.items()}
    for o in snap.portfolio.open_orders:
        if o.side == "SELL" and o.order_id not in cancelled:
            held_left[o.token_id] = held_left.get(o.token_id, 0.0) - o.shares

    allowed: list[PlannedOrder] = []
    blocked: list[tuple[PlannedOrder, str]] = []
    notes: list[str] = []
    for o in sorted(orders, key=lambda x: x.side != "SELL"):  # stable: sells first
        problem = _static_problem(o, snap, limits, fair)
        if problem:
            blocked.append((o, problem))
            continue
        if o.side == "SELL":
            if o.shares > held_left.get(o.token_id, 0.0) + EPS:
                blocked.append((o, f"vende {o.shares:g} acc y solo hay {max(held_left.get(o.token_id, 0.0), 0):g} libres"))
                continue
            held_left[o.token_id] = held_left.get(o.token_id, 0.0) - o.shares
            allowed.append(o)
            continue
        market = snap.market_of(o.token_id)
        ev = event_key(market, o.condition_id)
        rooms = {
            f"tope por mercado ${limits.max_market_usd:g}": limits.max_market_usd - by_market.get(o.condition_id, 0.0),
            f"tope por evento ${limits.max_event_usd:g}": limits.max_event_usd - by_event.get(ev, 0.0),
            f"tope total ${limits.max_total_usd:g}": limits.max_total_usd - total,
            "efectivo libre": cash_left,
        }
        binding, room = min(rooms.items(), key=lambda kv: kv[1])
        order = o
        if o.notional_usd > room + 1e-6:
            book = snap.books[o.token_id]
            min_size = book.min_order_size or (market.min_order_size if market else 0.0)
            shares = _floor_shares(max(room, 0.0) / o.price)
            if shares + EPS < min_size:
                blocked.append((o, f"no entra en el {binding} (quedan ${max(room, 0.0):.2f})"))
                continue
            order = replace(o, shares=shares)
            notes.append(f"{o.token_id}: compra recortada de {o.shares:g} a {shares:g} acc por el {binding}")
        usd = order.notional_usd
        by_market[o.condition_id] = by_market.get(o.condition_id, 0.0) + usd
        by_event[ev] = by_event.get(ev, 0.0) + usd
        total += usd
        cash_left -= usd
        allowed.append(order)

    if len(allowed) > limits.max_orders_per_run:
        extra = allowed[limits.max_orders_per_run:]
        allowed = allowed[: limits.max_orders_per_run]
        why = f"supera el tope de {limits.max_orders_per_run} órdenes por corrida (SAFETY_MAX_ORDERS_PER_RUN)"
        blocked += [(o, why) for o in extra]
    verdict = RiskVerdict(allowed=tuple(allowed), blocked=tuple(blocked), halt=False, reason="")
    return RiskOutcome(verdict, st, eq, dd, daily, notes=tuple(notes))


def fair_by_token(signals: Sequence) -> dict[str, float]:
    """Most conservative (lowest) fair value per token across leaves: buys must beat all of them."""
    out: dict[str, float] = {}
    for s in signals:
        out[s.token_id] = min(out.get(s.token_id, s.fair_price), s.fair_price)
    return out


def paused_cancels(portfolio: Portfolio) -> list[str]:
    """While paused (HALT, drawdown, daily loss) no exposure is added: cancel our resting BUYs and
    keep the exits resting. Orders without a strategy tag are not ours and are left alone."""
    return [o.order_id for o in portfolio.open_orders if o.strategy and o.side == "BUY"]
