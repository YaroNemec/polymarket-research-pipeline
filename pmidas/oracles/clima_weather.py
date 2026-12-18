"""Weather inputs of clima.temperatura: stations, archived model runs and METAR observations.

Point in time
- Forecasts come from Open-Meteo's Previous Runs API. Checked on 2026-12-12 against its Single
  Runs API (gfs_global and ecmwf_ifs025, London, 2 Nov 2026): `temperature_2m_previous_dayN` at
  valid hour T is the run initialised at floor_6h(T - N x 24 h), i.e. the latest 6-hourly run
  at least N days older than T. So the run behind every value is known exactly, and a value
  may be used at decision time t only if init + PUBLICATION_DELAY <= t. The Historical Forecast
  API (stitched from the first hours of each run) is never used.
- PUBLICATION_DELAY: Open-Meteo's metadata on 2026-12-12 showed the 18 UTC runs available
  after 3.9 h (ICON), 5.5-6.5 h (GFS) and 7.1 h (ECMWF IFS 0.25); 9 h leaves a margin.
- Observations are the airport's METAR reports from the Iowa Environmental Mesonet archive
  (raw text; which ones are routine is read from the station's schedule, see load_obs). The
  markets resolve on the same
  reports (Weather Underground's table, NOAA's time series and, since 23 Oct 2026, the AWC
  feed), so the truth is rebuilt with the market's own rule: highest reported temperature of
  the station's local day, tenths from the T-group when present, rounded half up in the
  market's unit. A report counts at decision time t once valid + OBS_DELAY <= t.

Everything downloaded is cached under data/oracles/clima/ (openmeteo/, iem/); past years are
never fetched twice.
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import re
import ssl
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Sequence
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd

from pmidas.oracles.clima_data import CLIMA_DIR, USER_AGENT

__all__ = [
    "MODELS", "OBS_DELAY", "PUBLICATION_DELAY", "STATIONS", "Station", "daily_truth", "day_bounds", "fetch_metars",
    "fetch_runs", "load_obs", "load_runs", "metar_temp_tenths", "to_unit",
]

log = logging.getLogger(__name__)

PREVIOUS_RUNS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
IEM_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
MODELS = ("ecmwf_ifs025", "gfs_global", "icon_global")
MAX_DAYS_BACK = 3  # previous_day1..3
PUBLICATION_DELAY = timedelta(hours=9)
OBS_DELAY = timedelta(minutes=10)
ARCHIVE_START = date(2024, 1, 1)


@dataclass(frozen=True, slots=True)
class Station:
    icao: str
    name: str
    lat: float  # aviationweather.gov stationinfo, read 2026-12-12
    lon: float
    tz: str


STATIONS: dict[str, Station] = {s.icao: s for s in (
    Station("EGLC", "London City", 51.505, 0.055, "Europe/London"),
    Station("RKSI", "Seoul/Incheon", 37.469, 126.451, "Asia/Seoul"),
    Station("KLGA", "New York/LaGuardia", 40.77945, -73.88027, "America/New_York"),
    Station("KDAL", "Dallas/Love Field", 32.83836, -96.83584, "America/Chicago"),
    Station("LFPB", "Paris/Le Bourget", 48.967, 2.428, "Europe/Paris"),
    Station("LFPG", "Paris/Charles de Gaulle", 49.015, 2.534, "Europe/Paris"),
    Station("RJTT", "Tokyo/Haneda", 35.553, 139.781, "Asia/Tokyo"),
)}


# ------------------------------------------------------------------------------------- http


def _client() -> httpx.Client:
    import truststore

    return httpx.Client(verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT), headers={"User-Agent": USER_AGENT},
                        timeout=httpx.Timeout(180.0, connect=20.0), follow_redirects=True)


def _get(client: httpx.Client, url: str, params, *, pause: float, retries: int = 6) -> httpx.Response:
    """GET with polite pacing: `pause` seconds before each try, longer after a 429 or 5xx."""
    wait = pause
    for attempt in range(retries + 1):
        time.sleep(wait)
        try:
            r = client.get(url, params=params)
        except httpx.TransportError as exc:
            log.warning("Fallo de red en %s (%s); reintento %d", url, exc, attempt + 1)
            wait = min(120.0, max(wait, 5.0) * 2)
            continue
        if r.status_code == 200:
            return r
        if r.status_code in (429, 500, 502, 503, 504):
            log.warning("%s respondió %d; reintento %d", url, r.status_code, attempt + 1)
            wait = min(300.0, max(wait, 10.0) * 2)
            continue
        raise RuntimeError(f"HTTP {r.status_code} {url}: {r.text[:200]}")
    raise RuntimeError(f"sin respuesta útil de {url}")


def _year_done(year: int) -> bool:
    return year < datetime.now(UTC).year


# ------------------------------------------------------------------------------ model runs


def _runs_path(icao: str, model: str, year: int) -> Path:
    return CLIMA_DIR / "openmeteo" / f"{icao}_{model}_{year}.json.gz"


def fetch_runs(stations: Sequence[str], years: Sequence[int], *, models: Sequence[str] = MODELS,
               refresh_current: bool = False, end: date | None = None) -> int:
    """Download hourly previous_day1..3 temperatures per station, model and year (UTC hours)."""
    n = 0
    with _client() as client:
        for icao in stations:
            st = STATIONS[icao]
            for model in models:
                for year in years:
                    path = _runs_path(icao, model, year)
                    if path.exists() and (_year_done(year) or not refresh_current):
                        continue
                    first = max(date(year, 1, 1), ARCHIVE_START)
                    last = min(date(year, 12, 31), end or (datetime.now(UTC).date() + timedelta(days=2)))
                    if first > last:
                        continue
                    hourly = ",".join(f"temperature_2m_previous_day{k}" for k in range(1, MAX_DAYS_BACK + 1))
                    r = _get(client, PREVIOUS_RUNS_URL, {
                        "latitude": st.lat, "longitude": st.lon, "hourly": hourly, "models": model,
                        "start_date": first.isoformat(), "end_date": last.isoformat(), "timezone": "GMT",
                    }, pause=1.0)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_name(path.name + ".tmp")
                    with gzip.open(tmp, "wt", encoding="utf-8") as f:
                        f.write(r.text)
                    tmp.replace(path)
                    n += 1
                    log.info("Corridas %s %s %d guardadas", icao, model, year)
    return n


def load_runs(icao: str, years: Sequence[int], *, models: Sequence[str] = MODELS) -> pd.DataFrame:
    """Hourly UTC frame: index `time`, columns (model, N) with °C values (NaN when missing)."""
    frames = []
    for model in models:
        parts = []
        for year in years:
            path = _runs_path(icao, model, year)
            if not path.exists():
                continue
            with gzip.open(path, "rt", encoding="utf-8") as f:
                hourly = json.load(f)["hourly"]
            df = pd.DataFrame(hourly)
            df["time"] = pd.to_datetime(df["time"], utc=True)
            parts.append(df.set_index("time"))
        if not parts:
            continue
        df = pd.concat(parts).sort_index()
        df = df[~df.index.duplicated(keep="last")]
        df.columns = pd.MultiIndex.from_tuples([(model, int(c.rsplit("day", 1)[1])) for c in df.columns])
        frames.append(df.astype(float))
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, axis=1).sort_index()


# ----------------------------------------------------------------------------- observations


def _obs_path(icao: str, year: int, report_type: int) -> Path:
    return CLIMA_DIR / "iem" / f"{icao}_{year}_{report_type}.csv.gz"


def fetch_metars(stations: Sequence[str], years: Sequence[int], *, refresh_current: bool = False) -> int:
    """Download raw METARs per station and year from the IEM archive, times in UTC: IEM's
    report_type 3 (top-of-hour reports) and 4 (everything else, which includes half-hourly
    routine METARs) in separate files. IEM asks for one request at a time."""
    n = 0
    with _client() as client:
        for icao in stations:
            for year in years:
                for rt in (3, 4):
                    path = _obs_path(icao, year, rt)
                    if path.exists() and (_year_done(year) or not refresh_current):
                        continue
                    last = min(date(year, 12, 31), datetime.now(UTC).date())
                    params = [("station", icao), ("data", "metar"), ("year1", year), ("month1", 1), ("day1", 1),
                              ("year2", last.year), ("month2", last.month), ("day2", last.day), ("tz", "Etc/UTC"),
                              ("format", "onlycomma"), ("latlon", "no"), ("missing", "M"), ("trace", "T"),
                              ("direct", "no"), ("report_type", rt)]
                    if last == date(year, 12, 31):  # the end day is exclusive: take Jan 1 next year
                        params[5:8] = [("year2", year + 1), ("month2", 1), ("day2", 1)]
                    r = _get(client, IEM_URL, params, pause=6.0)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_name(path.name + ".tmp")
                    with gzip.open(tmp, "wt", encoding="utf-8") as f:
                        f.write(r.text)
                    tmp.replace(path)
                    n += 1
                    log.info("METAR %s %d tipo %d: %d líneas", icao, year, rt, r.text.count("\n"))
    return n


_TGROUP = re.compile(r"\bT([01])(\d{3})([01])(\d{3})\b")
_BODY = re.compile(r"\s(M?\d{2})/(M?\d{2})?(?=\s|$)")


def metar_temp_tenths(metar: str) -> tuple[int | None, bool]:
    """(temperature in tenths of °C, from_t_group) of one report, as the rules read it: the
    T-group of the remarks when present, else the body group in whole degrees."""
    m = _TGROUP.search(metar or "")
    if m:
        v = int(m.group(2))
        return (-v if m.group(1) == "1" else v), True
    head = (metar or "").split(" RMK", 1)[0]
    m = _BODY.search(" " + head)
    if not m:
        return None, False
    s = m.group(1)
    v = int(s[1:]) if s.startswith("M") else int(s)
    return (-10 * v if s.startswith("M") else 10 * v), False


def load_obs(icao: str, years: Sequence[int]) -> pd.DataFrame:
    """Reports of a station: valid (UTC), tenths (°C x 10), tgroup, routine. Duplicates (same
    time) keep the last line, as a correction would.

    IEM files every report off the top of the hour as "special" (report_type 4), but stations
    such as EGLC or RKSI issue routine METARs every half hour, and the AWC rule counts every
    report not labelled SPECI. IEM's text drops that label, so `routine` is read from the
    schedule: a report at one of the station's regular minutes (each holding >= 15% of its
    reports, e.g. :20 and :50 at EGLC, :51 at KLGA) is routine, any other minute is a SPECI."""
    parts = []
    for year in years:
        for rt in (3, 4):
            path = _obs_path(icao, year, rt)
            if not path.exists():
                continue
            with gzip.open(path, "rt", encoding="utf-8") as f:
                text = f.read()
            if not text.startswith("station"):
                continue
            df = pd.read_csv(io.StringIO(text), dtype=str)
            if df.empty:
                continue
            parsed = [metar_temp_tenths(x) for x in df["metar"].fillna("")]
            parts.append(pd.DataFrame({
                "valid": pd.to_datetime(df["valid"], utc=True),
                "tenths": pd.array([p[0] for p in parsed], dtype="Int64"),
                "tgroup": [p[1] for p in parsed],
                "iem_type": rt,
            }))
    if not parts:
        return pd.DataFrame(columns=["valid", "tenths", "tgroup", "iem_type", "routine"])
    obs = pd.concat(parts, ignore_index=True).dropna(subset=["tenths"])
    obs = obs.sort_values(["valid", "iem_type"]).drop_duplicates("valid", keep="last").reset_index(drop=True)
    obs["tenths"] = obs["tenths"].astype(int)
    minute = obs["valid"].dt.minute
    share = minute.value_counts(normalize=True)
    obs["routine"] = minute.isin(share[share >= 0.15].index).to_numpy()
    return obs


# ------------------------------------------------------------------------------------ truth


def to_unit(tenths: np.ndarray | int, unit: str) -> np.ndarray:
    """Whole degrees in `unit` from tenths of °C, rounded half up, in exact integer arithmetic
    (°F = (tenths x 9 + 1600) / 50; 16.5 °C -> 17, -1.7 °C -> -2, -22.5 °C -> -8 °F)."""
    t = np.asarray(tenths, dtype=np.int64)
    if unit == "F":
        return np.floor_divide(t * 9 + 1600 + 25, 50)
    return np.floor_divide(t + 5, 10)


def day_bounds(day: date, tz: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    """UTC start and end of a station's local day (23 or 25 hours on DST changes)."""
    z = ZoneInfo(tz)
    start = datetime(day.year, day.month, day.day, tzinfo=z)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=z)
    return pd.Timestamp(start).tz_convert(UTC), pd.Timestamp(end).tz_convert(UTC)


def daily_truth(obs: pd.DataFrame, tz: str, *, routine_only: bool) -> pd.DataFrame:
    """Highest reported temperature per local date: obs_date, max_tenths, n_reports."""
    o = obs[obs["routine"]] if routine_only else obs
    if o.empty:
        return pd.DataFrame(columns=["obs_date", "max_tenths", "n_reports"])
    local = o["valid"].dt.tz_convert(tz)
    g = o.assign(obs_date=local.dt.date).groupby("obs_date")
    out = pd.DataFrame({"max_tenths": g["tenths"].max(), "n_reports": g.size()}).reset_index()
    return out
