"""The crypto oracle's model: a zero-drift, fat-tailed law of log returns scaled by volatility.

z = log(S_T / S_0) / (sigma sqrt(tau)), with sigma the annualized volatility known at the
forecast (Deribit DVOL for BTC and ETH, realized volatility of Binance hourly returns for the
others) and tau in years of 365 days. z follows k * t_nu / sqrt(nu / (nu - 2)): a Student-t
of unit variance stretched by k. k absorbs the gap between implied (or realized) and future
volatility; nu the fat tails. Both are fitted per volatility source and horizon on Binance
history before the cutoff only (fit_params), and interpolated in log tau.

Volatility is not spread evenly over the week: Saturday's hours carry about half the average
variance and the hours after 9:30 ET on weekdays about twice. `season_profile` measures the
mean share of variance of each hour of the week (New York time) on Binance before the cutoff;
a window's variance is sigma^2 tau times the profile's mean over that window (`variance_factor`),
so a Saturday noon market is not priced with a weekday's spread. The fit uses the same factor.

Touch markets use the same idea on the running maximum (or minimum): m = log(max S / S_0) /
(sigma sqrt(tau)) >= 0, with P(m >= b) = 2 P(X >= b) (the reflection principle) and its own
(k, nu) fitted on the empirical extremes of hourly highs and lows, so jumps and the 1-minute
monitoring of the rules are in the fit rather than in a correction formula. Up and down
extremes are pooled ("touch"): zero drift means no side is favoured. Separate "up"/"down"
fits are kept only as diagnostics (before July 2026 falls were wider than rallies, which is
mostly that period's trend).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Literal, Mapping, Sequence

import numpy as np
import pandas as pd
from scipy import optimize, stats

__all__ = [
    "FIT_HORIZONS_H", "Params", "fit_params", "fit_scaled_t", "prob", "realized_vol", "scaled_t_sf",
    "season_profile", "spot_and_extremes", "variance_factor",
]

log = logging.getLogger(__name__)

YEAR_H = 365.0 * 24.0
FIT_HORIZONS_H = (6, 12, 24, 48, 72, 120, 168, 336, 720)
Stat = Literal["end", "touch", "up", "down"]
STATS = ("end", "touch", "up", "down")  # touch = up and down pooled (zero drift); up/down: diagnostics
P_FLOOR = 0.0005
WEEK_H = 168
ET = "America/New_York"
_MONDAY = pd.Timestamp("1970-01-05")  # a Monday, 00:00 New York wall-clock time


# ------------------------------------------------------------------------------- distribution


def scaled_t_sf(x: np.ndarray, k: np.ndarray | float, nu: np.ndarray | float) -> np.ndarray:
    """P(Z > x) for Z = k * t_nu / sqrt(nu / (nu - 2)) (unit-variance t stretched by k)."""
    nu = np.asarray(nu, dtype=float)
    c = np.sqrt(nu / (nu - 2.0))
    return stats.t.sf(np.asarray(x, dtype=float) * c / np.asarray(k, dtype=float), nu)


def fit_scaled_t(z: np.ndarray, *, half: bool = False) -> tuple[float, float]:
    """Maximum-likelihood (k, nu) of a unit-variance t stretched by k; `half` fits the law of
    |X| conditioned on X >= 0 (density 2 f), which is what the reflection principle gives."""
    z = np.asarray(z, dtype=float)
    z = z[np.isfinite(z)]
    if half:
        z = np.maximum(z, 0.0)

    def nll(theta: np.ndarray) -> float:
        k, nu = float(np.exp(theta[0])), 2.05 + float(np.exp(theta[1]))
        c = np.sqrt(nu / (nu - 2.0))
        ll = stats.t.logpdf(z * c / k, nu) + np.log(c / k) + (np.log(2.0) if half else 0.0)
        return -float(np.sum(ll))

    res = optimize.minimize(nll, x0=np.array([0.0, np.log(3.0)]), method="Nelder-Mead",
                            options={"xatol": 1e-4, "fatol": 1e-3, "maxiter": 2000})
    return float(np.exp(res.x[0])), 2.05 + float(np.exp(res.x[1]))


@dataclass(frozen=True)
class Params:
    """Fitted (k, nu) per volatility source and statistic, on a grid of horizons (hours)."""

    horizons_h: tuple[float, ...]
    table: Mapping[str, Mapping[str, tuple[tuple[float, float], ...]]]  # source -> stat -> [(k, nu)]
    fitted_until: str = ""
    counts: Mapping[str, Mapping[str, tuple[int, ...]]] = field(default_factory=dict)
    season: tuple[float, ...] = ()  # variance share of each hour of the week (ET, Monday 00:00 first); () = flat

    def at(self, source: str, stat: str, tau_h: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """(k, nu) for each horizon, linear in log tau, flat beyond the fitted range."""
        grid = np.log(np.asarray(self.horizons_h, dtype=float))
        kv = np.asarray(self.table[source][stat], dtype=float)
        x = np.log(np.clip(np.asarray(tau_h, dtype=float), self.horizons_h[0], self.horizons_h[-1]))
        return np.interp(x, grid, kv[:, 0]), np.interp(x, grid, kv[:, 1])

    def to_json(self) -> dict:
        return {"horizontes_h": list(self.horizons_h), "ajustado_hasta": self.fitted_until,
                "tabla": {s: {st: [list(p) for p in v] for st, v in d.items()} for s, d in self.table.items()},
                "n": {s: {st: list(v) for st, v in d.items()} for s, d in self.counts.items()},
                "estacionalidad": [round(x, 4) for x in self.season]}

    @classmethod
    def from_json(cls, d: dict) -> Params:
        return cls(tuple(d["horizontes_h"]), {s: {st: tuple(tuple(p) for p in v) for st, v in dd.items()}
                                              for s, dd in d["tabla"].items()},
                   d.get("ajustado_hasta", ""), {s: {st: tuple(v) for st, v in dd.items()}
                                                 for s, dd in d.get("n", {}).items()},
                   tuple(d.get("estacionalidad", ())))


# --------------------------------------------------------------------------------- inputs


def realized_vol(kl: pd.DataFrame) -> pd.Series:
    """Annualized realized volatility known at each candle's close: the square root of the mean
    of 0.5 * (7-day) + 0.5 * (30-day) variance of hourly log returns. Indexed by known_at."""
    r = np.log(kl["close"]).diff()
    r2 = (r * r).to_numpy()
    s = pd.Series(r2, index=kl["known_at"])
    v7 = s.rolling(168, min_periods=120).mean()
    v30 = s.rolling(720, min_periods=480).mean()
    return np.sqrt((0.5 * v7 + 0.5 * v30.fillna(v7)) * YEAR_H)


def _asof(times: pd.Series, values: np.ndarray, at: pd.Series) -> np.ndarray:
    """values[last i with times[i] <= at], NaN before the first. `times` sorted ascending."""
    t = _naive(pd.Series(times)).to_numpy(dtype="datetime64[ns]")
    q = _naive(pd.Series(at)).to_numpy(dtype="datetime64[ns]")
    i = np.searchsorted(t, q, side="right") - 1
    out = np.full(len(q), np.nan)
    ok = i >= 0
    out[ok] = np.asarray(values, dtype=float)[i[ok]]
    return out


def _naive(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, utc=True).dt.tz_convert(None)


def spot_and_extremes(kl: pd.DataFrame, as_of: pd.Series, since: pd.Series) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(spot, running high, running low) known at each as_of: the close of the last candle
    closed by then, and the extreme highs/lows of the candles closed by as_of from the one
    containing `since` on (NaN when none: the window has not started). A window that opens at
    a market's creation mid-hour thus counts that whole hour: a touch in its first minutes may
    mark a still-open market as decided (a dropped row), never the reverse."""
    kt = kl["known_at"].reset_index(drop=True)
    spot = _asof(kt, kl["close"].to_numpy(), as_of)
    opens = _naive(kl["open_time"]).to_numpy(dtype="datetime64[ns]")
    known = _naive(kt).to_numpy(dtype="datetime64[ns]")
    lo_i = np.searchsorted(opens, _naive(since).dt.floor("h").to_numpy(dtype="datetime64[ns]"), side="left")
    hi_i = np.searchsorted(known, _naive(as_of).to_numpy(dtype="datetime64[ns]"), side="right")
    highs, lows = kl["high"].to_numpy(dtype=float), kl["low"].to_numpy(dtype=float)
    run_hi = np.full(len(as_of), np.nan)
    run_lo = np.full(len(as_of), np.nan)
    for j, (a, b) in enumerate(zip(lo_i, hi_i)):
        if b > a:
            run_hi[j] = highs[a:b].max()
            run_lo[j] = lows[a:b].min()
    return spot, run_hi, run_lo


# ---------------------------------------------------------------------------------- season


def _week_hours(ts: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    """Hours since a Monday 00:00 on the New York wall clock (fractional)."""
    t = pd.to_datetime(pd.Series(ts), utc=True).dt.tz_convert(ET).dt.tz_localize(None)
    return ((t - _MONDAY) / pd.Timedelta(hours=1)).to_numpy(dtype=float)


def season_profile(candles: Mapping[str, pd.DataFrame], until: pd.Timestamp) -> np.ndarray:
    """Mean share of variance of each of the 168 hours of the week, pooled over coins, from
    hourly returns known before `until`. Each squared return is divided by its coin's trailing
    30-day mean (so calm and wild months weigh alike) and capped at the 99.5th percentile (so a
    few crashes do not make an hour); the result is smoothed over neighbouring hours and has
    mean 1."""
    sums, counts = np.zeros(WEEK_H), np.zeros(WEEK_H)
    for kl in candles.values():
        kl = kl[kl["known_at"] <= until]
        r = np.log(kl["close"].to_numpy(dtype=float))
        r2 = np.diff(r, prepend=np.nan) ** 2
        level = pd.Series(r2).rolling(720, min_periods=480).mean().shift(1).to_numpy()
        x = r2 / level
        ok = np.isfinite(x) & (level > 0)
        x, hours = x[ok], np.floor(_week_hours(kl["open_time"])[ok]).astype(int) % WEEK_H
        x = np.minimum(x, np.quantile(x, 0.995)) if len(x) else x
        sums += np.bincount(hours, weights=x, minlength=WEEK_H)
        counts += np.bincount(hours, minlength=WEEK_H)
    if counts.min() < 50:
        raise ValueError("no hay suficientes horas para medir la estacionalidad")
    prof = sums / counts
    prof = 0.25 * np.roll(prof, 1) + 0.5 * prof + 0.25 * np.roll(prof, -1)
    return prof / prof.mean()


def variance_factor(start: pd.Series, end: pd.Series, season: Sequence[float]) -> np.ndarray:
    """Mean of the hour-of-week profile between each start and end (1 with a flat profile):
    the window's variance relative to an average window of the same length."""
    n = len(pd.Series(start))
    if not len(season):
        return np.ones(n)
    prof = np.asarray(season, dtype=float)
    cum = np.concatenate([[0.0], np.cumsum(prof)])

    def integral(h: np.ndarray) -> np.ndarray:
        weeks, rest = np.floor(h / WEEK_H), np.mod(h, WEEK_H)
        i = np.minimum(np.floor(rest).astype(int), WEEK_H - 1)
        return weeks * cum[-1] + cum[i] + (rest - i) * prof[i]

    a, b = _week_hours(start), _week_hours(end)
    span = b - a
    with np.errstate(invalid="ignore", divide="ignore"):
        out = (integral(b) - integral(a)) / span
    return np.where(np.isfinite(out) & (span > 0), out, 1.0)


# ------------------------------------------------------------------------------ probabilities


def prob(kind: np.ndarray, lo: np.ndarray, hi: np.ndarray, spot: np.ndarray, sigma: np.ndarray, tau_h: np.ndarray,
         source: np.ndarray, params: Params, factor: np.ndarray | None = None) -> np.ndarray:
    """Probability that each market resolves Yes, from spot, volatility, time left and the
    window's seasonal variance factor (variance_factor; None = 1).

    above: P(S_T > lo); below: P(S_T < hi); range: P(lo <= S_T < hi); touch_up: P(max S >= lo);
    touch_down: P(min S <= lo) over the time left (the caller drops windows already decided).
    """
    kind = np.asarray(kind, dtype=object)
    out = np.full(len(kind), np.nan)
    f = np.ones(len(kind)) if factor is None else np.asarray(factor, dtype=float)
    scale = np.asarray(sigma, dtype=float) * np.sqrt(np.asarray(tau_h, dtype=float) / YEAR_H * f)
    s0 = np.asarray(spot, dtype=float)
    src = np.asarray(source, dtype=object)
    for s in pd.unique(src):
        m_src = src == s
        for stat, kinds in (("end", ("above", "below", "range")), ("touch", ("touch_up", "touch_down"))):
            m = m_src & np.isin(kind, kinds)
            if not m.any():
                continue
            k, nu = params.at(str(s), stat, np.asarray(tau_h, dtype=float)[m])
            if stat == "end":
                x_lo = np.log(np.asarray(lo, dtype=float)[m] / s0[m]) / scale[m]
                x_hi = np.log(np.asarray(hi, dtype=float)[m] / s0[m]) / scale[m]
                sf_lo = np.where(np.isfinite(x_lo), scaled_t_sf(np.nan_to_num(x_lo), k, nu), 1.0)
                sf_hi = np.where(np.isfinite(x_hi), scaled_t_sf(np.nan_to_num(x_hi), k, nu), 0.0)
                kk = kind[m]
                out[m] = np.where(kk == "above", sf_lo, np.where(kk == "below", 1.0 - sf_hi, sf_lo - sf_hi))
            else:
                b = np.log(np.asarray(lo, dtype=float)[m] / s0[m]) / scale[m]
                b = np.where(kind[m] == "touch_up", b, -b)
                out[m] = np.minimum(1.0, 2.0 * scaled_t_sf(np.maximum(b, 0.0), k, nu))
    return np.clip(out, P_FLOOR, 1.0 - P_FLOOR)


# ------------------------------------------------------------------------------------ fitting


def _windows(kl: pd.DataFrame, vol: np.ndarray, horizons_h: Sequence[int], step_h: int, until: pd.Timestamp,
             season: Sequence[float] = ()) -> dict[str, list[np.ndarray]]:
    """Standardized terminal returns and running extremes of one coin, from each grid point to
    each horizon, only for windows that end before `until`."""
    close, high, low = (kl[c].to_numpy(dtype=float) for c in ("close", "high", "low"))
    known = kl["known_at"].reset_index(drop=True)
    n = len(close)
    contiguous = (kl["open_time"].diff() == pd.Timedelta(hours=1)).to_numpy()
    gaps = np.concatenate([[0], np.cumsum(~contiguous[1:])])  # outage counter: windows must not span one
    out: dict[str, list[np.ndarray]] = {st: [] for st in STATS}
    starts = np.arange(800, n, step_h)  # leave room for the 30-day volatility lookback
    for h in horizons_h:
        idx = starts[starts + h < n]
        idx = idx[(known.iloc[idx + h] <= until).to_numpy()]
        if not len(idx):
            for st in out:
                out[st].append(np.zeros(0))
            continue
        idx = idx[gaps[idx + h] == gaps[idx]]
        f = variance_factor(known.iloc[idx], known.iloc[idx + h], season)
        sig = vol[idx] * np.sqrt(h / YEAR_H * f)
        win = np.lib.stride_tricks.sliding_window_view(high, h)[idx + 1]
        wlo = np.lib.stride_tricks.sliding_window_view(low, h)[idx + 1]
        ok = np.isfinite(sig) & (sig > 0)
        s0 = close[idx]
        out["end"].append((np.log(close[idx + h] / s0) / sig)[ok])
        out["up"].append((np.log(win.max(axis=1) / s0) / sig)[ok])
        out["down"].append((-np.log(wlo.min(axis=1) / s0) / sig)[ok])
        out["touch"].append(np.concatenate([out["up"][-1], out["down"][-1]]))
    return out


def fit_params(series: Mapping[str, tuple[pd.DataFrame, Mapping[str, np.ndarray]]], until: pd.Timestamp, *,
               horizons_h: Sequence[int] = FIT_HORIZONS_H, step_h: int = 6, seasonal: bool = True) -> Params:
    """Fit the hour-of-week profile (if `seasonal`) and then (k, nu) per volatility source,
    statistic and horizon, on data and windows that END before `until`.
    `series`: coin -> (hourly candles, {source: volatility known at each candle})."""
    season = tuple(season_profile({c: kl for c, (kl, _) in series.items()}, until)) if seasonal else ()
    pooled: dict[str, dict[str, list[list[np.ndarray]]]] = {}
    for _coin, (kl, vols) in series.items():
        for source, vol in vols.items():
            w = _windows(kl, np.asarray(vol, dtype=float), horizons_h, step_h, until, season)
            d = pooled.setdefault(source, {st: [[] for _ in horizons_h] for st in STATS})
            for st in STATS:
                for i, arr in enumerate(w[st]):
                    d[st][i].append(arr)
    table: dict[str, dict[str, tuple[tuple[float, float], ...]]] = {}
    counts: dict[str, dict[str, tuple[int, ...]]] = {}
    for source, d in pooled.items():
        table[source], counts[source] = {}, {}
        for st in STATS:
            fits, ns = [], []
            for i in range(len(horizons_h)):
                z = np.concatenate(d[st][i]) if d[st][i] else np.zeros(0)
                ns.append(int(len(z)))
                fits.append(fit_scaled_t(z, half=st != "end") if len(z) > 200 else (float("nan"), float("nan")))
            table[source][st] = tuple(_fill(fits))
            counts[source][st] = tuple(ns)
            log.info("Ajuste %s/%s: %s", source, st, [(round(k, 3), round(v, 2)) for k, v in table[source][st]])
    return Params(tuple(float(h) for h in horizons_h), table, pd.Timestamp(until).isoformat(), counts, season)


def _fill(fits: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Horizons without enough windows borrow the nearest fitted neighbour."""
    good = [i for i, f in enumerate(fits) if np.isfinite(f[0])]
    if not good:
        raise ValueError("no hay ventanas suficientes para ajustar el modelo")
    return [fits[i] if i in good else fits[min(good, key=lambda g: abs(g - i))] for i in range(len(fits))]
