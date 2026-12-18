"""clima.temperatura: Polymarket's daily highest-temperature buckets, priced from model runs.

Each event ("Highest temperature in <city> on <date>?") resolves on the METAR reports of one
airport (clima_data, clima_weather). The oracle forecasts the day's highest report from three
global models (ECMWF IFS 0.25, GFS, ICON) as archived by Open-Meteo per run, adds the highest
report already public when the decision falls inside the day, and turns the error model fitted
on days before the cutoff into P(bucket) with the market's rounding (clima_model).

Backtest: decisions at fixed times before the end of the station's local day (labels 36h, 24h,
12h, 6h, column `h`), while the market is open and has a price (PriceCache, prices_at). Each
row is computed with the information public when that price was sampled (column `t_info`), so a
fresh forecast never faces a stale price. Inputs come only from the caches under
data/oracles/clima/; `python -m pmidas.oracles.clima_run descargar` fills them.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd

from pmidas.models import Forecast, Market
from pmidas.oracles import clima_data as D
from pmidas.oracles import clima_model as M
from pmidas.oracles import clima_weather as W

__all__ = ["CUTOFF", "ORACLE", "SAMPLE_CITIES", "TemperatureOracle", "build_fit_table", "load_inputs", "select_model"]

log = logging.getLogger(__name__)

NAME = "clima.temperatura"
VERSION = "1.0"
CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)
SAMPLE_CITIES = ("london", "seoul", "nyc", "dallas", "paris", "tokyo")
SOURCES = ("wunderground", "noaa", "metar")  # all read the airport's METAR reports
YEARS = (2024, 2025, 2026)
MODEL_PATH = D.CLIMA_DIR / "modelo.json"
# Question city -> default station, for live markets whose description is not at hand.
CITY_STATION = {"London": "EGLC", "Seoul (Incheon)": "RKSI", "Seoul": "RKSI", "New York City": "KLGA", "NYC": "KLGA",
                "Dallas": "KDAL", "Paris": "LFPB", "Tokyo": "RJTT"}


def routine_only(source: str) -> bool:
    """The AWC rule counts routine reports only; the earlier sources showed specials too."""
    return source == "metar"


def market_unit(icao: str) -> str:
    return "F" if icao.startswith("K") else "C"


@dataclass
class StationInputs:
    runs: M.RunArrays
    obs: pd.DataFrame
    integer_reports: bool  # reports in whole degrees (no T-group), so rounding noise is in sigma


def load_inputs(stations: Sequence[str], years: Sequence[int] = YEARS) -> dict[str, StationInputs]:
    """Cached runs and reports per station. Raises with the command to run when missing."""
    out = {}
    for icao in stations:
        runs = W.load_runs(icao, years)
        obs = W.load_obs(icao, years)
        if runs.empty or obs.empty:
            raise FileNotFoundError(f"faltan corridas o METAR de {icao}: corre `python -m pmidas.oracles.clima_run "
                                    "descargar`")
        out[icao] = StationInputs(M.RunArrays.from_frame(runs, W.MODELS), obs, float(obs["tgroup"].mean()) < 0.5)
    return out


# ------------------------------------------------------------------------------- the model


def build_fit_table(inputs: dict[str, StationInputs], cutoff: datetime,
                    hours: Sequence[int] = M.FIT_HOURS) -> pd.DataFrame:
    """Features every 6 h before the end of every day that ended before the cutoff (all
    reports counted: the sources before the AWC rule showed specials too)."""
    parts = []
    for icao, inp in inputs.items():
        st = W.STATIONS[icao]
        days = pd.date_range(W.ARCHIVE_START + timedelta(days=3), cutoff.date() - timedelta(days=2)).date
        f = M.station_features(icao, st.tz, list(days), hours, inp.runs, inp.obs, routine_only=False)
        end_s = f["tau_s"] + f["label"].str[:-1].astype(int) * 3600
        keep = (end_s < int(cutoff.timestamp())) & (f["n_reports"] >= 12) & f["f"].notna() & f["rem_tenths"].notna()
        parts.append(f[keep])
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def _log_score(model: M.ErrorModel, rows: pd.DataFrame) -> np.ndarray:
    bias, sigma = model.params(rows["station"], rows["label"], rows["month"], rows["spread"])
    unit = [market_unit(s) for s in rows["station"]]
    v = np.array([int(W.to_unit(int(x), u)) for x, u in zip(rows["day_tenths"], unit)], dtype=float)
    p = M.bucket_probability(rows["f"] + bias, sigma, rows["floor_tenths"], unit, v, v, model.df)
    return np.log(p)


CANDIDATES = [dict(df=df, by_season=s, spread_weight=w) for df in (np.inf, 5.0) for s in (True, False) for w in (0.0, 1.0)]


def select_model(fit: pd.DataFrame, integer: dict[str, bool]) -> tuple[M.ErrorModel, list[dict[str, Any]]]:
    """Pick distribution, seasons and spread term by leave-one-year-out log score on the
    discovery days only, then refit the winner on all of them."""
    years = pd.to_datetime(fit["obs_date"]).dt.year.to_numpy()
    table = []
    for cand in CANDIDATES:
        scores = []
        for y in np.unique(years):
            m = M.ErrorModel.fit(fit[years != y], integer_stations=integer, **cand)
            scores.append(_log_score(m, fit[years == y]))
        s = np.concatenate(scores)
        table.append({"df": None if not math.isfinite(cand["df"]) else cand["df"], "por_estacion_del_anio": cand["by_season"],
                      "peso_dispersion": cand["spread_weight"], "log_score": float(np.nanmean(s)), "filas": int(len(s))})
    best = max(range(len(table)), key=lambda i: table[i]["log_score"])
    return M.ErrorModel.fit(fit, integer_stations=integer, **CANDIDATES[best]), table


def save_model(model: M.ErrorModel, path: Path = MODEL_PATH, **meta: Any) -> None:
    from pmidas.fsutil import write_json_atomic

    write_json_atomic(path, {"oraculo": NAME, "version": VERSION, **meta, "modelo": model.to_json()})


def load_model(path: Path = MODEL_PATH) -> M.ErrorModel | None:
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return M.ErrorModel.from_json(json.load(f)["modelo"])


# ----------------------------------------------------------------------------- backtest


def sample_events(cities: Sequence[str] = SAMPLE_CITIES, min_volume: float = 5_000.0) -> pd.DataFrame:
    """Highest-temperature buckets of the sample with their event's station and source."""
    u = D.load_universe()
    u = u[(u["kind"] == "max") & u["city"].isin(list(cities)) & (u["volume_usd"] >= min_volume)]
    rules = D.load_rules()
    u = u.merge(rules, on="event_slug", how="left")
    u = u[u["source"].isin(SOURCES) & u["station"].isin(list(W.STATIONS))]
    return u.reset_index(drop=True)


def probabilities(rows: pd.DataFrame, model: M.ErrorModel) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(p, mu_c, sigma_c) for rows with station, label, month, spread, f, floor_tenths, unit, lo, hi."""
    bias, sigma = model.params(rows["station"], rows["label"], rows["month"], rows["spread"])
    mu = rows["f"].to_numpy(dtype=float) + bias
    p = M.bucket_probability(mu, sigma, rows["floor_tenths"], rows["unit"].tolist(),
                             rows["lo"].astype(float).to_numpy(), rows["hi"].astype(float).to_numpy(), model.df)
    return p, mu, sigma


def _decisions(ev: pd.DataFrame, labels: Sequence[str]) -> pd.DataFrame:
    """Markets x labels with t = end of the station's local day - label, while open."""
    ends = {(s, d): W.day_bounds(d, W.STATIONS[s].tz)[1] for s, d in set(zip(ev["station"], ev["obs_date"]))}
    parts = []
    for lab in labels:
        t = [ends[(s, d)] - M.LABELS[lab] for s, d in zip(ev["station"], ev["obs_date"])]
        parts.append(ev.assign(h=lab, t=pd.DatetimeIndex(t).tz_convert(UTC)))
    rows = pd.concat(parts, ignore_index=True)
    return rows[(rows["t"] < rows["closed_time"]) & (rows["t"] > rows["start_time"])].reset_index(drop=True)


def _price_rows(rows: pd.DataFrame, prices_path: Path | None) -> pd.DataFrame:
    """prices_at for each (token, t), plus `ts_price`: when the price used was sampled."""
    from pmidas.explorer.history import tradable_points
    from pmidas.oracles.prices import PriceCache

    mk = rows[["condition_id", "token_id", "closed_time"]].drop_duplicates("token_id")
    with PriceCache(prices_path or D.CLIMA_DIR / "prices.duckdb") as cache, cache.history(mk) as hist:
        priced = hist.prices_at(rows[["token_id", "t"]].reset_index(drop=True))
        pts = tradable_points(hist, list(mk["token_id"]))  # type: ignore[arg-type]
    out = rows.reset_index(drop=True).assign(p_market=priced["price"].to_numpy(), price_age_h=priced["age_hours"].to_numpy())
    secs = lambda s: (pd.to_datetime(s, utc=True) - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)  # noqa: E731
    out["_avail"] = secs(priced["available_at"]).astype("Int64").to_numpy()
    pts = pts.assign(_avail=secs(pts["available_at"]).astype("Int64"), ts_price_s=secs(pts["ts"]))
    pts = pts.groupby(["token_id", "_avail"], as_index=False)["ts_price_s"].max()
    out = out.merge(pts, on=["token_id", "_avail"], how="left").drop(columns="_avail")
    return out[out["p_market"].notna() & out["ts_price_s"].notna()].copy()


def backtest_frame(since: datetime, until: datetime, *, cutoff: datetime = CUTOFF,
                   cities: Sequence[str] = SAMPLE_CITIES, min_volume: float = 5_000.0,
                   labels: Sequence[str] = tuple(M.LABELS), prices_path: Path | None = None,
                   align_information: bool = True, save: bool = True) -> pd.DataFrame:
    """FRAME_COLUMNS rows (plus h, city, station, obs_date, mu/sigma/floor in the market's unit)
    for decisions t in [since, until).

    `align_information`: the oracle sees only what was public when the price it is compared
    with was sampled (tau = the price point's ts <= t), never fresher data than the market. A
    history point is known at the end of its bucket (12 h wide before mid-2026), so with tau = t
    a forecast using reports of the last hours would face a price that could not know them yet:
    that is the stale-price bias, and `align_information=False` measures it."""
    from pmidas.explorer.history import cluster_ids

    ev = sample_events(cities, min_volume)
    inputs = load_inputs(sorted(set(ev["station"])))
    fit = build_fit_table(inputs, cutoff)
    integer = {k: v.integer_reports for k, v in inputs.items()}
    model, cv = select_model(fit, integer)
    if save:
        save_model(model, corte=cutoff.date().isoformat(), validacion=cv, filas_ajuste=int(len(fit)))
    rows = _decisions(ev, labels)
    rows = rows[(rows["t"] >= since) & (rows["t"] < until)]
    rows = _price_rows(rows, prices_path)
    t_s = (rows["t"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)
    rows["tau_s"] = np.minimum(rows["ts_price_s"].astype(np.int64), t_s) if align_information else t_s
    rows["_ro"] = rows["source"].map(routine_only)
    feats = []
    for (icao, ro), g in rows.drop_duplicates(["station", "_ro", "obs_date", "tau_s"]).groupby(["station", "_ro"]):
        inp = inputs[icao]
        feats.append(M.features_at(icao, W.STATIONS[icao].tz, list(g["obs_date"]), list(g["tau_s"]), inp.runs, inp.obs,
                                   routine_only=bool(ro)).assign(_ro=bool(ro)))
    fe = pd.concat(feats, ignore_index=True).drop(columns=["month"])
    rows = rows.merge(fe, on=["station", "_ro", "obs_date", "tau_s"], how="inner")
    rows = rows[rows["f"].notna() & rows["label"].notna()].copy()
    rows["month"] = pd.to_datetime(rows["obs_date"]).dt.month
    as_of = np.maximum(rows["as_of_s"].to_numpy(), rows["floor_at_s"].fillna(-1).to_numpy())
    rows["as_of"] = pd.to_datetime(as_of, unit="s", utc=True)
    p, mu, sigma = probabilities(rows, model)
    rows["p_oracle"] = p
    is_f = (rows["unit"] == "F").to_numpy()
    rows["mu_unit"] = np.where(is_f, mu * 1.8 + 32, mu)
    rows["sigma_unit"] = np.where(is_f, sigma * 1.8, sigma)
    rows = rows[np.isfinite(rows["p_oracle"])].copy()
    rows["cluster"] = cluster_ids(rows["event_id"], rows["neg_risk_id"], rows["condition_id"])
    out = pd.DataFrame({
        "oracle": NAME, "condition_id": rows["condition_id"], "token_id": rows["token_id"], "cluster": rows["cluster"],
        "question": rows["question"], "as_of": rows["as_of"], "t": rows["t"], "p_oracle": rows["p_oracle"],
        "p_market": rows["p_market"], "payout": rows["payout"], "fee_rate": rows["fee_rate"],
        "fee_exponent": rows["fee_exponent"], "start_time": rows["start_time"], "closed_time": rows["closed_time"],
        "volume_usd": rows["volume_usd"], "h": rows["h"], "h_info": rows["label"],
        "t_info": pd.to_datetime(rows["tau_s"], unit="s", utc=True), "city": rows["city"], "station": rows["station"],
        "source": rows["source"], "obs_date": pd.to_datetime(rows["obs_date"]), "unit": rows["unit"],
        "mu_unit": rows["mu_unit"], "sigma_unit": rows["sigma_unit"],
        "floor_unit": [np.nan if np.isnan(x) else float(W.to_unit(int(x), u)) for x, u in zip(rows["floor_tenths"], rows["unit"])],
        "price_age_h": rows["price_age_h"],
    })
    return out.sort_values(["t", "condition_id"]).reset_index(drop=True)


# ------------------------------------------------------------------------------- the oracle


def _coerce(params: dict[str, Any]) -> dict[str, Any]:
    """`pmidas oracle backtest --param k=v` passes strings: turn them into backtest_frame's types."""
    out = dict(params)
    if isinstance(out.get("cutoff"), str):
        out["cutoff"] = datetime.fromisoformat(out["cutoff"]).replace(tzinfo=UTC)
    for key in ("cities", "labels"):
        if isinstance(out.get(key), str):
            out[key] = tuple(x.strip() for x in out[key].split(",") if x.strip())
    if isinstance(out.get("min_volume"), str):
        out["min_volume"] = float(out["min_volume"])
    for key in ("align_information", "save"):
        if isinstance(out.get(key), str):
            out[key] = out[key].strip().lower() not in ("0", "false", "no")
    if isinstance(out.get("prices_path"), str):
        out["prices_path"] = Path(out["prices_path"])
    return out


class TemperatureOracle:
    name = NAME
    version = VERSION
    description = ("Temperatura máxima diaria por ciudad (cubetas de grados) con corridas archivadas de ECMWF, GFS e "
                   "ICON y los METAR del aeropuerto que resuelve")

    def __init__(self) -> None:
        # Live downloads per station, reused for 30 minutes (clima_live): an event has ~10 buckets.
        self._cache: dict = {}

    def station_of(self, market: Market) -> str | None:
        raw = market.raw or {}
        desc = raw.get("description") or ""
        if desc:
            r = D.parse_rules(desc, raw.get("resolutionSource"))
            if r.source in SOURCES and r.station in W.STATIONS:
                return r.station
            return None
        b = D.parse_question(market.question)
        return CITY_STATION.get(b.city) if b else None

    def applies(self, market: Market) -> bool:
        b = D.parse_question(market.question)
        return bool(b and b.kind == "max" and self.station_of(market))

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        from pmidas.oracles.clima_live import live_forecast

        if not self.applies(market):
            return []
        return live_forecast(self, market, as_of, self._cache)

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        return backtest_frame(since, until, **_coerce(params))


ORACLE = TemperatureOracle()
