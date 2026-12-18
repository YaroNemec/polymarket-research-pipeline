"""Data for the crypto oracle: Binance candles, Deribit DVOL, Gamma rules and the market list.

Everything is public market data read without keys, cached under data/oracles/cripto/ so a
backtest downloads each series once:

- Binance 1-hour klines (spot api.binance.com; futures fapi.binance.com for HYPE, whose
  markets resolve on HYPEUSDT futures). A candle's close and its high/low are known at its
  close time, so `known_at = open_time + 1 h`.
- Deribit DVOL (30-day implied volatility index of BTC and ETH), hourly OHLC candles; a
  candle's close is known one hour after its timestamp.
- Gamma event descriptions (the resolution rules), as raw JSON.
- The market list and the explorer's price histories, copied once from a read-only snapshot
  of the explorer store (open_for_reading), so nothing here holds the collector's files.

Prices of Polymarket tokens the explorer did not collect come from oracles.prices.PriceCache.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from pmidas.oracles.cripto_specs import COINS, spec_for
from pmidas.paths import DATA_DIR
from pmidas.venue.http import HttpClient, RateLimiter

__all__ = [
    "CACHE_DIR", "dvol_series", "ensure_dvol", "ensure_klines", "fetch_event", "klines", "load_universe",
    "research_client", "universe_from_store",
]

log = logging.getLogger(__name__)

CACHE_DIR = DATA_DIR / "oracles" / "cripto"
USER_AGENT = "pmidas-research/0.1"
BINANCE_SPOT = "https://api.binance.com/api/v3/klines"
BINANCE_FUTURES = "https://fapi.binance.com/fapi/v1/klines"
DERIBIT_DVOL = "https://www.deribit.com/api/v2/public/get_volatility_index_data"
GAMMA_EVENTS = "https://gamma-api.polymarket.com/events"
HOUR_MS = 3_600_000
SPEC_COLUMNS = ("coin", "kind", "lo", "hi", "window", "verb", "window_start")
KLINE_COLUMNS = ("open_time", "open", "high", "low", "close")
DVOL_COLUMNS = ("ts", "open", "high", "low", "close")

# Requests per 10 s, far under each venue's published limits (Binance: 6000 weight a minute,
# a 1000-candle kline request weighs 2; Deribit public: about 20 a second; Gamma /events: 500).
RESEARCH_LIMITS = (
    ("api.binance.com", "", 20),
    ("fapi.binance.com", "", 20),
    ("www.deribit.com", "", 10),
    ("gamma-api.polymarket.com", "", 20),
)


def research_client() -> HttpClient:
    """An HttpClient for these public endpoints, with a generic user agent and slow pacing."""
    return HttpClient(limiter=RateLimiter(limits=RESEARCH_LIMITS, safety=1.0), user_agent=USER_AGENT)


def _ms(t: datetime | pd.Timestamp) -> int:
    return int(pd.Timestamp(t).timestamp() * 1000)


def _floor_hour(t: datetime | pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(t)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return ts.floor("h")


def _read(path: Path, columns: tuple[str, ...], time_col: str) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame({c: pd.Series(dtype="float64") for c in columns}).astype({time_col: "datetime64[ns, UTC]"})
    df = pd.read_parquet(path)
    df[time_col] = pd.to_datetime(df[time_col], utc=True)
    return df


def _write(path: Path, df: pd.DataFrame, time_col: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.drop_duplicates(time_col, keep="last").sort_values(time_col).reset_index(drop=True)
    tmp = path.with_name(path.name + ".tmp")
    out.to_parquet(tmp, index=False)
    tmp.replace(path)


# ----------------------------------------------------------------------------------- Binance


def kline_path(code: str, cache: Path = CACHE_DIR) -> Path:
    coin = COINS[code]
    return cache / "klines" / f"{coin.venue}_{coin.symbol}_1h.parquet"


def _gaps(have: pd.Series, start: pd.Timestamp, end: pd.Timestamp) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Hour ranges in [start, end) not covered by the sorted timestamps `have`, coarsely: what is
    before the first and after the last cached candle (the cache is filled contiguously)."""
    if have.empty:
        return [(start, end)] if start < end else []
    lo, hi = have.min(), have.max() + pd.Timedelta(hours=1)
    out = []
    if start < lo:
        out.append((start, lo))
    if hi < end:
        out.append((hi, end))
    return out


def ensure_klines(code: str, start: datetime, end: datetime, *, http: HttpClient | None = None,
                  cache: Path = CACHE_DIR) -> int:
    """Download the closed 1-hour candles of `code` in [start, end) that are not cached yet.
    Returns how many candles were added."""
    coin = COINS[code]
    path = kline_path(code, cache)
    df = _read(path, KLINE_COLUMNS, "open_time")
    now = pd.Timestamp.now(tz=UTC).floor("h") - pd.Timedelta(hours=1)  # last closed candle
    s, e = _floor_hour(start), min(_floor_hour(end), now)
    todo = _gaps(df["open_time"], s, e)
    if not todo:
        return 0
    own = http is None
    client = http or research_client()
    url = BINANCE_FUTURES if coin.venue == "futures" else BINANCE_SPOT
    rows: list[list] = []
    try:
        for a, b in todo:
            cursor = _ms(a)
            while cursor < _ms(b):
                body = client.get_json(url, {"symbol": coin.symbol, "interval": "1h", "startTime": cursor,
                                             "endTime": _ms(b) - 1, "limit": 1000})
                if not body:
                    cursor += 1000 * HOUR_MS  # nothing listed yet in this stretch: skip ahead
                    continue
                rows.extend(r[:5] for r in body)
                cursor = int(body[-1][0]) + HOUR_MS
    finally:
        if own:
            client.close()
    if not rows:
        return 0
    new = pd.DataFrame(rows, columns=list(KLINE_COLUMNS))
    new["open_time"] = pd.to_datetime(new["open_time"].astype("int64"), unit="ms", utc=True)
    for c in KLINE_COLUMNS[1:]:
        new[c] = new[c].astype(float)
    _write(path, pd.concat([df, new], ignore_index=True), "open_time")
    log.info("Velas de %s: %d nuevas", coin.symbol, len(new))
    return len(new)


def klines(code: str, cache: Path = CACHE_DIR) -> pd.DataFrame:
    """Cached 1-hour candles of `code` with `known_at` (= open_time + 1 h), sorted."""
    df = _read(kline_path(code, cache), KLINE_COLUMNS, "open_time").sort_values("open_time").reset_index(drop=True)
    df["known_at"] = df["open_time"] + pd.Timedelta(hours=1)
    return df


# ------------------------------------------------------------------------------------ Deribit


def dvol_path(currency: str, cache: Path = CACHE_DIR) -> Path:
    return cache / "dvol" / f"{currency}_1h.parquet"


def ensure_dvol(currency: str, start: datetime, end: datetime, *, http: HttpClient | None = None,
                cache: Path = CACHE_DIR) -> int:
    """Download hourly DVOL candles of `currency` (BTC or ETH) in [start, end) not cached yet."""
    path = dvol_path(currency, cache)
    df = _read(path, DVOL_COLUMNS, "ts")
    now = pd.Timestamp.now(tz=UTC).floor("h") - pd.Timedelta(hours=1)
    todo = _gaps(df["ts"], _floor_hour(start), min(_floor_hour(end), now))
    if not todo:
        return 0
    own = http is None
    client = http or research_client()
    rows: list[list] = []
    try:
        for a, b in todo:
            hi = _ms(b) - 1
            while hi > _ms(a):  # Deribit pages backwards: `continuation` is the next end
                body = client.get_json(DERIBIT_DVOL, {"currency": currency, "start_timestamp": _ms(a),
                                                      "end_timestamp": hi, "resolution": "3600"})
                res = (body or {}).get("result") or {}
                data = res.get("data") or []
                rows.extend(data)
                cont = res.get("continuation")
                if not data or cont is None or int(cont) >= hi:
                    break
                hi = int(cont)
    finally:
        if own:
            client.close()
    if not rows:
        return 0
    new = pd.DataFrame([r[:5] for r in rows], columns=list(DVOL_COLUMNS))
    new["ts"] = pd.to_datetime(new["ts"].astype("int64"), unit="ms", utc=True)
    for c in DVOL_COLUMNS[1:]:
        new[c] = new[c].astype(float)
    _write(path, pd.concat([df, new], ignore_index=True), "ts")
    log.info("DVOL de %s: %d nuevas", currency, len(new))
    return len(new)


def dvol_series(currency: str, cache: Path = CACHE_DIR) -> pd.DataFrame:
    """Cached DVOL candles with `known_at` (= ts + 1 h) and `vol` (close / 100, annualized)."""
    df = _read(dvol_path(currency, cache), DVOL_COLUMNS, "ts").sort_values("ts").reset_index(drop=True)
    df["known_at"] = df["ts"] + pd.Timedelta(hours=1)
    df["vol"] = df["close"] / 100.0
    return df


# -------------------------------------------------------------------------------------- Gamma


def fetch_event(slug: str, *, http: HttpClient | None = None, cache: Path = CACHE_DIR) -> list[dict]:
    """Gamma's event JSON for `slug` (rules in `description`), cached as downloaded."""
    path = cache / "gamma_events" / f"{slug}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    own = http is None
    client = http or research_client()
    try:
        body = client.get_json(GAMMA_EVENTS, {"slug": slug}) or []
    finally:
        if own:
            client.close()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return body


# ----------------------------------------------------------------------------- market list

_QUESTION_FILTER = (r"regexp_matches(m.question, '^Will (the price of )?(Bitcoin|Ethereum|Solana|XRP|Dogecoin|BNB|"
                    r"Hyperliquid|Chainlink|Zcash|AVAX|Sui) ')")


def with_specs(mk: pd.DataFrame) -> pd.DataFrame:
    """The markets the question parser covers, with their spec columns (coin, kind, lo, hi,
    window, verb, window_start), parsed again on every load so a parser change applies at once."""
    parsed = [spec_for(q, e, s) for q, e, s in zip(mk["question"], mk["end_time"], mk["start_time"])]
    keep = np.array([p is not None for p in parsed], dtype=bool)
    out = mk.loc[keep].drop(columns=[c for c in SPEC_COLUMNS if c in mk.columns]).reset_index(drop=True)
    parsed = [p for p in parsed if p is not None]
    for col in ("coin", "kind", "lo", "hi", "window", "verb"):
        out[col] = [getattr(p[0], col) for p in parsed]
    out["window_start"] = pd.to_datetime([p[1] for p in parsed], utc=True)
    return out


def universe_from_store(store, *, min_volume: float = 5_000.0) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(markets, explorer price points) for the crypto threshold markets in an explorer store.

    Markets: the explorer's universe (resolved, binary, known Yes payout, scheduled end and a
    close; recurring included) plus slugs and series, parsed into specs; unparseable or
    inconsistent questions are dropped. Points: every stored history point of their Yes tokens.
    """
    from pmidas.explorer import history

    sql = f"""
        WITH u AS ({history.universe(store, min_volume=min_volume, include_recurring=True, with_prices_only=False)})
        SELECT u.*, m.event_slug, m.series_slug, m.recurring_kind
        FROM u JOIN markets m ON m.condition_id = u.condition_id
        WHERE {_QUESTION_FILTER}
    """
    mk = store.con.execute(sql).df()
    for c in ("start_time", "end_time", "closed_time"):
        mk[c] = pd.to_datetime(mk[c], utc=True)
    mk = with_specs(mk)
    ids = pd.DataFrame({"token_id": mk["token_id"].astype(str)})
    store.con.register("_cripto_tokens", ids)
    try:
        pts = store.con.execute("SELECT token_id, ts, price, bucket_seconds FROM prices "
                                "WHERE token_id IN (SELECT token_id FROM _cripto_tokens)").df()
    finally:
        store.con.unregister("_cripto_tokens")
    pts["ts"] = pd.to_datetime(pts["ts"], utc=True)
    return mk, pts


def load_universe(*, refresh: bool = False, cache: Path = CACHE_DIR, min_volume: float = 5_000.0
                  ) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Markets and explorer price points, from the cache or (refresh) from a read-only snapshot
    of the explorer store, which is closed again at once."""
    mpath, ppath = cache / "universe.parquet", cache / "explorer_prices.parquet"
    if not refresh and mpath.exists() and ppath.exists():
        mk, pts = pd.read_parquet(mpath), pd.read_parquet(ppath)
        for c in ("start_time", "end_time", "closed_time"):
            mk[c] = pd.to_datetime(mk[c], utc=True)
        pts["ts"] = pd.to_datetime(pts["ts"], utc=True)
        return with_specs(mk), pts
    from pmidas.explorer.snapshot import open_for_reading

    store = open_for_reading()
    try:
        mk, pts = universe_from_store(store, min_volume=min_volume)
        mk["snapshot_time"] = store.snapshot_time
    finally:
        store.close()
    cache.mkdir(parents=True, exist_ok=True)
    for df, path in ((mk, mpath), (pts, ppath)):
        tmp = path.with_name(path.name + ".tmp")
        df.to_parquet(tmp, index=False)
        tmp.replace(path)
    log.info("Universo cripto: %d mercados, %d puntos de precio del explorador", len(mk), len(pts))
    return mk, pts


def coins_needed(markets: pd.DataFrame) -> list[str]:
    return sorted(set(markets["coin"]))


def history_span(markets: pd.DataFrame, lookback: timedelta = timedelta(days=45)) -> tuple[datetime, datetime]:
    """Time span of candles a backtest over `markets` needs (with a volatility lookback)."""
    start = min(markets["start_time"].min(), markets["window_start"].min()) - lookback
    return start.to_pydatetime(), markets["end_time"].max().to_pydatetime()


def ensure_all(codes: Iterable[str], start: datetime, end: datetime, *, cache: Path = CACHE_DIR) -> None:
    """Candles for every coin and DVOL for those that have it, over [start, end)."""
    with research_client() as http:
        for code in codes:
            ensure_klines(code, start, end, http=http, cache=cache)
            if COINS[code].dvol:
                ensure_dvol(COINS[code].dvol, start, end, http=http, cache=cache)
