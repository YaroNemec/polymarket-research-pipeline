"""Error model of clima.temperatura: from archived model runs and reports to P(bucket).

For a station, a local day and a decision time t:
- forecast f: mean over models of each model's highest hourly temperature over the part of the
  day still ahead of t, every hour taken from the freshest run public at t (previous_dayN with
  the smallest N such that init + publication delay <= t);
- floor m: highest report already public at t (only for decisions inside the day);
- the rest of the day peaks at R = f + bias + sigma * Z, Z a standard normal or Student t;
- the market's value is V = max(round(m), round(R)) in the market's unit, rounded half up.
  P(V <= k) = 1[round(m) <= k] * P(R_unit < k + 0.5), and P(lo <= V <= hi) follows.

bias and sigma are fitted per station, decision label and season on days whose local day ended
before the cutoff, and only there. Reports in whole degrees carry rounding noise (variance 1/12),
which is taken out of sigma, because the probability rounds again.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Mapping, Sequence

import numpy as np
import pandas as pd
from scipy import stats

from pmidas.oracles.clima_weather import MAX_DAYS_BACK, OBS_DELAY, PUBLICATION_DELAY, day_bounds, to_unit

__all__ = [
    "FIT_HOURS", "LABELS", "ErrorModel", "RunArrays", "bucket_probability", "features_at", "fit_label", "season_of",
    "station_features", "window_features",
]

# Decision labels of the backtest (hours before the end of the station's local day).
LABELS: dict[str, timedelta] = {"36h": timedelta(hours=36), "24h": timedelta(hours=24),
                                "12h": timedelta(hours=12), "6h": timedelta(hours=6)}
# The error model is fitted every 6 h from 66 h to 6 h before the end of the day, so that a
# forecast made at any information time (a decision aligned with an old price may look back
# that far) uses the sigma of the nearest lead.
FIT_HOURS = (66, 60, 54, 48, 42, 36, 30, 24, 18, 12, 6)
SIX_HOURS = 21_600
DAY = 86_400
MIN_SIGMA = 0.4  # °C: no station-day is that predictable from runs a day old
P_CLIP = (0.001, 0.999)


def season_of(month: int | np.ndarray) -> np.ndarray:
    """DJF / MAM / JJA / SON (all stations here are in the northern hemisphere)."""
    m = np.asarray(month)
    return np.array(["DJF", "MAM", "JJA", "SON"])[(m % 12) // 3]


@dataclass(frozen=True)
class RunArrays:
    """Hourly runs of one station as arrays: times (UTC seconds, hourly) and values
    [model, N-1, hour] in °C."""

    times: np.ndarray
    values: np.ndarray
    models: tuple[str, ...]

    @classmethod
    def from_frame(cls, runs: pd.DataFrame, models: Sequence[str]) -> RunArrays:
        present = [m for m in models if m in runs.columns.get_level_values(0)]
        idx = runs.index
        times = ((idx - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)).to_numpy(dtype=np.int64)
        vals = np.full((len(present), MAX_DAYS_BACK, len(idx)), np.nan)
        for i, m in enumerate(present):
            for n in range(1, MAX_DAYS_BACK + 1):
                if (m, n) in runs.columns:
                    vals[i, n - 1] = runs[(m, n)].to_numpy(dtype=float)
        return cls(times, vals, tuple(present))


def window_features(ra: RunArrays, start: int, end: int, t: int, *, delay: int = int(PUBLICATION_DELAY.total_seconds()),
                    min_models: int = 2, min_cover: float = 0.75) -> tuple[float, float, int, int]:
    """(f, spread, as_of, n_models) for hours in [max(start, t), end) known at t (UTC seconds).
    f = mean of the models' maxima, spread = their standard deviation, as_of = newest run
    initialisation used + delay. NaN f when fewer than `min_models` models cover the window."""
    a = int(np.searchsorted(ra.times, max(start, t), side="left"))
    b = int(np.searchsorted(ra.times, end, side="left"))
    if b <= a:
        return np.nan, np.nan, -1, 0
    hours = ra.times[a:b]
    maxima, newest = [], -1
    for mi in range(ra.values.shape[0]):
        val = np.full(len(hours), np.nan)
        init_used = np.full(len(hours), -1, dtype=np.int64)
        for n in range(1, MAX_DAYS_BACK + 1):  # freshest usable run first
            init = (hours - n * DAY) // SIX_HOURS * SIX_HOURS
            v = ra.values[mi, n - 1, a:b]
            take = np.isnan(val) & (init + delay <= t) & ~np.isnan(v)
            val[take] = v[take]
            init_used[take] = init[take]
        ok = ~np.isnan(val)
        if ok.sum() < min_cover * len(hours):
            continue
        maxima.append(float(val[ok].max()))
        newest = max(newest, int(init_used[ok].max()))
    if len(maxima) < min_models:
        return np.nan, np.nan, -1, len(maxima)
    return float(np.mean(maxima)), float(np.std(maxima)), newest + delay, len(maxima)


def observed_floor(valid_s: np.ndarray, tenths: np.ndarray, start: int, t: int) -> tuple[int | None, int]:
    """(highest report in tenths public at t within the day, its availability time) or (None, -1).
    `valid_s` sorted UTC seconds."""
    cut = t - int(OBS_DELAY.total_seconds())
    a = int(np.searchsorted(valid_s, start, side="left"))
    b = int(np.searchsorted(valid_s, cut, side="right"))
    if b <= a:
        return None, -1
    return int(tenths[a:b].max()), int(valid_s[b - 1]) + int(OBS_DELAY.total_seconds())


def remaining_truth(valid_s: np.ndarray, tenths: np.ndarray, start: int, t: int, end: int) -> int | None:
    """Highest report of the part of the day not yet public at t (for fitting)."""
    cut = t - int(OBS_DELAY.total_seconds())
    a = max(int(np.searchsorted(valid_s, cut, side="right")), int(np.searchsorted(valid_s, start, side="left")))
    b = int(np.searchsorted(valid_s, end, side="left"))
    return int(tenths[a:b].max()) if b > a else None


def bucket_probability(mu_c: np.ndarray, sigma_c: np.ndarray, floor_tenths: np.ndarray, unit: Sequence[str],
                       lo: np.ndarray, hi: np.ndarray, df: float = np.inf) -> np.ndarray:
    """P(lo <= V <= hi) per row, V = max(round(floor), round(R)), R ~ mu + sigma * t_df in °C.
    lo/hi: float arrays with NaN for an open end; floor_tenths NaN when nothing is known yet."""
    mu_c, sigma_c = np.asarray(mu_c, float), np.asarray(sigma_c, float)
    is_f = np.asarray(unit) == "F"
    mu = np.where(is_f, mu_c * 1.8 + 32.0, mu_c)
    sd = np.where(is_f, sigma_c * 1.8, sigma_c)
    fl = np.asarray(floor_tenths, float)
    floor_u = np.full(len(mu), -np.inf)
    has = ~np.isnan(fl)
    if has.any():
        floor_u[has & is_f] = to_unit(fl[has & is_f].astype(np.int64), "F")
        floor_u[has & ~is_f] = to_unit(fl[has & ~is_f].astype(np.int64), "C")
    dist = stats.norm if not np.isfinite(df) else stats.t(df)

    def cdf(k: np.ndarray) -> np.ndarray:  # P(V <= k), k may be +-inf
        with np.errstate(invalid="ignore"):
            p = dist.cdf((k + 0.5 - mu) / sd)
        p = np.where(np.isposinf(k), 1.0, np.where(np.isneginf(k), 0.0, p))
        return np.where(k < floor_u, 0.0, p)

    hi_k = np.where(np.isnan(hi), np.inf, hi)
    lo_k = np.where(np.isnan(lo), -np.inf, lo - 1.0)
    return np.clip(cdf(hi_k) - cdf(lo_k), *P_CLIP)


@dataclass
class ErrorModel:
    """bias and sigma (°C) per (station, label, season), with pooled fallbacks."""

    table: dict[tuple[str, str, str], tuple[float, float, int]] = field(default_factory=dict)
    pooled: dict[tuple[str, str], tuple[float, float, int]] = field(default_factory=dict)
    df: float = np.inf
    by_season: bool = True
    spread_weight: float = 0.0  # sigma^2 = sigma0^2 + spread_weight * spread^2
    min_rows: int = 40

    @staticmethod
    def _moments(r: np.ndarray, integer_reports: bool) -> tuple[float, float, int]:
        b = float(np.mean(r))
        var = float(np.var(r, ddof=1)) - (1.0 / 12.0 if integer_reports else 0.0)
        return b, float(np.sqrt(max(var, MIN_SIGMA ** 2))), int(len(r))

    @classmethod
    def fit(cls, fit: pd.DataFrame, *, df: float = np.inf, by_season: bool = True, spread_weight: float = 0.0,
            integer_stations: Mapping[str, bool] | None = None) -> ErrorModel:
        """`fit`: station, label, month, f, spread, rem_tenths (truth of the remaining window)."""
        integer_stations = integer_stations or {}
        model = cls(df=df, by_season=by_season, spread_weight=spread_weight)
        d = fit.dropna(subset=["f", "rem_tenths"]).copy()
        d["r"] = d["rem_tenths"].astype(float) / 10.0 - d["f"]
        d["season"] = season_of(d["month"].to_numpy())
        for (st, lab), g in d.groupby(["station", "label"]):
            model.pooled[(st, lab)] = cls._moments(g["r"].to_numpy(), integer_stations.get(st, False))
            for se, gs in g.groupby("season"):
                if len(gs) >= model.min_rows:
                    model.table[(st, lab, se)] = cls._moments(gs["r"].to_numpy(), integer_stations.get(st, False))
        return model

    def params(self, station: Sequence[str], label: Sequence[str], month: Sequence[int],
               spread: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
        """(bias, sigma) per row; NaN where the station and label were never fitted."""
        seasons = season_of(np.asarray(month))
        bias, sig = np.full(len(seasons), np.nan), np.full(len(seasons), np.nan)
        for i, (st, lab, se) in enumerate(zip(station, label, seasons)):
            got = self.table.get((st, lab, se)) if self.by_season else None
            got = got or self.pooled.get((st, lab))
            if got:
                bias[i], sig[i] = got[0], got[1]
        sp = np.nan_to_num(np.asarray(spread, float))
        return bias, np.sqrt(sig ** 2 + self.spread_weight * sp ** 2)

    def to_json(self) -> dict:
        return {"df": None if not np.isfinite(self.df) else self.df, "by_season": self.by_season,
                "spread_weight": self.spread_weight,
                "table": [[*k, *v] for k, v in sorted(self.table.items())],
                "pooled": [[*k, *v] for k, v in sorted(self.pooled.items())]}

    @classmethod
    def from_json(cls, d: dict) -> ErrorModel:
        m = cls(df=np.inf if d.get("df") is None else float(d["df"]), by_season=bool(d.get("by_season", True)),
                spread_weight=float(d.get("spread_weight", 0.0)))
        m.table = {(r[0], r[1], r[2]): (float(r[3]), float(r[4]), int(r[5])) for r in d.get("table", [])}
        m.pooled = {(r[0], r[1]): (float(r[2]), float(r[3]), int(r[4])) for r in d.get("pooled", [])}
        return m


def fit_label(hours_left: float) -> str | None:
    """The fitted label nearest to the hours left until the end of the local day."""
    if not np.isfinite(hours_left) or hours_left <= 0 or hours_left > FIT_HOURS[0] + 3:
        return None
    return f"{min(FIT_HOURS, key=lambda h: abs(h - hours_left))}h"


def features_at(icao: str, tz: str, dates: Sequence, taus: Sequence[int], ra: RunArrays, obs: pd.DataFrame,
                *, routine_only: bool) -> pd.DataFrame:
    """One row per (local date, information time tau in UTC seconds): forecast f / spread /
    as_of from runs public at tau, the floor public at tau, the truth of the rest of the day and
    of the whole day (tenths of °C), the number of reports and the fitted label to use."""
    o = obs[obs["routine"]] if routine_only else obs
    valid_s = ((o["valid"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)).to_numpy(dtype=np.int64)
    tenths = o["tenths"].to_numpy(dtype=np.int64)
    rows, bounds = [], {}
    for d, tau in zip(dates, taus):
        if d not in bounds:
            s_ts, e_ts = day_bounds(d, tz)
            start, end = int(s_ts.timestamp()), int(e_ts.timestamp())
            a, b = int(np.searchsorted(valid_s, start, "left")), int(np.searchsorted(valid_s, end, "left"))
            bounds[d] = (start, end, int(tenths[a:b].max()) if b > a else None, b - a)
        start, end, day_max, n_rep = bounds[d]
        tau = int(tau)
        f, spread, as_of, n_models = window_features(ra, start, end, tau)
        floor, floor_at = observed_floor(valid_s, tenths, start, tau)
        rows.append((icao, d, tau, fit_label((end - tau) / 3600), f, spread, as_of, n_models, floor, floor_at,
                     remaining_truth(valid_s, tenths, start, tau, end), day_max, n_rep))
    out = pd.DataFrame(rows, columns=["station", "obs_date", "tau_s", "label", "f", "spread", "as_of_s", "n_models",
                                      "floor_tenths", "floor_at_s", "rem_tenths", "day_tenths", "n_reports"])
    for c in ("floor_tenths", "rem_tenths", "day_tenths", "floor_at_s"):
        out[c] = out[c].astype(float)
    out["month"] = pd.to_datetime(out["obs_date"]).dt.month
    return out


def station_features(icao: str, tz: str, dates: Sequence, hours: Sequence[int], ra: RunArrays, obs: pd.DataFrame,
                     *, routine_only: bool) -> pd.DataFrame:
    """features_at on a grid: each date at `hours` before the end of its local day."""
    ds, taus = [], []
    for d in dates:
        end = int(day_bounds(d, tz)[1].timestamp())
        for h in hours:
            ds.append(d)
            taus.append(end - int(h) * 3600)
    return features_at(icao, tz, ds, taus, ra, obs, routine_only=routine_only)
