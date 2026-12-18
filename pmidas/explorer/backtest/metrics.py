"""What a backtest measured: money, edge per dollar with an honest interval, risk, usage.

The unit of observation is a POSITION (one token held at some point): its cost (buys plus
fees) against what it returned (sells, redemption, or the last known price if still open at the
end). Edge per dollar = sum(pnl) / sum(cost) with stats.ratio_estimate, resampling whole
EVENT groups (event_id joined with negRisk sets, history.cluster_ids): positions in one event
are one bet, not several. Drawdown is stats.max_drawdown on the step-by-step equity curve.

`card()` turns a run into a lenses.base.StrategyCard so the report ranks backtests and lens
findings on one scale; `save()` writes the JSON shared with the report agent.
"""

from __future__ import annotations

import dataclasses
import json
import math
import statistics
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from pmidas.explorer.backtest.data import HistoricalData
from pmidas.explorer.backtest.engine import BacktestResult
from pmidas.explorer.lenses.base import StrategyCard
from pmidas.explorer.stats import Estimate, annualize, max_drawdown, ratio_estimate
from pmidas.fsutil import write_json_atomic
from pmidas.paths import REPORTS_DIR

__all__ = ["card", "clean", "metrics", "positions", "save", "verdict"]

MIN_EVENTS = 30  # below this many independent events no verdict is better than "dudosa"


def positions(res: BacktestResult, data: HistoricalData) -> list[dict[str, Any]]:
    """One row per token traded: cost, return, PnL, dates, event cluster, outcome."""
    rows: dict[str, dict[str, Any]] = {}

    def row(token: str, cid: str) -> dict[str, Any]:
        if token not in rows:
            rec = data.by_cid.get(cid)
            rows[token] = {"token_id": token, "condition_id": cid, "cost": 0.0, "proceeds": 0.0, "shares_bought": 0.0,
                           "fees": 0.0, "first_buy": None, "closed_at": None, "status": "abierta",
                           "cluster": rec.cluster if rec else hash(cid), "category": rec.category if rec else "?",
                           "question": rec.question if rec else cid, "payout": None,
                           "side": ("Yes" if rec and token == rec.yes_token else "No")}
        return rows[token]

    for f in res.fills:
        r = row(f.token_id, f.condition_id)
        r["fees"] += f.fee
        if f.side == "BUY":
            r["cost"] += f.shares * f.price + f.fee
            r["shares_bought"] += f.shares
            r["first_buy"] = r["first_buy"] or f.t
        else:
            r["proceeds"] += f.shares * f.price - f.fee
    for s in res.settlements:
        r = row(s.token_id, s.condition_id)
        r["proceeds"] += s.value
        r["closed_at"], r["status"], r["payout"] = s.t, "cobrada", s.payout
    for token, (cid, shares, _avg, mark) in res.open_at_end.items():
        r = row(token, cid)
        r["proceeds"] += shares * mark
        r["status"] = "abierta al final (a precio de mercado)"
        r["closed_at"] = res.params.end
    out = []
    for r in rows.values():
        if r["cost"] <= 0:
            continue
        r["pnl"] = r["proceeds"] - r["cost"]
        r["avg_price"] = (r["cost"] - r["fees"]) / r["shares_bought"] if r["shares_bought"] else None
        end = r["closed_at"] or res.params.end
        r["hold_days"] = (end - r["first_buy"]).total_seconds() / 86400.0 if r["first_buy"] else None
        out.append(r)
    return sorted(out, key=lambda r: (r["first_buy"], r["token_id"]))


def _scaled(e: Estimate, hold_days: float | None) -> Estimate | None:
    if hold_days is None or not math.isfinite(e.value):
        return None
    return Estimate(annualize(e.value, hold_days), annualize(e.ci_low, hold_days) if math.isfinite(e.ci_low) else math.nan,
                    annualize(e.ci_high, hold_days) if math.isfinite(e.ci_high) else math.nan, e.n, e.level, e.p_value)


def metrics(res: BacktestResult, data: HistoricalData) -> dict[str, Any]:
    p = res.params
    pos = positions(res, data)
    cost = np.array([r["cost"] for r in pos], dtype=float)
    pnl = np.array([r["pnl"] for r in pos], dtype=float)
    clusters = np.array([r["cluster"] for r in pos])
    edge = ratio_estimate(pnl, cost, clusters) if len(pos) else Estimate(math.nan, math.nan, math.nan, 0)
    won = np.array([1.0 if (r["payout"] or 0) >= 1 - 1e-9 else 0.0 for r in pos if r["status"] == "cobrada"])
    eq = np.array([s.equity for s in res.steps], dtype=float)
    dd = max_drawdown(np.maximum(eq, 1e-9)) if len(eq) else 0.0
    days = max((p.end - p.start).total_seconds() / 86400.0, 1e-9)
    bought = sum(f.shares * f.price for f in res.fills if f.side == "BUY")
    holds = [r["hold_days"] for r in pos if r["hold_days"] is not None]
    hold_med = statistics.median(holds) if holds else None
    usage = [(s.positions_value + s.reserved) / s.equity for s in res.steps if s.equity > 0]
    pnl_total = res.final_equity - p.capital
    by_cat: dict[str, dict[str, float]] = defaultdict(lambda: {"posiciones": 0, "costo": 0.0, "pnl": 0.0})
    for r in pos:
        c = by_cat[r["category"]]
        c["posiciones"] += 1
        c["costo"] += r["cost"]
        c["pnl"] += r["pnl"]
    for c in by_cat.values():
        c["ventaja_por_dolar"] = c["pnl"] / c["costo"] if c["costo"] else None
    monthly = _monthly(res)
    worst = sorted(pos, key=lambda r: r["pnl"])[:5]
    events = len(set(clusters.tolist()))
    return {
        "periodo": [p.start.isoformat(), p.end.isoformat()],
        "capital_usd": p.capital,
        "equity_final_usd": res.final_equity,
        "pnl_usd": pnl_total,
        "retorno_sobre_capital": pnl_total / p.capital,
        "retorno_anual_simple": pnl_total / p.capital * 365.0 / days,
        "ventaja_por_dolar": _est(edge),
        "retorno_anualizado_sobre_capital_inmovilizado": _est(_scaled(edge, hold_med)),
        "tasa_de_acierto": float(won.mean()) if len(won) else None,
        "max_drawdown": dd,
        "rotacion": bought / p.capital,
        "rotacion_anual": bought / p.capital * 365.0 / days,
        "comprado_usd": bought,
        "comisiones_usd": sum(f.fee for f in res.fills),
        "uso_de_capital_medio": float(np.mean(usage)) if usage else 0.0,
        "uso_de_capital_max": float(np.max(usage)) if usage else 0.0,
        "exposicion_max_por_evento_usd": max(res.event_peaks.values(), default=0.0),
        "eventos": events,
        "posiciones": len(pos),
        "posiciones_abiertas_al_final": sum(1 for r in pos if r["status"] != "cobrada"),
        "llenados": len(res.fills),
        "llenados_maker": sum(1 for f in res.fills if f.kind == "maker"),
        "llenados_taker": sum(1 for f in res.fills if f.kind == "taker"),
        "dias_de_tenencia_mediana": hold_med,
        "mercados_mirados": res.markets_seen,
        "peores_perdidas": [{"pregunta": r["question"], "lado": r["side"], "categoria": r["category"],
                             "precio_medio": r["avg_price"], "costo_usd": r["cost"], "pnl_usd": r["pnl"],
                             "pago": r["payout"], "estado": r["status"]} for r in worst if r["pnl"] < 0],
        "por_categoria": {k: dict(v) for k, v in sorted(by_cat.items(), key=lambda kv: -kv[1]["costo"])},
        "pnl_mensual_usd": monthly,
        "contadores": dict(sorted(res.counters.items())),
        "errores_de_la_hoja": res.errors,
        "hoja_validada": res.validated,
    }


def _monthly(res: BacktestResult) -> dict[str, float]:
    out: dict[str, float] = {}
    prev = res.params.capital
    for s in res.steps:
        month = s.t.strftime("%Y-%m")
        out[month] = out.get(month, 0.0) + (s.equity - prev)
        prev = s.equity
    return out


def _est(e: Estimate | None) -> dict[str, Any] | None:
    return None if e is None else dataclasses.asdict(e)


def verdict(edge: Estimate, events: int, *, in_sample: bool) -> str:
    """Conservative: tuned (in-sample) results and thin samples never read as "prometedora"."""
    if events >= 2 and math.isfinite(edge.ci_high) and edge.ci_high < 0:
        return "descartada"
    if events >= MIN_EVENTS and not in_sample and math.isfinite(edge.ci_low) and edge.ci_low > 0:
        return "prometedora"
    return "dudosa"


def card(res: BacktestResult, data: HistoricalData, m: dict[str, Any] | None = None, *, in_sample: bool = False,
         label: str = "", description: str = "") -> StrategyCard:
    """The run as a StrategyCard. `in_sample` = parameters chosen on these same data."""
    m = m or metrics(res, data)
    p = res.params
    e = Estimate(**m["ventaja_por_dolar"]) if m["ventaja_por_dolar"] else Estimate(math.nan, math.nan, math.nan, 0)
    ann = m["retorno_anualizado_sobre_capital_inmovilizado"]
    worst = m["peores_perdidas"][0] if m["peores_perdidas"] else None
    worst_txt = (f"peor posición {worst['pnl_usd']:+.2f} USD ({worst['pregunta'][:70]}); max drawdown "
                 f"{m['max_drawdown']:.1%}" if worst else f"sin posiciones perdedoras; max drawdown {m['max_drawdown']:.1%}")
    caveats = [
        f"libros sintéticos: precio histórico ± {p.half_spread:g} redondeado al tick, {p.depth:g} acciones por nivel",
        "universo = mercados resueltos, binarios y no recurrentes con volumen FINAL >= "
        f"{data.min_volume:g} USD (selección con información futura que el motor no puede quitar)",
        "el volumen y la liquidez reales del momento no se conocen: la hoja ve un volumen fijo",
        "historia de 12 h antes de julio de 2026: menos llenados y precios más viejos",
    ]
    if p.execution == "maker":
        caveats.append("llenados maker conservadores: solo si un precio posterior atraviesa el límite por un tick")
    else:
        caveats.append("modo taker de investigación: el planner real nunca cruza el spread")
    if in_sample:
        caveats.append("EN MUESTRA: los parámetros se eligieron con estos mismos datos")
    if not res.validated:
        caveats.append("la hoja no está validada (VALIDATED = False)")
    if data.snapshot_time is not None:
        caveats.append(f"datos de la copia de lectura del {data.snapshot_time:%Y-%m-%d %H:%M} UTC (recolección en curso)")
    tag = label or ("muestra" if in_sample else "fuera_de_muestra")
    return StrategyCard(
        lens="backtest",
        name=f"backtest.{p.leaf}.{p.execution}.{tag}",
        title=f"Backtest de {p.leaf} ({p.execution}, {p.start:%Y-%m-%d} a {p.end:%Y-%m-%d})",
        description=description or f"Hoja {p.leaf} con {json.dumps(dict(p.leaf_params), ensure_ascii=False, default=str)}; "
                                   f"tronco {json.dumps(dict(p.trunk), ensure_ascii=False, default=str)}",
        edge_per_dollar=e,
        events=m["eventos"],
        trades=m["llenados"],
        hold_days_median=m["dias_de_tenencia_mediana"],
        annualized_return=Estimate(**ann) if ann else None,
        worst_case=worst_txt,
        max_drawdown=m["max_drawdown"],
        capacity_usd_per_day=None,
        speed_dependence="ninguna",
        period=(p.start.date().isoformat(), p.end.date().isoformat()),
        verdict=verdict(e, m["eventos"], in_sample=in_sample),  # type: ignore[arg-type]
        caveats=tuple(caveats),
        details={k: m[k] for k in ("pnl_usd", "retorno_sobre_capital", "rotacion", "uso_de_capital_medio",
                                   "posiciones", "tasa_de_acierto", "comisiones_usd")},
    )


def clean(x: Any) -> Any:
    """JSON-safe: numpy scalars to floats, NaN/inf to None, datetimes to ISO, tuples to lists."""
    if dataclasses.is_dataclass(x) and not isinstance(x, type):
        return clean(dataclasses.asdict(x))
    if isinstance(x, dict):
        return {str(k): clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, set)):
        return [clean(v) for v in x]
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.floating, float)):
        v = float(x)
        return v if math.isfinite(v) else None
    if isinstance(x, np.bool_):
        return bool(x)
    if isinstance(x, datetime):
        return x.isoformat()
    return x


def save(name: str, *, params: dict[str, Any], cards: list[StrategyCard], metrics_: dict[str, Any],
         snapshot_time: datetime | None, out_dir: Path | None = None, now: datetime | None = None) -> Path:
    """reports/backtests/<name>_<fecha>.json in the format shared with the report."""
    now = now or datetime.now(UTC)
    out_dir = out_dir or (REPORTS_DIR / "backtests")
    path = out_dir / f"{name}_{now:%Y-%m-%d_%H%M%S}.json"
    doc = {
        "snapshot_time": snapshot_time.isoformat() if snapshot_time else None,
        "generated_at": now.isoformat(timespec="seconds"),
        "source": "backtest",
        "params": clean(params),
        "cards": [clean(dataclasses.asdict(c)) for c in cards],
        "metrics": clean(metrics_),
    }
    write_json_atomic(path, doc)
    return path
