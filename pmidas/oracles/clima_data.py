"""Daily temperature markets for the clima.temperatura oracle: universe, questions, rules, prices.

Where each number comes from (everything is cached under data/oracles/clima/, so reruns are
offline):
- Markets, fees and payouts: the explorer store, read once through
  `snapshot.open_for_reading()` and kept as markets.parquet. data/explorer.duckdb itself is
  never opened here: a collection may hold it.
- Rules: Gamma event descriptions (public, read only), kept as gamma_events.jsonl. They name
  the station (ICAO) and the source. Until autumn 2026 it was Weather Underground's daily
  observations table of the station; since then, the routine METARs of the Aviation Weather
  Center, with the T-group in tenths of a degree when present, rounded half up in the market's
  unit. Both are the airport's METAR reports, which is what the truth module rebuilds.
- Prices: pmidas.oracles.prices.PriceCache at prices.duckdb, YES tokens only.
"""

from __future__ import annotations

import gzip
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
import pandas as pd

from pmidas.paths import DATA_DIR

__all__ = [
    "CLIMA_DIR", "Bucket", "Rules", "extract_universe", "fetch_gamma_events", "fetch_prices", "load_rules",
    "load_universe", "parse_question", "parse_rules", "question_date",
]

log = logging.getLogger(__name__)

CLIMA_DIR = DATA_DIR / "oracles" / "clima"
USER_AGENT = "pmidas-research/0.1 (read-only public data)"
GAMMA_EVENTS = "https://gamma-api.polymarket.com/events"
MONTHS = {m: i for i, m in enumerate(
    ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
     "December"), 1)}

# "Will the highest temperature in New York City be between 56-57°F on November 20?"
# "Will the highest temperature in Seoul (Incheon) be -1°C or below on November 20?"
QUESTION_RE = re.compile(
    r"^Will the (?P<kind>highest|lowest) temperature in (?P<city>.+?) be (?:between )?"
    r"(?P<a>-?\d+)\s*(?:°\s*[CF]\s*)?(?:[-–]\s*(?P<b>-?\d+))?\s*°\s*(?P<unit>[CF])"
    r"(?:\s+or\s+(?P<tail>higher|above|below|lower))?\s+on\s+(?P<month>[A-Z][a-z]+)\s+(?P<day>\d{1,2})\s*\??\s*$"
)


@dataclass(frozen=True, slots=True)
class Bucket:
    """One market of a daily temperature event: does the day's value fall in [lo, hi]?
    Bounds are whole degrees in `unit`, inclusive; None is an open end (the tails)."""

    kind: str  # "max" (highest temperature) or "min"
    city: str
    unit: str  # "C" or "F"
    lo: int | None
    hi: int | None
    month: int
    day: int

    def contains(self, value: int) -> bool:
        return (self.lo is None or value >= self.lo) and (self.hi is None or value <= self.hi)


def parse_question(question: str) -> Bucket | None:
    """The bucket a question asks about, or None when it is not a daily temperature bucket."""
    m = QUESTION_RE.match((question or "").strip())
    if not m or m["month"] not in MONTHS:
        return None
    a = int(m["a"])
    b = int(m["b"]) if m["b"] is not None else None
    tail = m["tail"]
    if tail in ("higher", "above"):
        lo, hi = a, None
    elif tail in ("below", "lower"):
        lo, hi = None, a
    elif b is not None:
        lo, hi = min(a, b), max(a, b)
    else:
        lo = hi = a
    return Bucket("max" if m["kind"] == "highest" else "min", m["city"].strip(), m["unit"], lo, hi,
                  MONTHS[m["month"]], int(m["day"]))


def question_date(bucket: Bucket, end_time: datetime) -> date:
    """The observation date: month and day from the question, the year that puts it nearest to
    the market's scheduled end (noon UTC of that date)."""
    ref = pd.Timestamp(end_time).tz_convert("UTC").date()
    best = None
    for year in (ref.year - 1, ref.year, ref.year + 1):
        try:
            d = date(year, bucket.month, bucket.day)
        except ValueError:
            continue
        if best is None or abs((d - ref).days) < abs((best - ref).days):
            best = d
    assert best is not None
    return best


# ------------------------------------------------------------------------------------ rules


@dataclass(frozen=True, slots=True)
class Rules:
    """How one event resolves, read from its Gamma description."""

    station: str | None  # ICAO code of the station, None when not an airport (e.g. Hong Kong Observatory)
    source: str  # "metar" (Aviation Weather Center), "wunderground", "hko" or "otro"
    unit: str | None  # "C" or "F" when the description says it


_ICAO_RES = (
    re.compile(r"aviationweather\.gov/api/data/metar\?ids=([A-Za-z0-9]{4})"),
    re.compile(r"weather\.gov/wrh/timeseries\?site=([A-Za-z0-9]{4})"),
    re.compile(r"wunderground\.com/history/daily/[^\s\"')]*/([A-Z0-9]{4})\b"),
    re.compile(r"\(([A-Z][A-Z0-9]{3})\)"),
)


def parse_rules(description: str, resolution_source: str | None = None) -> Rules:
    """Station, source and unit of an event from its description and resolutionSource. Sources
    seen in 2025-2026: Weather Underground (until 22 Aug 2026), NOAA's time series of the
    station (23 Aug - 22 Oct 2026), the AWC routine METARs (since 23 Oct 2026); all three show
    the same airport reports. Hong Kong resolves on the Observatory, not on an airport."""
    text = f"{resolution_source or ''}\n{description or ''}"
    if "aviationweather.gov" in text and "routine" in text.lower():
        source = "metar"
    elif "weather.gov/wrh/timeseries" in text:
        source = "noaa"
    elif "wunderground.com" in text:
        source = "wunderground"
    elif "Hong Kong Observatory" in text or "weather.gov.hk" in text:
        source = "hko"
    else:
        source = "otro"
    station = None
    for rx in _ICAO_RES:
        m = rx.search(text)
        if m:
            station = m.group(1).upper()
            break
    unit = None
    if re.search(r"whole degrees Fahrenheit|degrees Fahrenheit", text):
        unit = "F"
    elif re.search(r"whole degrees Celsius|degrees Celsius", text):
        unit = "C"
    return Rules(station if source != "hko" else None, source, unit)


# --------------------------------------------------------------------------------- universe


def extract_universe(path: Path | None = None) -> pd.DataFrame:
    """Every resolved binary temperature market of the explorer store (any volume), saved to
    `path` (markets.parquet). Reads a read-only snapshot and closes it at once."""
    from pmidas.explorer import history
    from pmidas.explorer.snapshot import open_for_reading

    path = path or CLIMA_DIR / "markets.parquet"
    store = open_for_reading()
    try:
        sql = f"""
            SELECT u.condition_id, u.token_id, u.question, m.slug, u.event_id, m.event_slug, u.neg_risk_id,
                   m.series_slug, u.start_time, u.end_time, u.closed_time, u.volume_usd,
                   u.taker_rate AS fee_rate, u.fee_exponent, u.fee_type, u.payout_yes AS payout
            FROM ({history.universe(store, min_volume=0.0, include_recurring=True, with_prices_only=False)}) u
            JOIN markets m ON m.condition_id = u.condition_id
            WHERE u.question ILIKE 'Will the highest temperature in %' OR u.question ILIKE 'Will the lowest temperature in %'
        """
        df = store.con.execute(sql).df()
    finally:
        store.close()
    for c in ("start_time", "end_time", "closed_time"):
        df[c] = pd.to_datetime(df[c], utc=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)
    log.info("Universo de temperatura: %d mercados guardados en %s", len(df), path)
    return df


def load_universe(path: Path | None = None) -> pd.DataFrame:
    """markets.parquet with the parsed question: kind, unit, lo, hi, obs_date and city (the
    series slug without '-daily-weather'). Rows whose question does not parse are dropped."""
    df = pd.read_parquet(path or CLIMA_DIR / "markets.parquet")
    parsed = [parse_question(q) for q in df["question"]]
    keep = np.array([p is not None for p in parsed], dtype=bool)
    df = df[keep].reset_index(drop=True)
    parsed = [p for p in parsed if p is not None]
    df["kind"] = [p.kind for p in parsed]
    df["unit"] = [p.unit for p in parsed]
    df["lo"] = pd.array([p.lo for p in parsed], dtype="Int64")
    df["hi"] = pd.array([p.hi for p in parsed], dtype="Int64")
    df["obs_date"] = [question_date(p, e) for p, e in zip(parsed, df["end_time"])]
    df["city"] = (df["series_slug"].fillna("").str.replace(r"-daily-(weather|lowest-temperature)$", "", regex=True))
    return df


# ------------------------------------------------------------------------------- gamma rules


def _trim_event(e: dict) -> dict:
    return {
        "slug": e.get("slug"), "id": e.get("id"), "startDate": e.get("startDate"), "endDate": e.get("endDate"),
        "resolutionSource": e.get("resolutionSource"), "description": e.get("description"),
        "markets": [{"conditionId": m.get("conditionId"), "question": m.get("question"),
                     "resolutionSource": m.get("resolutionSource")} for m in e.get("markets") or []],
    }


def _cached_slugs(path: Path) -> set[str]:
    if not path.exists():
        return set()
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return {json.loads(line)["slug"] for line in f if line.strip()}


def fetch_gamma_events(slugs: Iterable[str], *, path: Path | None = None, client=None, batch: int = 20) -> int:
    """Download the Gamma events not cached yet (descriptions only), `batch` slugs per request,
    at 5% of the documented /events limit. Returns how many new events were stored."""
    from pmidas.venue.http import HttpClient, RateLimiter

    path = path or CLIMA_DIR / "gamma_events.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    have = _cached_slugs(path)
    todo = [s for s in dict.fromkeys(slugs) if s and s not in have]
    if not todo:
        return 0
    own = client is None
    http = client or HttpClient(limiter=RateLimiter(safety=0.05), user_agent=USER_AGENT)
    stored = 0
    try:
        with gzip.open(path, "at", encoding="utf-8") as f:
            for i in range(0, len(todo), batch):
                chunk = todo[i:i + batch]
                body = http.get_json(GAMMA_EVENTS, {"slug": chunk, "limit": len(chunk)}) or []
                for e in body:
                    f.write(json.dumps(_trim_event(e), ensure_ascii=False) + "\n")
                    stored += 1
                missing = set(chunk) - {e.get("slug") for e in body}
                if missing:
                    log.warning("Gamma no devolvió %d eventos (p. ej. %s)", len(missing), sorted(missing)[0])
    finally:
        if own:
            http.close()
    return stored


def load_rules(path: Path | None = None) -> pd.DataFrame:
    """One row per cached event: event_slug, station, source, rule_unit."""
    path = path or CLIMA_DIR / "gamma_events.jsonl.gz"
    rows = []
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                e = json.loads(line)
                r = parse_rules(e.get("description") or "", e.get("resolutionSource"))
                rows.append({"event_slug": e["slug"], "station": r.station, "source": r.source, "rule_unit": r.unit})
    return pd.DataFrame(rows, columns=["event_slug", "station", "source", "rule_unit"]).drop_duplicates("event_slug")


# ----------------------------------------------------------------------------------- prices


def fetch_prices(markets: pd.DataFrame, *, path: Path | None = None, seed: int = 0, chunk: int = 200,
                 max_tokens: int | None = None) -> int:
    """Fetch the YES histories of `markets` into the oracle's PriceCache, whole events at a time
    in a seeded random order of events, so a run stopped early leaves a random set of complete
    events. Returns how many tokens were fetched now."""
    from pmidas.oracles.prices import PriceCache

    events = pd.unique(markets["event_slug"].astype(str))
    order = np.random.default_rng(seed).permutation(len(events))
    rank = {events[i]: k for k, i in enumerate(order)}
    ordered = markets.assign(_r=markets["event_slug"].astype(str).map(rank)).sort_values(["_r", "token_id"])
    tokens: Sequence[str] = list(dict.fromkeys(ordered["token_id"].astype(str)))
    if max_tokens is not None:
        tokens = tokens[:max_tokens]
    done = 0
    with PriceCache(path or CLIMA_DIR / "prices.duckdb") as cache:
        todo = set(cache.missing(tokens))
        pending = [t for t in tokens if t in todo]
        log.info("Historias de precios por bajar: %d de %d", len(pending), len(tokens))
        for i in range(0, len(pending), chunk):
            done += cache.fetch(pending[i:i + chunk], log_every=10_000)
            log.info("Historias de precios: %d/%d", min(i + chunk, len(pending)), len(pending))
    return done
