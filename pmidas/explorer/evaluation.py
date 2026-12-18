"""What a trade found in the history would have cost and earned, for the lenses.

history.py says WHEN a price was known. This module says what buying at it would have cost
(ask = price + half-spread rounded up to Polymarket's dynamic tick, plus the taker fee of
core.fees), how a set of such trades did (edge with event-clustered intervals, hit rate, hold
time, worst cases, a capped portfolio, capacity) and how to split decisions into a discovery
period and a later confirmation period.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Sequence

import numpy as np
import pandas as pd

from pmidas.config import parse_duration
from pmidas.explorer.history import epoch_seconds
from pmidas.explorer.stats import annualize_estimate, capped_portfolio, ratio_estimate, tail_aware_estimate, worst_period
from pmidas.models import FeeSchedule

__all__ = [
    "MAX_ASK", "buy_cost", "check_fee_matches_core", "evaluate_trades", "fee_per_share", "holdout_masks",
    "parse_horizons", "side_returns",
]

MAX_ASK = 0.999  # nobody sells a share that pays at most 1 for 1 or more


# ------------------------------------------------------------------------------- costs


def fee_per_share(rate: np.ndarray | float, exponent: np.ndarray | float, price: np.ndarray | float) -> np.ndarray:
    """Taker fee per share, vectorized: rate * (p (1 - p)) ** exponent, as FeeSchedule.taker_fee."""
    p = np.asarray(price, dtype=float)
    return np.asarray(rate, dtype=float) * (p * (1.0 - p)) ** np.asarray(exponent, dtype=float)


def buy_cost(price: np.ndarray | float, half_spread: float, rate: np.ndarray | float = 0.0,
             exponent: np.ndarray | float = 1.0) -> tuple[np.ndarray, np.ndarray]:
    """(ask, all-in cost per share) of buying a side whose history price is `price`.

    A history point is a trade or a midpoint, not an offer: a buyer pays the ask. Model it as
    price + half-spread, rounded UP to Polymarket's tick (0.01, or 0.001 beyond 4c/96c) and
    capped at 0.999; then add the taker fee of core.fees at that ask.
    """
    raw = np.asarray(price, dtype=float) + half_spread
    tick = np.where((raw > 0.96) | (raw < 0.04), 0.001, 0.01)
    ask = np.minimum(np.ceil(np.round(raw / tick, 6)) * tick, MAX_ASK)
    return ask, ask + fee_per_share(rate, exponent, ask)


def check_fee_matches_core(rate: float, exponent: float, price: float) -> bool:
    """True when the vectorized fee equals core's FeeSchedule (guards against drift)."""
    core = FeeSchedule(taker_rate=rate, exponent=exponent).taker_fee(1.0, price)
    return bool(abs(float(fee_per_share(rate, exponent, price)) - core) < 1e-12)


# ------------------------------------------------------------------------- trade evaluation


def parse_horizons(spec: str | Sequence[str]) -> dict[str, timedelta]:
    """"6h,1d,7d" -> {"6h": 6 hours, ...}. Every item needs its unit (m, h, d or w): a bare
    number would silently mean minutes."""
    out: dict[str, timedelta] = {}
    for item in (spec.split(",") if isinstance(spec, str) else list(spec)):
        item = str(item).strip()
        if not item:
            continue
        if not item[-1:].isalpha():
            raise ValueError(f"horizonte sin unidad: {item!r} (usa por ejemplo 6h, 1d, 7d)")
        out[item] = parse_duration(item)
    return out


def holdout_masks(df: pd.DataFrame, cutoff: datetime) -> tuple[np.ndarray, np.ndarray]:
    """(discovery, confirmation) rows. Discovery: markets closed before the cutoff, so nothing
    after it is seen. Confirmation: decisions taken at or after it. Rows straddling the cutoff
    (decided before, closed after) belong to neither."""
    disc = (df["closed_time"] < cutoff).to_numpy()
    oos = (df["t"] >= cutoff).to_numpy()
    return disc, oos


def side_returns(price_side: np.ndarray, payout_side: np.ndarray, half_spread: float, rate: np.ndarray,
                 exponent: np.ndarray) -> np.ndarray:
    """Return per dollar staked of buying a side at the modelled ask and holding to resolution."""
    _, cost = buy_cost(price_side, half_spread, rate, exponent)
    return np.asarray(payout_side, dtype=float) / cost - 1.0


def evaluate_trades(df: pd.DataFrame, ret: np.ndarray, *, n_boot: int = 1000, seed: int = 0,
                    capital: float = 1000.0, max_fraction: float = 0.05, participation: float = 0.05) -> dict:
    """Every number a strategy card needs, for trades `df` (one row per trade, with t,
    closed_time, start_time, cluster, payout_side, question, volume_usd) and their returns.

    Capital is tied up from the decision to closed_time (payment may come later). Capacity is a
    rough proxy: `participation` of each market's average daily volume (final volume over its
    life: known only afterwards, so used for sizing, never for selecting), per day of the period.
    """
    ret = np.asarray(ret, dtype=float)
    ones = np.ones_like(ret)
    clusters = df["cluster"].to_numpy()
    est = tail_aware_estimate(ret, clusters, n_boot=n_boot, seed=seed)
    won = (df["payout_side"].to_numpy(dtype=float) >= 0.999).astype(float)
    hit = ratio_estimate(won, ones, clusters, n_boot=n_boot, seed=seed)
    hold = ((df["closed_time"] - df["t"]) / pd.Timedelta(days=1)).to_numpy(dtype=float)
    hold_median = float(np.median(hold)) if len(hold) else float("nan")
    t_in, t_out = epoch_seconds(df["t"]), epoch_seconds(df["closed_time"])
    month = df["closed_time"].dt.strftime("%Y-%m").to_numpy()
    worst_month, worst_month_ret = worst_period(month, ret, ones)
    order = np.argsort(ret, kind="stable")[:5]
    worst_trades = [
        {"pregunta": str(df["question"].iloc[i]), "cierre": df["closed_time"].iloc[i].date().isoformat(),
         "precio": float(df["price_side"].iloc[i]) if "price_side" in df else float("nan"),
         "retorno": float(ret[i])}
        for i in order if ret[i] < 0
    ]
    losses = ret[ret < 0]
    life = ((df["closed_time"] - df["start_time"].fillna(df["t"] - pd.Timedelta(days=1))) / pd.Timedelta(days=1)
            ).clip(lower=1.0).to_numpy(dtype=float)
    daily_vol = df["volume_usd"].fillna(0).to_numpy(dtype=float) / life
    span = (t_out.max() - t_in.min()) / 86400.0 if len(df) else 0.0
    capacity = participation * float(daily_vol.sum()) / span if span > 0 else float("nan")
    portfolio = (capped_portfolio(t_in, t_out, ret, clusters, capital=capital, max_fraction=max_fraction)
                 if len(df) else {})
    return {
        "edge": est,
        "hit_rate": hit,
        "trades": int(len(df)),
        "events": int(est.n),
        "hold_days_median": hold_median,
        "hold_days_p90": float(np.quantile(hold, 0.9)) if len(hold) else float("nan"),
        "annualized": annualize_estimate(est, hold_median) if np.isfinite(hold_median) else None,
        "loss_rate": float(len(losses) / len(ret)) if len(ret) else float("nan"),
        "mean_loss": float(losses.mean()) if len(losses) else 0.0,
        "worst_trades": worst_trades,
        "worst_month": worst_month,
        "worst_month_return": worst_month_ret,
        "portfolio": portfolio,
        "capacity_usd_per_day": capacity,
        "period": ((df["t"].min().date().isoformat(), df["closed_time"].max().date().isoformat())
                   if len(df) else ("", "")),
    }
