"""From bookmaker odds to probabilities, and when those odds were public.

Bookmakers price 1X2 with a margin: the inverse odds add up to more than 1. Three standard ways
to take it out, all exact for three outcomes:

- proportional: divide each inverse odd by their sum.
- shin: Shin's model, where the margin protects the bookmaker from insiders; it shrinks
  longshots more than favourites (solved for the insider share z).
- power: raise each inverse odd to the k that makes them sum to 1; also shades longshots.

Which method and which bookmaker column to use is decided on matches played before the cutoff
only (`choose_method`), by log loss. Pinnacle is not a candidate: football-data stopped
publishing it in the 2026/27 files, so a choice that needs it could not be used afterwards.

Collection times (football-data notes.txt): pre-closing odds are collected on Friday
afternoons for weekend games and on Tuesday afternoons for midweek games. We take the latest
reading of "afternoon", 18:00 UK time, as the moment they were public (`collection_time`).
Closing odds are the last ones before kickoff, so they are public at kickoff.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, time, timedelta
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.optimize import brentq

__all__ = [
    "CANDIDATE_SOURCES", "METHODS", "choose_method", "collection_time", "devig", "log_loss", "probabilities",
]

METHODS = ("proporcional", "shin", "potencia")
CANDIDATE_SOURCES = ("BFE", "Avg", "Max", "B365")  # present before and after the cutoff
FALLBACK_SOURCE = "Avg"
UK = ZoneInfo("Europe/London")
COLLECTION_HOUR = time(18, 0)
OUTCOMES = ("H", "D", "A")
OVERROUND = (0.95, 1.30)  # plausible sums of inverse odds (best-of-market can dip below 1)


# ------------------------------------------------------------------------------------ de-vig


def _shin(q: np.ndarray) -> np.ndarray:
    """Shin probabilities for one row of inverse odds q (sum > 1)."""
    total = q.sum()

    def probs(z: float) -> np.ndarray:
        return (np.sqrt(z * z + 4.0 * (1.0 - z) * q * q / total) - z) / (2.0 * (1.0 - z))

    if total <= 1.0:
        return q / total
    z = brentq(lambda z: probs(z).sum() - 1.0, 0.0, 0.999)
    p = probs(z)
    return p / p.sum()


def _power(q: np.ndarray) -> np.ndarray:
    if q.sum() <= 1.0:
        return q / q.sum()
    k = brentq(lambda k: np.sum(q ** k) - 1.0, 1.0, 100.0)
    return q ** k


def devig(odds: np.ndarray, method: str) -> np.ndarray:
    """Rows of decimal odds (n x 3, H D A) -> probabilities summing to 1. Rows with a missing or
    invalid odd, or whose inverse odds add up to an implausible book (outside OVERROUND:
    e.g. an empty exchange quoting 1.01 on every side), come back as NaN."""
    o = np.asarray(odds, dtype=float).reshape(-1, 3)
    out = np.full(o.shape, np.nan)
    ok = np.isfinite(o).all(axis=1) & (o > 1.0).all(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        book = np.where(ok, (1.0 / o).sum(axis=1), np.nan)
    ok &= (book >= OVERROUND[0]) & (book <= OVERROUND[1])
    q = 1.0 / o[ok]
    if method == "proporcional":
        out[ok] = q / q.sum(axis=1, keepdims=True)
    elif method in ("shin", "potencia"):
        fn = _shin if method == "shin" else _power
        out[ok] = np.vstack([fn(r) for r in q]) if len(q) else q
    else:
        raise ValueError(f"método desconocido: {method}")
    return out


def odds_matrix(df: pd.DataFrame, source: str, phase: str) -> np.ndarray:
    cols = [f"odds_{source}_{phase}_{o}" for o in OUTCOMES]
    if not all(c in df.columns for c in cols):
        return np.full((len(df), 3), np.nan)
    return df[cols].to_numpy(dtype=float)


def probabilities(df: pd.DataFrame, source: str, method: str, phase: str,
                  fallback: str | None = FALLBACK_SOURCE) -> tuple[np.ndarray, np.ndarray]:
    """(n x 3 probabilities, source used per row). Rows without `source` use `fallback`."""
    p = devig(odds_matrix(df, source, phase), method)
    used = np.where(np.isfinite(p).all(axis=1), source, "")
    if fallback and fallback != source:
        miss = ~np.isfinite(p).all(axis=1)
        if miss.any():
            p[miss] = devig(odds_matrix(df[miss], fallback, phase), method)
            used[miss] = np.where(np.isfinite(p[miss]).all(axis=1), fallback, "")
    return p, used


def log_loss(p: np.ndarray, result: Sequence[str]) -> np.ndarray:
    """Per-row log loss of 1X2 probabilities against results H/D/A."""
    idx = pd.Series(list(result)).map({o: i for i, o in enumerate(OUTCOMES)}).to_numpy(dtype=float)
    out = np.full(len(idx), np.nan)
    ok = np.isfinite(idx) & np.isfinite(p).all(axis=1)
    rows = np.flatnonzero(ok)
    out[ok] = -np.log(np.clip(p[rows, idx[ok].astype(int)], 1e-12, 1.0))
    return out


def choose_method(odds: pd.DataFrame, phase: str, cutoff: datetime,
                  sources: Iterable[str] = CANDIDATE_SOURCES, methods: Iterable[str] = METHODS) -> dict:
    """Pick (source, method) with the lowest mean log loss on matches before `cutoff` that
    every candidate source priced (a fair race). Returns the choice and the whole table."""
    sources, methods = list(sources), list(methods)
    before = odds[pd.to_datetime(odds["kickoff_fd"], utc=True) < pd.Timestamp(cutoff)]
    before = before[before["result"].isin(OUTCOMES)]
    have = np.ones(len(before), dtype=bool)
    for s in sources:
        have &= np.isfinite(odds_matrix(before, s, phase)).all(axis=1)
    sample = before[have]
    table = []
    for s in sources:
        for m in methods:
            ll = log_loss(devig(odds_matrix(sample, s, phase), m), sample["result"])
            table.append({"fuente": s, "metodo": m, "log_loss": float(np.nanmean(ll)) if len(ll) else math.nan,
                          "partidos": int(np.isfinite(ll).sum())})
    ok = [r for r in table if math.isfinite(r["log_loss"])]
    best = min(ok, key=lambda r: r["log_loss"]) if ok else {"fuente": FALLBACK_SOURCE, "metodo": "proporcional"}
    return {"fase": phase, "fuente": best["fuente"], "metodo": best["metodo"], "corte": cutoff.date().isoformat(),
            "tabla": table}


# ------------------------------------------------------------------------------ timestamps


def collection_time(match_date: object) -> datetime:
    """When football-data's pre-closing odds for a match on `match_date` (its UK date) were
    public: Tuesday 18:00 UK for Tuesday-Thursday games, Friday 18:00 UK for Friday-Monday."""
    d = pd.Timestamp(match_date).date()
    wd = d.weekday()  # Monday 0
    back = wd - 1 if wd in (1, 2, 3) else (wd - 4) % 7
    day = d - timedelta(days=back)
    return datetime.combine(day, COLLECTION_HOUR, tzinfo=UK).astimezone(UTC)


def collection_times(dates: Iterable[object]) -> pd.Series:
    return pd.Series([collection_time(d) for d in dates], dtype="datetime64[ns, UTC]")
