"""The backtest loop: the live decision path, step by step, over history.

Each step does what `core/runner.run_once` does, with the same code where the runner is pure:
  universe = md.markets() -> leaf.select -> books -> Snapshot -> leaf.signals ->
  trunk.targets (stratia registry) -> core.planner.build_plan -> core.risk.evaluate ->
  core.executor.execute(broker) ; the broker is BacktestBroker on venue.ledger.Ledger.
What the runner does and this loop does not: journal, logs/last_run.json, KILL/HALT files, the
reconciler, the clock-skew and empty-universe guards. Risk state (peak equity, day start) is
kept in memory across steps, as the runner keeps it in state/risk_state.*.json. The daily loss
and drawdown stops are OFF by default (a live HALT waits for a human, a backtest cannot): turn
them on with `max_daily_loss_usd` / `max_drawdown_pct`.

Execution modes
- "maker" (default, the live path): the planner's post-only limit orders, filled only when a
  later price goes through them (see broker.py).
- "taker" (research only; the live planner never crosses): each buy target becomes a FAK order
  at the trunk's max_buy_price that sweeps the synthetic ask and pays the taker fee. The trunk
  is forced to price buys with the taker fee. It answers "what if we paid the spread?".
"""

from __future__ import annotations

import importlib
import logging
import math
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Literal, Mapping

from pmidas.core.executor import execute
from pmidas.core.exposure import equity, event_key
from pmidas.core.fees import ceil_to_tick, floor_to_tick
from pmidas.core.planner import PlannerParams, build_plan, split_even
from pmidas.core.risk import RiskLimits, RiskState, evaluate, fair_by_token, paused_cancels
from pmidas.explorer.backtest.broker import BacktestBroker, Fill, Settlement
from pmidas.explorer.backtest.data import HistoricalData, PathHistory
from pmidas.explorer.backtest.market_data import BookModel, HistoricalMarketData
from pmidas.models import EPS, Market, PlannedOrder, Signal, Snapshot, Target
from pmidas.stratia.base import Budget
from pmidas.stratia.registry import RESERVED, build_trunk

__all__ = ["BacktestParams", "BacktestResult", "StepRecord", "build_leaf", "run_backtest"]

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BacktestParams:
    """Everything that defines one run. Money caps play the role of the SAFETY_* caps of .env."""

    leaf: str
    start: datetime
    end: datetime
    leaf_params: Mapping[str, Any] = field(default_factory=dict)
    trunk: Mapping[str, Any] = field(default_factory=lambda: {"name": "kelly"})
    step: timedelta = timedelta(hours=3)
    capital: float = 1_000.0
    budget_usd: float | None = None  # capital the leaf may commit; None = all the capital
    half_spread: float = 0.01
    depth: float = 200.0
    levels: int = 3
    max_price_age: timedelta = timedelta(days=2)
    resolution_delay: timedelta = timedelta(hours=6)
    execution: Literal["maker", "taker"] = "maker"
    max_order_usd: float = 10.0
    max_market_usd: float = 25.0
    max_event_usd: float = 50.0
    max_total_usd: float | None = None  # None = the capital
    min_edge: float = 0.02  # SAFETY_MIN_EDGE: floor over every leaf, checked by trunk and risk
    max_orders_per_run: int = 20
    max_daily_loss_usd: float | None = None  # None = off
    max_drawdown_pct: float | None = None  # None = off; on breach, no new buys until the end
    min_minutes_to_close: float = 30.0
    price_policy: str = "improve"
    reprice_ticks: int = 1
    order_ttl_minutes: float = 0.0
    post_only: bool = True

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("el final del backtest debe ser posterior al inicio")
        if self.step <= timedelta(0):
            raise ValueError("el paso debe ser positivo")
        if self.capital <= 0:
            raise ValueError("el capital debe ser positivo")
        if self.execution not in ("maker", "taker"):
            raise ValueError("ejecución debe ser 'maker' o 'taker'")

    @property
    def total_cap(self) -> float:
        return self.capital if self.max_total_usd is None else self.max_total_usd

    @property
    def leaf_budget(self) -> float:
        return self.capital if self.budget_usd is None else self.budget_usd

    def describe(self) -> dict[str, Any]:
        """JSON-friendly record of the parameters (for the results file)."""
        out: dict[str, Any] = {}
        for k, v in self.__dict__.items():
            if isinstance(v, datetime):
                v = v.isoformat()
            elif isinstance(v, timedelta):
                v = v.total_seconds() / 3600.0
                k = f"{k}_hours"
            elif isinstance(v, Mapping):
                v = dict(v)
            out[k] = v
        return out


@dataclass(frozen=True, slots=True)
class StepRecord:
    t: datetime
    equity: float
    cash: float
    positions_value: float  # marked
    reserved: float  # cash locked by resting buys
    n_positions: int
    max_event_usd: float  # largest exposure in one event this step


@dataclass
class BacktestResult:
    params: BacktestParams
    steps: list[StepRecord]
    fills: list[Fill]
    settlements: list[Settlement]
    open_at_end: dict[str, tuple[str, float, float, float]]  # token -> (cid, shares, avg price, mark)
    final_equity: float
    counters: Counter
    errors: list[str]
    event_peaks: dict[str, float]  # event key -> peak exposure USD
    validated: bool
    markets_seen: int  # markets the leaf selected at least once


def build_leaf(name: str, params: Mapping[str, Any]):
    """The leaf exactly as the live registry builds it: module pmidas.stratia.leaves.<name>."""
    mod = importlib.import_module(str(params.get("module", f"pmidas.stratia.leaves.{name}")))
    leaf = mod.build({k: v for k, v in params.items() if k not in RESERVED})
    if getattr(leaf, "name", None) != name:
        raise ValueError(f"la hoja se llama {getattr(leaf, 'name', None)!r}, no {name!r}")
    return leaf, bool(getattr(mod, "VALIDATED", False))


def _taker_orders(targets: list[Target], snap: Snapshot, max_order_usd: float) -> list[PlannedOrder]:
    """Research mode: FAK orders that cross up to the trunk's limits. Sizes split as the planner does."""
    out: list[PlannedOrder] = []
    for t in targets:
        book, market = snap.books.get(t.token_id), snap.market_of(t.token_id)
        if book is None or market is None:
            continue
        tick, min_size = book.tick_size or market.tick_size, book.min_order_size or market.min_order_size
        delta = t.shares - snap.portfolio.shares(t.token_id)
        if delta > EPS:
            side, price = "BUY", floor_to_tick(t.max_buy_price, tick)
            if book.best_ask is None or price < book.best_ask - EPS:
                continue  # a FAK that cannot cross does nothing: in live the planner would rest a bid instead
        elif delta < -EPS and t.min_sell_price is not None:
            side, price = "SELL", ceil_to_tick(t.min_sell_price, tick)
            if book.best_bid is None or price > book.best_bid + EPS:
                continue
        else:
            continue
        if not 0 < price < 1:
            continue
        sizes, _ = split_even(abs(delta), max_order_usd / price, min_size)
        out += [PlannedOrder(t.token_id, t.condition_id, side, price, s, post_only=False, time_in_force="FAK",  # type: ignore[arg-type]
                             strategy=t.strategy, reason=t.reason) for s in sizes]
    return out


def _marks(md: HistoricalMarketData, broker: BacktestBroker) -> dict[str, float]:
    out = {}
    for token, h in broker.ledger.holdings.items():
        p = md.last_price(token, fresh=False)
        out[token] = h.avg_price if p is None else p
    return out


def run_backtest(data: HistoricalData, params: BacktestParams, *,
                 progress: Callable[[int, int], None] | None = None) -> BacktestResult:
    """Replay the leaf + trunk of `params` over `data` from params.start to params.end."""
    p = params
    leaf, validated = build_leaf(p.leaf, p.leaf_params)
    trunk_cfg = dict(p.trunk)
    if p.execution == "taker":
        trunk_cfg["fees"] = "taker"
    trunk = build_trunk(trunk_cfg, min_edge_floor=p.min_edge)
    md = HistoricalMarketData(data, BookModel(p.half_spread, p.depth, p.levels, p.max_price_age), p.resolution_delay)
    broker = BacktestBroker(md, cash=p.capital)
    limits = RiskLimits(
        max_order_usd=p.max_order_usd, max_market_usd=p.max_market_usd, max_event_usd=p.max_event_usd,
        max_total_usd=p.total_cap, max_daily_loss_usd=p.max_daily_loss_usd or math.inf,
        max_drawdown_pct=p.max_drawdown_pct or math.inf, max_orders_per_run=p.max_orders_per_run,
        min_edge=p.min_edge, max_book_age_s=120.0, min_minutes_to_close=p.min_minutes_to_close,
    )
    ttl = timedelta(minutes=p.order_ttl_minutes) if p.order_ttl_minutes else None
    planner = PlannerParams(max_order_usd=p.max_order_usd, price_policy=p.price_policy,  # type: ignore[arg-type]
                            reprice_ticks=p.reprice_ticks, order_ttl=ttl, post_only=p.post_only)
    state, halt = RiskState(), None
    steps: list[StepRecord] = []
    counters: Counter = Counter()
    errors: list[str] = []
    event_peaks: dict[str, float] = {}
    seen: set[str] = set()
    n_steps = int((p.end - p.start) / p.step) + 1
    t = p.start
    i = 0
    while t <= p.end:
        md.set_now(t)
        pf = broker.portfolio()
        universe = md.markets()
        try:
            chosen = leaf.select(universe, t)
        except Exception as e:  # noqa: BLE001 - as the runner: a broken leaf is reported, the run goes on
            counters["errores_select"] += 1
            if len(errors) < 20:
                errors.append(f"{t:%Y-%m-%d %H:%M} select(): {type(e).__name__}: {e}")
            chosen = []
        markets: dict[str, Market] = {}
        for m in chosen:
            markets.setdefault(m.condition_id, md.with_prices(m))
            seen.add(m.condition_id)
        for cid in sorted({q.condition_id for q in pf.positions.values()} | {o.condition_id for o in pf.open_orders}):
            if cid not in markets:
                m = md.market(cid)
                if m is not None:
                    markets[cid] = md.with_prices(m)
        tokens = sorted({tok for m in markets.values() for tok in m.token_ids})
        books = md.books(tokens)
        snap = Snapshot(now=t, markets=markets, books=books, portfolio=pf, history=PathHistory(data, t))
        try:
            signals: list[Signal] = leaf.signals(snap) if markets else []
        except Exception as e:  # noqa: BLE001
            counters["errores_signals"] += 1
            if len(errors) < 20:
                errors.append(f"{t:%Y-%m-%d %H:%M} signals(): {type(e).__name__}: {e}")
            signals = []
        counters["señales"] += len(signals)
        if signals or pf.open_orders or pf.positions:  # as live: risk state rolls on every run with exposure
            budget = Budget(equity_usd=equity(snap), free_cash_usd=pf.free_cash_usd,
                            per_strategy_usd={p.leaf: p.leaf_budget}, max_market_usd=p.max_market_usd,
                            max_event_usd=p.max_event_usd, max_total_usd=p.total_cap)
            targets = trunk.targets(signals, snap, budget)
            if p.execution == "maker":
                plan = build_plan(targets, snap, planner)
                orders, cancels = list(plan.orders), list(plan.cancels)
            else:
                orders, cancels = _taker_orders(targets, snap, p.max_order_usd), [o.order_id for o in pf.open_orders]
            risk = evaluate(orders, snap, limits=limits, state=state, fair=fair_by_token(signals),
                            cancels=cancels, halt=halt)
            state = risk.state
            if risk.write_halt and halt is None:
                halt = risk.write_halt
                counters["halt"] += 1
            counters["órdenes_planeadas"] += len(orders)
            counters["órdenes_bloqueadas"] += len(risk.verdict.blocked)
            for _, why in risk.verdict.blocked:
                counters[f"bloqueo: {why.split('(')[0].strip()[:60]}"] += 1
            if risk.verdict.halt:
                cancels = paused_cancels(pf)
            execute(broker, cancels, risk.verdict.allowed, dry=False, max_order_usd=p.max_order_usd, out=_quiet)
        steps.append(_record(t, md, broker, event_peaks))
        i += 1
        if progress is not None:
            progress(i, n_steps)
        t = t + p.step
    marks = _marks(md, broker)
    open_at_end = {tok: (h.condition_id, h.shares, h.avg_price, marks[tok])
                   for tok, h in broker.ledger.holdings.items() if h.shares > EPS}
    final = steps[-1].equity if steps else p.capital
    counters["llenados"] = len(broker.fills)
    counters["órdenes_enviadas"] = broker.placed
    for k, v in broker.rejected.items():
        counters[f"rechazo: {k}"] += v
    return BacktestResult(p, steps, broker.fills, broker.settlements, open_at_end, final, counters, errors,
                          event_peaks, validated, len(seen))


def _quiet(_: str) -> None:
    return None


def _record(t: datetime, md: HistoricalMarketData, broker: BacktestBroker, peaks: dict[str, float]) -> StepRecord:
    led = broker.ledger
    marks = _marks(md, broker)
    by_event: dict[str, float] = {}
    value = 0.0
    for token, h in led.holdings.items():
        v = h.shares * marks[token]
        value += v
        rec = md.data.by_cid.get(h.condition_id)
        key = event_key(rec.open_view if rec else None, h.condition_id)
        by_event[key] = by_event.get(key, 0.0) + v
    reserved = led.reserved_cash()
    for o in led.orders.values():
        if o.side == "BUY":
            rec = md.data.by_cid.get(o.condition_id)
            key = event_key(rec.open_view if rec else None, o.condition_id)
            by_event[key] = by_event.get(key, 0.0) + o.price * o.shares
    for k, v in by_event.items():
        peaks[k] = max(peaks.get(k, 0.0), v)
    return StepRecord(t, led.cash + value, led.cash, value, reserved, len(led.holdings),
                      max(by_event.values(), default=0.0))


def with_overrides(params: BacktestParams, **kw: Any) -> BacktestParams:
    """A copy with some fields changed; `leaf_params`/`trunk` entries merge instead of replacing."""
    lp = dict(params.leaf_params)
    lp.update(kw.pop("leaf_params", {}) or {})
    tr = dict(params.trunk)
    tr.update(kw.pop("trunk", {}) or {})
    return replace(params, leaf_params=lp, trunk=tr, **kw)

