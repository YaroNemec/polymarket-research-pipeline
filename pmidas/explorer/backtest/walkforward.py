"""Walk-forward: choose parameters on a training period, judge them on a later test period.

A backtest that tunes its parameters on the data it reports is a description, not evidence.
Here the grid runs only on [start, cut); the chosen combination (best LOWER bound of the edge
per dollar, among those with enough independent events) then runs once on [cut, end), with a
fresh account. Both are reported; only the test result can earn the verdict "prometedora".

`measure_premium` is the "fair value measured on the train period" of the favorite_hold leaf:
the average of (payout - book mid) of favourites in its price and time window, from markets
whose resolution was public before the cut (closed_time + resolution delay <= cut). Nothing
resolved after the cut can enter, so the test period never informs its own parameters.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import fields
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Sequence

import numpy as np

from pmidas.explorer.backtest.data import HistoricalData, to_s
from pmidas.explorer.backtest.engine import BacktestParams, run_backtest, with_overrides
from pmidas.explorer.backtest.market_data import BookModel, synthetic_book
from pmidas.explorer.backtest.metrics import card, metrics
from pmidas.explorer.stats import Estimate, mean_estimate
from pmidas.stratia.leaves.favorite_hold import FavoriteParams

__all__ = ["expand_grid", "measure_premium", "walk_forward"]

MIN_TRAIN_EVENTS = 20


def expand_grid(grid: Mapping[str, Sequence[Any]]) -> list[dict[str, Any]]:
    """Every combination of the grid, in a stable order. Empty grid = one empty combination."""
    keys = sorted(grid)
    return [dict(zip(keys, vals)) for vals in itertools.product(*(list(grid[k]) for k in keys))]


def measure_premium(data: HistoricalData, start: datetime, cut: datetime, leaf_params: Mapping[str, Any], *,
                    half_spread: float = 0.01, resolution_delay: timedelta = timedelta(hours=6),
                    max_price_age: timedelta = timedelta(days=2), every: timedelta = timedelta(hours=6)) -> dict[str, Any]:
    """Average payout minus book mid of the favourites the leaf would look at, on [start, cut).

    Decision times are a grid on each market's scheduled end (end - h, h from the leaf's
    min to max hours every `every`), kept only while the market was open. Rows of one event
    are resampled together. Returns the Estimate and the counts behind it.
    """
    known = {f.name for f in fields(FavoriteParams)}
    p = FavoriteParams(**{k: (tuple(v) if k == "exclude_categories" else v)
                          for k, v in leaf_params.items() if k in known})
    excluded = {c.strip().lower() for c in p.exclude_categories}
    model = BookModel(half_spread=half_spread, max_price_age=max_price_age)
    s0, s1, delay = to_s(start), to_s(cut), int(resolution_delay.total_seconds())
    hours = np.arange(p.min_hours_to_end, p.max_hours_to_end + 1e-9, every.total_seconds() / 3600.0)
    vals: list[float] = []
    prices: list[float] = []
    clusters: list[int] = []
    for m in data.markets:
        if m.close + delay > s1:
            continue  # its result was not public at the cut
        if m.open_view.neg_risk and not p.include_neg_risk:
            continue
        if m.category.strip().lower() in excluded:
            continue
        for h in hours:
            t = m.end - int(h * 3600)
            if t < s0 or t >= s1 or t < m.start or t >= m.close:
                continue
            hit = data.last_known(m.yes_token, t, model.max_price_age.total_seconds())
            if hit is None:
                continue
            yes = hit[0]
            for token, px in ((m.yes_token, yes), (m.no_token, 1.0 - yes)):
                mid = synthetic_book(token, px, start, model).mid
                if mid is None or not p.min_price <= mid <= p.max_price:
                    continue
                vals.append(m.payout(token) - mid)
                prices.append(mid)
                clusters.append(m.cluster)
    est = mean_estimate(vals, clusters) if vals else Estimate(math.nan, math.nan, math.nan, 0)
    return {"prima": est, "filas": len(vals), "eventos": est.n,
            "precio_medio": float(np.mean(prices)) if prices else None,
            "tasa_de_acierto": float(np.mean([v + q >= 1 - 1e-9 for v, q in zip(vals, prices)])) if vals else None}


def _score(m: dict[str, Any]) -> tuple[float, float]:
    e = m["ventaja_por_dolar"] or {}
    lo = e.get("ci_low")
    return (lo if lo is not None and math.isfinite(lo) else -math.inf, m["pnl_usd"])


def walk_forward(data: HistoricalData, base: BacktestParams, grid: Mapping[str, Sequence[Any]], cut: datetime, *,
                 measure: bool = False, min_events: int = MIN_TRAIN_EVENTS,
                 progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Grid on [base.start, cut), the chosen combination on [cut, base.end). Leaf params only.

    With `measure`, each combination's `premium` is measured on the training period first
    (unless the grid sets it), as a live user would do before switching the leaf on.
    """
    if not base.start < cut < base.end:
        raise ValueError("el corte debe caer dentro del periodo")
    say = progress or (lambda _: None)
    train, test = with_overrides(base, end=cut), with_overrides(base, start=cut)
    rows: list[dict[str, Any]] = []
    combos = expand_grid(grid)
    for i, combo in enumerate(combos, 1):
        lp = dict(combo)
        prem = None
        if measure and "premium" not in combo:
            prem = measure_premium(data, base.start, cut, {**base.leaf_params, **combo}, half_spread=base.half_spread,
                                   resolution_delay=base.resolution_delay, max_price_age=base.max_price_age)
            value = prem["prima"].value
            lp["premium"] = round(value, 4) if math.isfinite(value) else 0.0
        res = run_backtest(data, with_overrides(train, leaf_params=lp))
        m = metrics(res, data)
        rows.append({"combinacion": combo, "parametros_hoja": lp, "prima_medida": prem, "res": res, "metricas": m})
        e = m["ventaja_por_dolar"] or {}
        say(f"  entrenamiento {i}/{len(combos)} {combo or '(base)'}: {_premium_text(prem)}{m['posiciones']} posiciones, "
            f"{m['eventos']} eventos, PnL {m['pnl_usd']:+.2f} USD, ventaja/$ {(e.get('value') or math.nan):+.4f}")
    enough = [r for r in rows if r["metricas"]["eventos"] >= min_events]
    pool = enough or rows
    chosen = max(pool, key=lambda r: _score(r["metricas"]))
    if enough:
        note = ""
    elif not any(r["metricas"]["posiciones"] for r in rows):
        note = ("ninguna combinación operó en entrenamiento: con esos parámetros (y la prima medida, si se midió) "
                "ningún precio deja ventaja tras spread y comisión; la prueba aplica la primera combinación")
    else:
        note = (f"ninguna combinación llegó a {min_events} eventos en entrenamiento: se elige la de mayor cota "
                f"inferior igualmente, con muy poca evidencia")
    test_res = run_backtest(data, with_overrides(test, leaf_params=chosen["parametros_hoja"]))
    test_m = metrics(test_res, data)
    cards = [card(chosen["res"], data, chosen["metricas"], in_sample=True, label="entrenamiento"),
             card(test_res, data, test_m, in_sample=False, label="prueba")]
    return {
        "corte": cut.isoformat(),
        "entrenamiento": [{"combinacion": r["combinacion"], "parametros_hoja": r["parametros_hoja"],
                           "prima_medida": r["prima_medida"], "metricas": _summary(r["metricas"])} for r in rows],
        "elegidos": chosen["parametros_hoja"],
        "nota": note,
        "metricas_entrenamiento": chosen["metricas"],
        "metricas_prueba": test_m,
        "cards": cards,
        "resultados": (chosen["res"], test_res),
    }


def _premium_text(prem: dict[str, Any] | None) -> str:
    if not prem:
        return ""
    e = prem["prima"]
    if not math.isfinite(e.value):
        return "prima sin datos; "
    return (f"prima medida {e.value:+.4f} [{e.ci_low:+.4f}, {e.ci_high:+.4f}] (acierto {prem['tasa_de_acierto']:.3f} a "
            f"precio {prem['precio_medio']:.3f}, {prem['eventos']} eventos); ")


def _summary(m: dict[str, Any]) -> dict[str, Any]:
    keys = ("pnl_usd", "retorno_sobre_capital", "ventaja_por_dolar", "eventos", "posiciones", "llenados",
            "max_drawdown", "tasa_de_acierto")
    return {k: m[k] for k in keys}
