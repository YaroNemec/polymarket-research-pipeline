"""Live forecasts of clima.temperatura, built exactly like the backtest's.

Runs: the same Open-Meteo Previous Runs endpoint (it also serves previous_dayN for hours still
ahead), so live and backtest use runs of the same age and the fitted error model applies
unchanged. Reports: the Aviation Weather Center feed, which is today's resolution source
(metarType tells METAR from SPECI). The error model is the one saved by
`python -m pmidas.oracles.clima_run evaluar` (data/oracles/clima/modelo.json).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from pmidas.models import Forecast, Market
from pmidas.oracles import clima_data as D
from pmidas.oracles import clima_model as M
from pmidas.oracles import clima_weather as W

if TYPE_CHECKING:
    from pmidas.oracles.clima import TemperatureOracle

__all__ = ["live_forecast", "nearest_label"]

log = logging.getLogger(__name__)

AWC_METAR = "https://aviationweather.gov/api/data/metar"
VALID_FOR = timedelta(hours=6)


def nearest_label(hours_left: float) -> str | None:
    """The fitted label closest to the hours left until the end of the local day."""
    return M.fit_label(hours_left)


def _runs_now(st: W.Station) -> pd.DataFrame:
    hourly = ",".join(f"temperature_2m_previous_day{k}" for k in range(1, W.MAX_DAYS_BACK + 1))
    frames = []
    with W._client() as client:
        for model in W.MODELS:
            r = W._get(client, W.PREVIOUS_RUNS_URL, {"latitude": st.lat, "longitude": st.lon, "hourly": hourly,
                                                     "models": model, "past_days": 2, "forecast_days": 3,
                                                     "timezone": "GMT"}, pause=0.2)
            df = pd.DataFrame(r.json()["hourly"])
            df["time"] = pd.to_datetime(df["time"], utc=True)
            df = df.set_index("time")
            df.columns = pd.MultiIndex.from_tuples([(model, int(c.rsplit("day", 1)[1])) for c in df.columns])
            frames.append(df.astype(float))
    return pd.concat(frames, axis=1).sort_index()


def _reports_now(icao: str) -> pd.DataFrame:
    with W._client() as client:
        rows = W._get(client, AWC_METAR, {"ids": icao, "format": "json", "hours": 48}, pause=0.2).json() or []
    out = []
    for r in rows:
        tenths, tg = W.metar_temp_tenths(r.get("rawOb") or "")
        if tenths is None or r.get("obsTime") is None:
            continue
        out.append((pd.Timestamp(int(r["obsTime"]), unit="s", tz="UTC"), tenths, tg, r.get("metarType") != "SPECI"))
    df = pd.DataFrame(out, columns=["valid", "tenths", "tgroup", "routine"])
    return df.drop_duplicates("valid", keep="last").sort_values("valid").reset_index(drop=True)


CACHE_FOR = timedelta(minutes=30)


def _cached(cache: dict, key: tuple, fetch, now: datetime):
    """One download per station and kind every CACHE_FOR: an event has about ten buckets."""
    hit = cache.get(key)
    if hit and now - hit[0] < CACHE_FOR:
        return hit[1]
    value = fetch()
    cache[key] = (now, value)
    return value


def live_forecast(oracle: TemperatureOracle, market: Market, as_of: datetime, cache: dict | None = None) -> list[Forecast]:
    from pmidas.oracles.clima import load_model, routine_only

    cache = {} if cache is None else cache
    now = datetime.now(UTC)
    model = _cached(cache, ("modelo",), load_model, now)
    b = D.parse_question(market.question)
    icao = oracle.station_of(market)
    if model is None or b is None or icao is None:
        if model is None:
            log.warning("clima.temperatura sin modelo ajustado: corre `python -m pmidas.oracles.clima_run evaluar`")
        return []
    st = W.STATIONS[icao]
    obs_date = D.question_date(b, market.end_time or as_of)
    start, end = W.day_bounds(obs_date, st.tz)
    t = int(as_of.timestamp())
    label = nearest_label((end.timestamp() - t) / 3600)
    if label is None:
        return []
    raw = market.raw or {}
    src = D.parse_rules(raw.get("description") or "", raw.get("resolutionSource")).source if raw.get("description") else "metar"
    ra = _cached(cache, ("corridas", icao), lambda: M.RunArrays.from_frame(_runs_now(st), W.MODELS), now)
    f, spread, f_as_of, n_models = M.window_features(ra, int(start.timestamp()), int(end.timestamp()), t)
    if not np.isfinite(f):
        return []
    rep = _cached(cache, ("metar", icao), lambda: _reports_now(icao), now)
    if routine_only(src):
        rep = rep[rep["routine"]]
    valid_s = ((rep["valid"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)).to_numpy(dtype=np.int64)
    floor, floor_at = M.observed_floor(valid_s, rep["tenths"].to_numpy(dtype=np.int64), int(start.timestamp()), t)
    bias, sigma = model.params([icao], [label], [obs_date.month], [spread])
    p = float(M.bucket_probability(np.array([f + bias[0]]), sigma, np.array([np.nan if floor is None else floor]),
                                   [b.unit], np.array([np.nan if b.lo is None else b.lo], float),
                                   np.array([np.nan if b.hi is None else b.hi], float), model.df)[0])
    if not np.isfinite(p):
        return []
    newest = datetime.fromtimestamp(max(f_as_of, floor_at), UTC)
    mu = f + bias[0]
    mu_u, sd_u = (mu * 1.8 + 32, sigma[0] * 1.8) if b.unit == "F" else (mu, sigma[0])
    seen = "" if floor is None else f", máximo ya observado {int(W.to_unit(floor, b.unit))}°{b.unit}"
    note = f"{icao} {obs_date}: máxima esperada {mu_u:.1f}°{b.unit} ± {sd_u:.1f} ({n_models} modelos, {label}){seen}"
    yes, no = market.outcomes[0].token_id, (market.outcomes[1].token_id if len(market.outcomes) > 1 else None)
    out = [Forecast(oracle=oracle.name, condition_id=market.condition_id, token_id=yes, p=p, as_of=newest,
                    valid_until=newest + VALID_FOR, version=oracle.version, note=note)]
    if no:
        out.append(Forecast(oracle=oracle.name, condition_id=market.condition_id, token_id=no, p=1.0 - p, as_of=newest,
                            valid_until=newest + VALID_FOR, version=oracle.version, note=note))
    return out
