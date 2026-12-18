"""How an oracle is judged: against the market price at the same moment, after costs.

Three questions, in this order, on a FRAME_COLUMNS frame (oracles.base):

1. Does it know something the price does not? Brier score of the oracle against the market's
   price on the same rows, and the trust weight w that blends them best,
   fair = market + w (oracle - market). w near 0: the oracle adds nothing the price did not
   already know. Near 1: the price adds nothing to the oracle. Both with intervals that
   resample events, never single markets.
2. Would trading the disagreement have paid? Buy the side the blended fair value favours when
   it beats the all-in cost (ask = price + half-spread rounded to the tick, plus the taker fee)
   by at least `min_edge`, hold to resolution, at most one position per market (its first
   qualifying decision).
3. Does it hold on data the choices never saw? `min_edge` is picked on the discovery period
   (markets closed before the cutoff) with a Bonferroni filter over the grid; the verdict comes
   from decisions after the cutoff with the explorer's rule (stats.holdout_verdict), so oracle
   cards rank on the same scale as the lenses' cards.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

import numpy as np
import pandas as pd

from pmidas.explorer import evaluation as E
from pmidas.explorer.lenses.base import StrategyCard
from pmidas.explorer.stats import Estimate, holdout_verdict, one_sided_p, ratio_estimate, tail_aware_estimate
from pmidas.oracles.base import check_frame

__all__ = ["OracleScore", "blend", "brier_gain", "calibration_table", "evaluate", "trades", "trust_weight"]

EDGE_GRID = (0.02, 0.05, 0.10)
CALIBRATION_EDGES = (0.0, 0.05, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 1.0001)


def blend(frame: pd.DataFrame, weight: float) -> np.ndarray:
    """fair = market + weight * (oracle - market), clipped to [0, 1]."""
    m = frame["p_market"].to_numpy(dtype=float)
    return np.clip(m + weight * (frame["p_oracle"].to_numpy(dtype=float) - m), 0.0, 1.0)


def brier_gain(frame: pd.DataFrame, *, n_boot: int = 1000, seed: int = 0) -> dict[str, Any]:
    """Brier scores of oracle and market and the oracle's gain (market minus oracle, positive =
    oracle better) per row, with an interval that resamples clusters."""
    y = frame["payout"].to_numpy(dtype=float)
    o = frame["p_oracle"].to_numpy(dtype=float)
    m = frame["p_market"].to_numpy(dtype=float)
    bo, bm = (o - y) ** 2, (m - y) ** 2
    gain = ratio_estimate(bm - bo, np.ones_like(y), frame["cluster"].to_numpy(), n_boot=n_boot, seed=seed)
    mean_bm = float(bm.mean()) if len(y) else math.nan
    return {
        "filas": int(len(y)),
        "brier_oraculo": float(bo.mean()) if len(y) else math.nan,
        "brier_mercado": mean_bm,
        "ganancia": gain,
        "habilidad": float(1.0 - bo.mean() / mean_bm) if len(y) and mean_bm > 0 else math.nan,
    }


def trust_weight(frame: pd.DataFrame, *, n_boot: int = 1000, seed: int = 0) -> Estimate:
    """Least-squares w in y ~ market + w (oracle - market), resampling clusters for the interval."""
    y = frame["payout"].to_numpy(dtype=float)
    m = frame["p_market"].to_numpy(dtype=float)
    d = frame["p_oracle"].to_numpy(dtype=float) - m
    codes, uniq = pd.factorize(frame["cluster"].astype(str))
    if len(uniq) < 2 or float(np.sum(d * d)) <= 0:
        return Estimate(math.nan, math.nan, math.nan, len(uniq))
    num = np.bincount(codes, weights=(y - m) * d, minlength=len(uniq))
    den = np.bincount(codes, weights=d * d, minlength=len(uniq))
    w = float(num.sum() / den.sum())
    rng = np.random.default_rng(seed)
    draws = rng.integers(0, len(uniq), size=(n_boot, len(uniq)))
    dd = den[draws].sum(axis=1)
    ws = np.where(dd > 0, num[draws].sum(axis=1) / np.where(dd > 0, dd, 1.0), np.nan)
    lo, hi = np.nanquantile(ws, [0.025, 0.975])
    return Estimate(w, float(lo), float(hi), len(uniq))


def calibration_table(frame: pd.DataFrame, edges: Sequence[float] = CALIBRATION_EDGES) -> pd.DataFrame:
    """Per oracle-probability bucket: rows, events, mean oracle p, mean market p, what happened."""
    if frame.empty:
        return pd.DataFrame(columns=["tramo", "filas", "eventos", "oraculo", "mercado", "real"])
    b = pd.cut(frame["p_oracle"], list(edges), right=False)
    g = frame.assign(_b=b).groupby("_b", observed=True)
    out = pd.DataFrame({
        "filas": g.size(),
        "eventos": g["cluster"].nunique(),
        "oraculo": g["p_oracle"].mean(),
        "mercado": g["p_market"].mean(),
        "real": g["payout"].mean(),
    }).reset_index()
    out["tramo"] = [f"{iv.left * 100:.0f}–{min(iv.right, 1.0) * 100:.0f}%" for iv in out.pop("_b")]
    return out[["tramo", "filas", "eventos", "oraculo", "mercado", "real"]]


def trades(frame: pd.DataFrame, *, half_spread: float, min_edge: float, weight: float = 1.0,
           first_only: bool = True) -> pd.DataFrame:
    """The positions the blended fair value would have taken, with their return per dollar.

    For each row: buy YES (the row's token) when fair - cost(YES) >= min_edge, or NO when
    (1 - fair) - cost(NO) >= min_edge, whichever edge is larger. NO is priced 1 - p_market.
    """
    if frame.empty:
        return frame.assign(side=pd.Series(dtype=object), price_side=np.nan, payout_side=np.nan, ret=np.nan)
    fair = blend(frame, weight)
    m = frame["p_market"].to_numpy(dtype=float)
    rate, expo = frame["fee_rate"].fillna(0).to_numpy(dtype=float), frame["fee_exponent"].fillna(1).to_numpy(dtype=float)
    _, cost_yes = E.buy_cost(m, half_spread, rate, expo)
    _, cost_no = E.buy_cost(1.0 - m, half_spread, rate, expo)
    edge_yes, edge_no = fair - cost_yes, (1.0 - fair) - cost_no
    buy_yes = (edge_yes >= min_edge) & (edge_yes >= edge_no) & (cost_yes < 1.0)
    buy_no = ~buy_yes & (edge_no >= min_edge) & (cost_no < 1.0)
    out = frame.assign(side=np.where(buy_yes, "SI", np.where(buy_no, "NO", "")), edge=np.where(buy_yes, edge_yes, edge_no))
    out = out[buy_yes | buy_no].copy()
    if first_only and len(out):
        out = out.sort_values(["t", "condition_id"], kind="stable").drop_duplicates("condition_id", keep="first")
    yes = (out["side"] == "SI").to_numpy()
    out["price_side"] = np.where(yes, out["p_market"], 1.0 - out["p_market"])
    out["payout_side"] = np.where(yes, out["payout"], 1.0 - out["payout"])
    out["ret"] = E.side_returns(out["price_side"].to_numpy(dtype=float), out["payout_side"].to_numpy(dtype=float),
                                half_spread, out["fee_rate"].fillna(0).to_numpy(dtype=float),
                                out["fee_exponent"].fillna(1).to_numpy(dtype=float))
    return out.reset_index(drop=True)


@dataclass(frozen=True)
class OracleScore:
    """Everything the oracle report shows for one oracle (and one `h` label, if any)."""

    oracle: str
    label: str
    rows: int
    events: int
    period: tuple[str, str]
    brier_all: dict[str, Any]
    brier_confirmation: dict[str, Any]
    weight: Estimate  # trust weight, fitted on the discovery period
    calibration: pd.DataFrame
    grid: list[dict[str, Any]]  # min_edge candidates on the discovery period
    chosen_edge: float | None
    survived_discovery: bool
    confirmation: dict[str, Any] | None  # evaluation.evaluate_trades on decisions after the cutoff
    card: StrategyCard | None
    params: dict[str, Any] = field(default_factory=dict)


def evaluate(frame: pd.DataFrame, *, cutoff: datetime, half_spread: float = 0.01,
             edges: Sequence[float] = EDGE_GRID, weight: float | None = None, label: str = "",
             n_boot: int = 1000, seed: int = 0, capital: float = 1000.0, max_fraction: float = 0.05,
             alpha: float = 0.05) -> OracleScore:
    """Score one oracle frame. `weight=None` fits the trust weight on the discovery period
    (clipped to [0, 1]); a number fixes it."""
    df = check_frame(frame).reset_index(drop=True)
    name = str(df["oracle"].iloc[0]) if len(df) else ""
    disc, oos = E.holdout_masks(df, cutoff)
    d_df, o_df = df[disc], df[oos]
    w_est = trust_weight(d_df, n_boot=n_boot, seed=seed)
    w = float(weight) if weight is not None else (min(max(w_est.value, 0.0), 1.0) if math.isfinite(w_est.value) else 1.0)
    grid = []
    for e in edges:
        tr = trades(d_df, half_spread=half_spread, min_edge=e, weight=w)
        est = (tail_aware_estimate(tr["ret"].to_numpy(), tr["cluster"].to_numpy(), n_boot=n_boot, seed=seed)
               if len(tr) >= 2 else Estimate(math.nan, math.nan, math.nan, int(tr["cluster"].nunique()) if len(tr) else 0))
        grid.append({"min_edge": e, "operaciones": int(len(tr)), "ventaja": est, "p_una_cola": one_sided_p(est)})
    ok = [g for g in grid if math.isfinite(g["p_una_cola"])]
    best = min(ok, key=lambda g: g["p_una_cola"]) if ok else None
    survived = bool(best and best["ventaja"].value > 0 and best["p_una_cola"] * len(edges) < alpha)
    chosen = best["min_edge"] if best else None
    confirmation, card = None, None
    if chosen is not None:
        tr = trades(o_df, half_spread=half_spread, min_edge=chosen, weight=w)
        if len(tr) >= 2:
            confirmation = E.evaluate_trades(tr, tr["ret"].to_numpy(), n_boot=n_boot, seed=seed, capital=capital,
                                             max_fraction=max_fraction)
            verdict = holdout_verdict(confirmation["edge"], survived)
            card = _card(name, label, confirmation, verdict, chosen, w, half_spread, cutoff, best)
    return OracleScore(
        oracle=name, label=label, rows=int(len(df)), events=int(df["cluster"].nunique()),
        period=((df["t"].min().date().isoformat(), df["closed_time"].max().date().isoformat()) if len(df) else ("", "")),
        brier_all=brier_gain(df, n_boot=n_boot, seed=seed), brier_confirmation=brier_gain(o_df, n_boot=n_boot, seed=seed),
        weight=w_est, calibration=calibration_table(df), grid=grid, chosen_edge=chosen, survived_discovery=survived,
        confirmation=confirmation, card=card,
        params={"corte": cutoff.date().isoformat(), "medio_spread": half_spread, "peso_usado": w, "capital": capital,
                "max_fraccion": max_fraction, "grilla": list(edges), "alfa": alpha},
    )


def _card(name: str, label: str, ev: dict, verdict: str, edge: float, w: float, half_spread: float,
          cutoff: datetime, best: dict) -> StrategyCard:
    tag = f" ({label})" if label else ""
    port = ev["portfolio"]
    worst = ev["worst_trades"][0] if ev["worst_trades"] else None
    worst_txt = (f"Peor operación: {worst['retorno']:+.0%} de lo apostado («{worst['pregunta'][:80]}», {worst['cierre']}). "
                 if worst else "Sin operaciones perdedoras. ")
    worst_txt += f"Peor mes: {ev['worst_month_return']:+.1%} por dólar ({ev['worst_month']})."
    desc = (f"Precio justo = precio del mercado + {w:.2f} × (oráculo − mercado). Comprar el lado que ese precio favorece "
            f"cuando supera el costo total (ask = precio + {half_spread * 100:g}¢ redondeado al tick, más comisión) en "
            f"al menos {edge * 100:g}¢ por acción, una posición por mercado, y mantener hasta la resolución.")
    return StrategyCard(
        lens="oraculos", name=f"oraculo.{name}{'.' + label if label else ''}", title=f"Oráculo {name}{tag}",
        description=desc, edge_per_dollar=ev["edge"], events=ev["events"], trades=ev["trades"],
        hold_days_median=ev["hold_days_median"], annualized_return=ev["annualized"], worst_case=worst_txt,
        max_drawdown=port.get("max_drawdown"), capacity_usd_per_day=ev["capacity_usd_per_day"],
        speed_dependence="baja", period=ev["period"], verdict=verdict,  # type: ignore[arg-type]
        caveats=(f"Cifras del período de confirmación (decisiones desde {cutoff.date().isoformat()}); el umbral y el peso "
                 "se eligieron antes, con el descubrimiento.",
                 f"Descubrimiento: ventaja {best['ventaja'].value:+.1%} por dólar, p de una cola {best['p_una_cola']:.3f} "
                 "(Bonferroni sobre la grilla de umbrales)."),
        details={"umbral": edge, "peso": w, "acierto": ev["hit_rate"].value, "cartera": port, "peores": ev["worst_trades"]},
    )
