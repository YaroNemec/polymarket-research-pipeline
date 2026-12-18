"""Contract for oracles: probabilities made from outside data, not from Polymarket prices.

An oracle reads public data that bears on how a market resolves (weather model runs, option
volatility, bookmaker odds, calendars, official statistics, news) and says how likely each
outcome is. It earns a place in the trading system only if, on decisions it could really have
taken, it beats the market price after costs. Rules for every oracle:

- Point in time. A forecast "as of t" uses only data that was public at t. Archives that are
  revised or stitched afterwards (reanalyses, revised statistics, "historical forecast" series
  built from the first hours of each model run) are look-ahead and must not be used.
- One rule for prices. The market price an oracle is compared with is the last tradable price
  known at t: pmidas.explorer.history.prices_at, also for histories fetched outside the
  explorer store (pmidas.oracles.prices.FetchedHistory).
- Events count once. Rows that share an event or a negRisk set share a `cluster`.
- Network, clock and caches live in the oracle's own data module. A Forecast is plain data and
  the leaf that trades it (stratia/leaves/oracle_edge.py) is pure.
- Read only: never place, sign or cancel orders. User-facing text is Spanish.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

import numpy as np
import pandas as pd

from pmidas.models import Forecast, Market

__all__ = ["FRAME_COLUMNS", "Oracle", "check_frame"]

# What Oracle.backtest_frame returns: one row per (decision, token), usually the YES token of a
# binary market (the scoring prices the NO side as 1 - p_market). Optional extra columns are
# kept; `h` (a label such as "24h") makes the scoring report each label apart.
FRAME_COLUMNS: tuple[str, ...] = (
    "oracle",  # Oracle.name
    "condition_id",
    "token_id",
    "cluster",  # one id per event or negRisk set (history.cluster_ids)
    "question",
    "as_of",  # newest input of the forecast was public by then (UTC)
    "t",  # decision time (UTC), as_of <= t
    "p_oracle",  # oracle probability that token_id pays 1
    "p_market",  # last tradable price of token_id known at t (history.prices_at)
    "payout",  # what token_id paid: 1, 0, or a fraction for 50-50 resolutions
    "fee_rate",  # taker fee: rate * (p (1 - p)) ** exponent per share
    "fee_exponent",
    "start_time",
    "closed_time",
    "volume_usd",  # final volume: used only to size capacity, never to select
)


class Oracle(Protocol):
    """Probabilities for one class of markets, from outside data."""

    name: str  # stable id, e.g. "clima.temperatura"
    version: str  # bump when the model changes
    description: str  # Spanish, one line: which markets, which data

    def applies(self, market: Market) -> bool:
        """Cheap test on metadata (question, category, tags): can this oracle price it?"""
        ...

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        """Probabilities for the market's tokens from data public at `as_of`. Empty = no opinion."""
        ...

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        """Past decisions in [since, until) as a FRAME_COLUMNS frame, point in time."""
        ...


def check_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Validate a backtest frame and return it with UTC datetimes. Raises ValueError with the
    first problem found: a frame that breaks the contract would score as if it were real."""
    missing = [c for c in FRAME_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"faltan columnas en el marco del oráculo: {', '.join(missing)}")
    out = df.copy()
    for c in ("as_of", "t", "start_time", "closed_time"):
        s = pd.to_datetime(out[c])
        if s.dt.tz is None:
            raise ValueError(f"la columna {c} debe tener zona horaria (UTC)")
        out[c] = s.dt.tz_convert("UTC")
    for c in ("p_oracle", "p_market", "payout"):
        v = out[c].to_numpy(dtype=float)
        if np.isnan(v).any() or (v < 0).any() or (v > 1).any():
            raise ValueError(f"la columna {c} debe estar en [0, 1] y sin vacíos")
    if (out["as_of"] > out["t"]).any():
        raise ValueError("hay pronósticos con as_of posterior a la decisión (mirarían el futuro)")
    if (out["t"] >= out["closed_time"]).any():
        raise ValueError("hay decisiones tomadas con el mercado ya cerrado")
    if out["cluster"].isna().any():
        raise ValueError("todas las filas necesitan cluster (evento o set negRisk)")
    return out


