"""Data for the US-politics oracles: Kalshi markets and candles, Wikipedia revisions, Polymarket
markets from the explorer snapshot. Read only, public endpoints, no keys.

Every response is cached on disk under data/oracles/politica/ (JSON, written atomically) and
never fetched twice: a backtest reads the cache, a re-run resumes where the last one stopped.
Only live calls (`max_age_hours`) refresh an entry.

- Kalshi (api.elections.kalshi.com/trade-api/v2): series, markets with their rules text, and
  hourly candlesticks. A candle's closes (yes_bid, yes_ask, last price) are the book at
  `end_period_ts`, so the candle is known at its end: point in time with the book.
- Wikipedia (MediaWiki API): the wikitext of a page as it stood at a given time, through the
  revision history (rvstart + rvdir=older), so a table read "as of t" is what was public at t.

Pacing: at most ~2 requests a second per host (RESEARCH_LIMITS), a descriptive user agent
without personal data, and the OS certificate store (this network inspects HTTPS).
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd

from pmidas.paths import DATA_DIR
from pmidas.venue.http import ApiError, HttpClient, RateLimiter

__all__ = [
    "CACHE_DIR", "Fetcher", "KALSHI", "candles_frame", "kalshi_all_markets", "kalshi_candles", "kalshi_cutoff",
    "kalshi_historical_markets", "kalshi_markets", "kalshi_series",
    "wiki_revision_at", "wiki_revisions",
]

log = logging.getLogger(__name__)

CACHE_DIR = DATA_DIR / "oracles" / "politica"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
WIKI = "https://en.wikipedia.org/w/api.php"
GAMMA_EVENTS = "https://gamma-api.polymarket.com/events"
USER_AGENT = "pmidas-research/0.1 (read-only research on public market and election data)"
# Requests per 10 s: about two a second per host.
RESEARCH_LIMITS = (
    ("api.elections.kalshi.com", "", 20),
    ("en.wikipedia.org", "", 10),
    ("gamma-api.polymarket.com", "", 20),
    ("xtracker.polymarket.com", "", 10),
)
HOUR = 3600
CANDLE_CHUNK_HOURS = 4000  # Kalshi serves at most ~5000 candles per request


def _key(params: Mapping[str, Any] | None) -> str:
    text = json.dumps(dict(sorted((params or {}).items())), sort_keys=True, default=str)
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:12]


class Fetcher:
    """Cached GETs: a file per request under `cache`. The HTTP client is made on first need,
    so a run on a full cache touches no network. `offline=True` never fetches (tests)."""

    def __init__(self, cache: Path = CACHE_DIR, http: HttpClient | None = None, offline: bool = False) -> None:
        self.cache = Path(cache)
        self._http = http
        self._own = http is None
        self.offline = offline
        self.fetched = 0

    @property
    def http(self) -> HttpClient:
        if self._http is None:
            self._http = HttpClient(limiter=RateLimiter(limits=RESEARCH_LIMITS, safety=1.0), user_agent=USER_AGENT)
        return self._http

    def close(self) -> None:
        if self._own and self._http is not None:
            self._http.close()
            self._http = None

    def __enter__(self) -> Fetcher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def get(self, url: str, params: Mapping[str, Any] | None, rel: str, *, max_age_hours: float | None = None,
            allow_404: bool = False) -> Any:
        """JSON of url+params, from `cache/rel` when present (and younger than max_age_hours)."""
        path = self.cache / rel
        if path.exists():
            fresh = max_age_hours is None or (time.time() - path.stat().st_mtime) / 3600 < max_age_hours
            if fresh or self.offline:
                return json.loads(path.read_text(encoding="utf-8"))
        if self.offline:
            raise FileNotFoundError(f"sin caché para {rel} (modo sin red)")
        body = self.http.get_json(url, params, allow_404=allow_404)
        self.fetched += 1
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        return body

    def has(self, rel: str) -> bool:
        return (self.cache / rel).exists()


# ------------------------------------------------------------------------------------- Kalshi


def kalshi_series(f: Fetcher, *, max_age_hours: float | None = None) -> list[dict]:
    """Every Kalshi series (ticker, title, category, tags, frequency)."""
    body = f.get(f"{KALSHI}/series", {}, "kalshi/series.json", max_age_hours=max_age_hours)
    return list((body or {}).get("series") or [])


def kalshi_markets(f: Fetcher, series: str, *, status: str | None = None,
                   max_age_hours: float | None = None) -> list[dict]:
    """All markets of a series (every page; each page cached apart so a cut run resumes)."""
    out: list[dict] = []
    cursor: str | None = None
    for page in range(200):
        params = {"series_ticker": series, "limit": 1000, "status": status, "cursor": cursor}
        rel = f"kalshi/markets/{series}/{status or 'all'}_{page:03d}_{_key(params)}.json"
        body = f.get(f"{KALSHI}/markets", {k: v for k, v in params.items() if v is not None}, rel,
                     max_age_hours=max_age_hours) or {}
        out.extend(body.get("markets") or [])
        cursor = body.get("cursor") or None
        if not cursor or not body.get("markets"):
            break
    return out


def kalshi_historical_markets(f: Fetcher, series: str, *, max_age_hours: float | None = None) -> list[dict]:
    """Markets of a series settled before Kalshi's historical cutoff (/historical/markets)."""
    out: list[dict] = []
    cursor: str | None = None
    for page in range(200):
        params = {"series_ticker": series, "limit": 1000, "cursor": cursor}
        rel = f"kalshi/historical/{series}/{page:03d}_{_key(params)}.json"
        body = f.get(f"{KALSHI}/historical/markets", {k: v for k, v in params.items() if v is not None}, rel,
                     max_age_hours=max_age_hours, allow_404=True) or {}
        got = [m for m in body.get("markets") or [] if str(m.get("ticker", "")).startswith(series + "-")]
        out.extend(got)
        cursor = body.get("cursor") or None
        if not cursor or not body.get("markets"):
            break
    return out


def kalshi_cutoff(f: Fetcher, *, max_age_hours: float | None = 24.0) -> pd.Timestamp:
    """Markets settled before this moment live under /historical (markets and candles)."""
    body = f.get(f"{KALSHI}/historical/cutoff", {}, "kalshi/historical_cutoff.json", max_age_hours=max_age_hours) or {}
    return utc(body.get("market_settled_ts") or "1970-01-01")


def kalshi_all_markets(f: Fetcher, series: str, *, max_age_hours: float | None = None) -> list[dict]:
    """Live and historical markets of a series, one entry per ticker (historical marked)."""
    seen: dict[str, dict] = {}
    for m in kalshi_historical_markets(f, series, max_age_hours=max_age_hours):
        seen[m["ticker"]] = {**m, "_historical": True}
    for m in kalshi_markets(f, series, max_age_hours=max_age_hours):
        seen.setdefault(m["ticker"], {**m, "_historical": False})
    return list(seen.values())


def _ts(value: Any) -> int | None:
    if value in (None, ""):
        return None
    return int(pd.Timestamp(value).timestamp())


def kalshi_candles(f: Fetcher, series: str, market: Mapping[str, Any], *, start: int | None = None,
                   end: int | None = None, max_age_hours: float | None = None) -> list[dict]:
    """Hourly candlesticks of one market over [start, end] (unix seconds; default: its open to
    its close). Settled markets are cached for good; pass max_age_hours for open ones."""
    ticker = market["ticker"]
    lo = start if start is not None else _ts(market.get("open_time"))
    hi = end if end is not None else _ts(market.get("close_time"))
    if lo is None or hi is None or hi <= lo:
        return []
    out: list[dict] = []
    a = lo - lo % HOUR
    while a < hi:
        b = min(hi, a + CANDLE_CHUNK_HOURS * HOUR)
        params = {"start_ts": a, "end_ts": b, "period_interval": 60}
        hist = bool(market.get("_historical"))
        rel = f"kalshi/candles/{series}/{ticker}_{a}_{b}{'_h' if hist else ''}.json"
        url = (f"{KALSHI}/historical/markets/{ticker}/candlesticks" if hist
               else f"{KALSHI}/series/{series}/markets/{ticker}/candlesticks")
        try:
            body = f.get(url, params, rel, max_age_hours=max_age_hours, allow_404=True) or {}
        except ApiError as exc:
            log.warning("Velas de %s no disponibles: %s", ticker, exc)
            body = {}
        out.extend(body.get("candlesticks") or [])
        a = b
    return out


def _num(d: Mapping[str, Any] | None, key: str) -> float:
    """A candle field: live candles say close_dollars, historical ones close."""
    if not d:
        return np.nan
    v = d.get(key)
    if v in (None, "") and key.endswith("_dollars"):
        v = d.get(key[: -len("_dollars")])
    if v in (None, ""):
        return np.nan
    return float(v)


def candles_frame(candles: list[dict]) -> pd.DataFrame:
    """end (UTC), bid, ask (closes of yes_bid/yes_ask), last (close of the traded price) and
    volume per hourly candle, sorted by end."""
    rows = []
    for c in candles:
        rows.append((int(c["end_period_ts"]), _num(c.get("yes_bid"), "close_dollars"),
                     _num(c.get("yes_ask"), "close_dollars"), _num(c.get("price"), "close_dollars"),
                     float(c.get("volume_fp") or c.get("volume") or 0)))
    df = pd.DataFrame(rows, columns=["end", "bid", "ask", "last", "volume"])
    df["end"] = pd.to_datetime(df["end"], unit="s", utc=True)
    return df.drop_duplicates("end", keep="last").sort_values("end").reset_index(drop=True)


# --------------------------------------------------------------------------------- Polymarket


def gamma_event(f: Fetcher, slug: str) -> dict:
    """A Polymarket event as Gamma serves it (title, description = resolution rules, markets)."""
    body = f.get(GAMMA_EVENTS, {"slug": slug}, f"gamma/{_safe(slug)}.json") or []
    return body[0] if isinstance(body, list) and body else {}


def poly_rules(f: Fetcher, event_slug: str, condition_id: str) -> str:
    """Resolution text of one Polymarket market: its own description, else its event's."""
    ev = gamma_event(f, event_slug) if event_slug else {}
    for m in ev.get("markets") or []:
        if str(m.get("conditionId", "")).lower() == str(condition_id).lower():
            return str(m.get("description") or ev.get("description") or "")
    return str(ev.get("description") or "")


# ---------------------------------------------------------------------------------- Wikipedia


def wiki_revisions(f: Fetcher, title: str, *, since: datetime, until: datetime) -> list[dict]:
    """Revision ids and timestamps of a page in [since, until), oldest first (no content)."""
    out: list[dict] = []
    cont: dict[str, str] = {}
    for page in range(100):
        params = {"action": "query", "format": "json", "formatversion": 2, "prop": "revisions", "titles": title,
                  "rvprop": "ids|timestamp|size", "rvlimit": 500, "rvdir": "newer",
                  "rvstart": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "rvend": until.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  **cont}
        rel = f"wiki/revlist/{_safe(title)}_{_key(params)}.json"
        body = f.get(WIKI, params, rel) or {}
        pages = (body.get("query") or {}).get("pages") or []
        for p in pages:
            out.extend(p.get("revisions") or [])
        cont = body.get("continue") or {}
        cont = {k: v for k, v in cont.items() if k != "continue"}
        if not cont:
            break
    return out


def wiki_revision_at(f: Fetcher, title: str, t: datetime) -> tuple[int | None, str | None, str]:
    """(revid, timestamp, wikitext) of the newest revision of `title` at or before t."""
    params = {"action": "query", "format": "json", "formatversion": 2, "prop": "revisions", "titles": title,
              "rvprop": "ids|timestamp|content", "rvslots": "main", "rvlimit": 1, "rvdir": "older",
              "rvstart": pd.Timestamp(t).strftime("%Y-%m-%dT%H:%M:%SZ")}
    rel = f"wiki/rev/{_safe(title)}_{pd.Timestamp(t).strftime('%Y%m%dT%H%M')}.json"
    body = f.get(WIKI, params, rel) or {}
    pages = (body.get("query") or {}).get("pages") or []
    for p in pages:
        for r in p.get("revisions") or []:
            text = ((r.get("slots") or {}).get("main") or {}).get("content") or ""
            return r.get("revid"), r.get("timestamp"), text
    return None, None, ""


def wiki_revision(f: Fetcher, revid: int) -> str:
    """Wikitext of one revision (cached by id: revisions never change)."""
    params = {"action": "query", "format": "json", "formatversion": 2, "prop": "revisions", "revids": revid,
              "rvprop": "ids|timestamp|content", "rvslots": "main"}
    body = f.get(WIKI, params, f"wiki/revid/{revid}.json") or {}
    for p in (body.get("query") or {}).get("pages") or []:
        for r in p.get("revisions") or []:
            return ((r.get("slots") or {}).get("main") or {}).get("content") or ""
    return ""


def _safe(title: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in title)[:120]


def utc(t: datetime | pd.Timestamp | str) -> pd.Timestamp:
    ts = pd.Timestamp(t)
    return ts.tz_localize(UTC) if ts.tzinfo is None else ts.tz_convert(UTC)


# ------------------------------------------------------------------------- Polymarket universe

UNIVERSE_PATH = CACHE_DIR / "poly_universe.parquet"
EXPLORER_PRICES_PATH = CACHE_DIR / "explorer_prices.parquet"
# Questions the matchers can read (Fed meetings, races, chamber control, seats, mayors, nominees).
# A cheap superset: the matchers decide; no filter on volume or outcome (final volume is look-ahead).
_QUESTION_RE = ("(?i)(interest rates|senate|governor|house seat|control the (house|senate)|mayoral|"
                "nominee|primary|election)")


def universe_from_store(store, *, since: str = "2025-10-01") -> tuple[pd.DataFrame, pd.DataFrame]:
    """(markets, explorer price points): binary markets ending since `since` whose question the
    matchers may read, resolved or not, with the Yes token, its payout if resolved, and fees."""
    sql = f"""
        SELECT m.condition_id, o.token_id, m.question, m.slug, m.event_id, m.event_slug, m.neg_risk_id,
               m.category, m.start_time, m.end_time, m.closed_time, m.resolved, coalesce(m.volume_usd, 0) AS volume_usd,
               CASE WHEN m.fee_type IS NULL THEN 0.0 ELSE coalesce(m.taker_fee_rate, 0.0) END AS fee_rate,
               coalesce(m.fee_exponent, 1.0) AS fee_exponent, m.fee_type,
               coalesce(o.payout, CASE WHEN o.winner THEN 1.0 WHEN NOT o.winner THEN 0.0 END) AS payout
        FROM markets m JOIN outcomes o ON o.condition_id = m.condition_id AND o.outcome_index = 0
        WHERE m.n_outcomes = 2 AND m.end_time >= TIMESTAMPTZ '{since}' AND regexp_matches(m.question, '{_QUESTION_RE}')
    """
    mk = store.con.execute(sql).df()
    for c in ("start_time", "end_time", "closed_time"):
        mk[c] = pd.to_datetime(mk[c], utc=True)
    ids = pd.DataFrame({"token_id": mk["token_id"].astype(str)})
    store.con.register("_pol_tokens", ids)
    try:
        pts = store.con.execute("SELECT token_id, ts, price, bucket_seconds FROM prices "
                                "WHERE token_id IN (SELECT token_id FROM _pol_tokens)").df()
    finally:
        store.con.unregister("_pol_tokens")
    pts["ts"] = pd.to_datetime(pts["ts"], utc=True)
    mk["explorer_prices"] = mk["token_id"].isin(set(pts.loc[pts["bucket_seconds"] > 0, "token_id"]))
    return mk, pts


def load_universe(*, refresh: bool = False, cache: Path = CACHE_DIR) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Markets and explorer price points from the cache, or (refresh) from a read-only snapshot of
    the explorer store, closed again at once (never data/explorer.duckdb itself)."""
    mpath, ppath = cache / UNIVERSE_PATH.name, cache / EXPLORER_PRICES_PATH.name
    if not refresh and mpath.exists() and ppath.exists():
        mk, pts = pd.read_parquet(mpath), pd.read_parquet(ppath)
        for c in ("start_time", "end_time", "closed_time"):
            mk[c] = pd.to_datetime(mk[c], utc=True)
        pts["ts"] = pd.to_datetime(pts["ts"], utc=True)
        return mk, pts
    from pmidas.explorer.snapshot import open_for_reading

    store = open_for_reading()
    try:
        mk, pts = universe_from_store(store)
        mk["snapshot_time"] = str(getattr(store, "snapshot_time", ""))
    finally:
        store.close()
    cache.mkdir(parents=True, exist_ok=True)
    for df, path in ((mk, mpath), (pts, ppath)):
        tmp = path.with_name(path.name + ".tmp")
        df.to_parquet(tmp, index=False)
        tmp.replace(path)
    log.info("Universo de política: %d mercados, %d puntos de precio del explorador", len(mk), len(pts))
    return mk, pts
