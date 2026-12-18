"""Oracle politica.kalshi: the same US-politics question priced by Kalshi's crowd.

For a Polymarket market whose rules match a Kalshi market (politica_match: FOMC decisions,
chamber control, Senate/governor/House races, 2025 NJ/VA governor and NYC mayor), the oracle's
probability at decision time t is Kalshi's mid: (yes_bid + yes_ask) / 2 at the close of the last
hourly candle ending at or before t. A quote counts when both sides are posted and the spread is
at most 6¢; a "tail" quote (bid 0 with an ask of 1-2¢, or ask 1 with a bid of 98-99¢) counts as
the middle of that one-cent band, flagged `kalshi_tail`. Several Kalshi legs (a "25+ bps hike" is
"25 bps" + ">25 bps") add up their mids, and every leg must have a quote.

Decisions: 30 days, 7 days and 1 day before Polymarket's scheduled end, plus 6 hours for FOMC
meetings; kept while the Polymarket market is open and before Kalshi's scheduled close (for an
FOMC meeting, the minute before the statement). Cluster = the underlying event (meeting, race).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from pmidas.models import Forecast, Market
from pmidas.oracles import politica_data as D
from pmidas.oracles import politica_match as PM
from pmidas.oracles.base import FRAME_COLUMNS
from pmidas.oracles.prices import FetchedHistory

__all__ = ["Built", "KalshiPoliticsOracle", "ORACLE", "build", "build_pairs", "decisions", "kalshi_probabilities"]

log = logging.getLogger(__name__)

NAME = "politica.kalshi"
VERSION = "1"
CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)
HORIZONS = {"30d": timedelta(days=30), "7d": timedelta(days=7), "1d": timedelta(days=1)}
FED_HORIZONS = {**HORIZONS, "6h": timedelta(hours=6)}
MAX_SPREAD = 0.06
TAIL_BAND = 0.02
MAX_CANDLE_AGE = pd.Timedelta(hours=3)
PRICES_PATH = D.CACHE_DIR / "prices.duckdb"


@dataclass(frozen=True)
class Built:
    frame: pd.DataFrame  # FRAME_COLUMNS + extras
    decisions: pd.DataFrame  # every decision row, with p_oracle / p_market (NaN when missing)
    pairs: pd.DataFrame
    rejected: pd.DataFrame


def find_event(spec: PM.Spec, f: D.Fetcher, by_series: dict[str, list[dict]], known: set[str],
               max_age_hours: float | None = None) -> tuple[str, str, list[dict]]:
    """The first candidate series that lists the event (else the first candidate), with its
    markets; series fetched once per run through `by_series`."""
    cands = PM.kalshi_candidates(spec)
    for i, (series, event) in enumerate(cands):
        if i > 0 and series not in known:
            continue
        if series not in by_series:
            by_series[series] = D.kalshi_all_markets(f, series, max_age_hours=max_age_hours)
        if any(m.get("event_ticker") == event for m in by_series[series]):
            return series, event, by_series[series]
    series, event = cands[0]
    return series, event, by_series[series]


def build_pairs(universe: pd.DataFrame, f: D.Fetcher) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(pairs, rejected) for every Polymarket market the parsers can read."""
    specs = [(r, PM.parse_question(r.question)) for r in universe.itertuples(index=False)]
    specs = [(r, s) for r, s in specs if s is not None]
    by_series: dict[str, list[dict]] = {}
    known = {str(x.get("ticker")) for x in D.kalshi_series(f)}
    pairs, rejected = [], []
    for r, s in specs:
        series, event, kalshi = find_event(s, f, by_series, known)
        try:
            rules = D.poly_rules(f, r.event_slug or "", r.condition_id)
        except Exception as exc:  # noqa: BLE001 - a missing description is a rejection, not a crash
            rules = ""
            log.warning("Reglas de %s no disponibles: %s", r.event_slug, exc)
        res = PM.match_one(r.condition_id, r.question, s, kalshi, rules, pd.Timestamp(r.end_time), (series, event))
        if isinstance(res, PM.Pair):
            pairs.append({**res.__dict__, "tickers": list(res.tickers)})
        else:
            rejected.append({k: v for k, v in res.__dict__.items() if k != "extra"})
    markets = {m["ticker"]: m for ms in by_series.values() for m in ms}
    pdf = pd.DataFrame(pairs, columns=["condition_id", "kind", "event", "tickers", "series", "kalshi_close", "note"])
    if len(pdf):
        pdf["kalshi_markets"] = [[markets[t] for t in ts] for ts in pdf["tickers"]]
    return pdf, pd.DataFrame(rejected, columns=["condition_id", "question", "kind", "reason"])


def decisions(pairs: pd.DataFrame, universe: pd.DataFrame) -> pd.DataFrame:
    """One row per (pair, horizon) while both venues are open at t."""
    if pairs.empty:
        return pd.DataFrame()
    base = pairs.merge(universe, on="condition_id", how="inner")
    rows = []
    for r in base.itertuples(index=False):
        hz = FED_HORIZONS if r.kind == "fed" else HORIZONS
        for label, delta in hz.items():
            rows.append({**r._asdict(), "h": label, "t": pd.Timestamp(r.end_time) - delta})
    dec = pd.DataFrame(rows)
    dec["t"] = pd.to_datetime(dec["t"], utc=True)
    start = pd.to_datetime(dec["start_time"], utc=True)
    keep = (dec["t"] < pd.to_datetime(dec["closed_time"], utc=True)) & (start.isna() | (start < dec["t"]))
    keep &= dec["t"] < pd.to_datetime(dec["kalshi_close"], utc=True, format="ISO8601")
    return dec[keep].reset_index(drop=True)


def quote(candles: pd.DataFrame, t: pd.Timestamp) -> tuple[float, pd.Timestamp | None, float, bool]:
    """(mid, candle end, spread, tail) of one Kalshi market at t; mid NaN when not usable."""
    if candles.empty:
        return np.nan, None, np.nan, False
    ends = candles["end"].dt.tz_convert("UTC").dt.tz_localize(None).to_numpy(dtype="datetime64[ns]")
    i = int(np.searchsorted(ends, np.datetime64(t.tz_convert("UTC").tz_localize(None), "ns"), side="right")) - 1
    if i < 0:
        return np.nan, None, np.nan, False
    r = candles.iloc[i]
    end = r["end"]
    if t - end > MAX_CANDLE_AGE:
        return np.nan, end, np.nan, False
    bid, ask = float(r["bid"]), float(r["ask"])
    if not (np.isfinite(bid) and np.isfinite(ask)) or ask <= bid:
        return np.nan, end, np.nan, False
    if bid <= 0 and 0 < ask <= TAIL_BAND or ask >= 1 and 1 - TAIL_BAND <= bid < 1:
        return (bid + ask) / 2, end, ask - bid, True
    if bid <= 0 or ask >= 1 or ask - bid > MAX_SPREAD + 1e-9:
        return np.nan, end, ask - bid, False
    return (bid + ask) / 2, end, ask - bid, False


def _window(ts: pd.Series) -> tuple[int, int]:
    lo = pd.Timestamp(ts.min()) - pd.Timedelta(hours=12)
    hi = pd.Timestamp(ts.max())
    return int(lo.timestamp()), int(hi.timestamp())


def kalshi_probabilities(dec: pd.DataFrame, f: D.Fetcher, *, max_age_hours: float | None = None) -> pd.DataFrame:
    """p_oracle per decision: the sum of its legs' Kalshi mids (NaN if any leg has none)."""
    if dec.empty:
        return dec
    leg_rows = [(i, m) for i, ms in zip(dec.index, dec["kalshi_markets"]) for m in ms]
    by_ticker: dict[str, list[int]] = {}
    market_of: dict[str, dict] = {}
    for i, m in leg_rows:
        by_ticker.setdefault(m["ticker"], []).append(i)
        market_of[m["ticker"]] = m
    mids: dict[tuple[int, str], tuple[float, Any, float, bool]] = {}
    for n, (ticker, idx) in enumerate(sorted(by_ticker.items()), 1):
        m = market_of[ticker]
        lo, hi = _window(dec.loc[idx, "t"])
        c = D.candles_frame(D.kalshi_candles(f, ticker.split("-")[0], m, start=lo, end=hi, max_age_hours=max_age_hours))
        for i in idx:
            mids[(i, ticker)] = quote(c, dec.at[i, "t"])
        if n % 100 == 0:
            log.info("Velas de Kalshi: %d/%d mercados", n, len(by_ticker))
    p, spread, tail, end = [], [], [], []
    for i, ms in zip(dec.index, dec["kalshi_markets"]):
        q = [mids[(i, m["ticker"])] for m in ms]
        ok = all(np.isfinite(x[0]) for x in q)
        p.append(float(sum(x[0] for x in q)) if ok else np.nan)
        spread.append(float(max(x[2] for x in q)) if ok else np.nan)
        tail.append(bool(any(x[3] for x in q)) if ok else False)
        end.append(min((x[1] for x in q if x[1] is not None), default=pd.NaT))
    return dec.assign(p_kalshi=p, kalshi_spread=spread, kalshi_tail=tail,
                      kalshi_candle_end=pd.to_datetime(pd.Series(end, index=dec.index), utc=True))


def attach_market_prices(dec: pd.DataFrame, explorer_points: pd.DataFrame) -> pd.DataFrame:
    """p_market with the explorer's one rule (history.prices_at through FetchedHistory), from the
    explorer's points for the tokens it holds and from our PriceCache for the rest."""
    from pmidas.oracles.prices import cached_points

    if dec.empty:
        return dec.assign(p_market=np.nan, price_age_h=np.nan)
    tokens = dec["token_id"].astype(str).unique()
    exp = explorer_points[explorer_points["token_id"].isin(tokens)]
    rest = sorted(set(tokens) - set(exp.loc[exp["bucket_seconds"] > 0, "token_id"]))
    pts = pd.concat([exp, cached_points(PRICES_PATH, pd.Series(rest, dtype=str))], ignore_index=True)
    mk = dec[["condition_id", "token_id", "closed_time"]].drop_duplicates("token_id")
    with FetchedHistory(pts, mk) as h:
        got = h.prices_at(dec[["token_id", "t"]])
    return dec.assign(p_market=got["price"].to_numpy(dtype=float), price_age_h=got["age_hours"].to_numpy(dtype=float))


def to_frame(dec: pd.DataFrame) -> pd.DataFrame:
    ok = np.isfinite(dec["p_kalshi"].to_numpy(dtype=float)) & np.isfinite(dec["p_market"].to_numpy(dtype=float))
    ok &= dec["payout"].notna().to_numpy()
    df = dec[ok].copy()
    df["oracle"] = NAME
    df["cluster"] = df["event"]
    df["p_oracle"] = df["p_kalshi"].clip(0.0, 1.0)
    df["as_of"] = df["kalshi_candle_end"]
    df["kalshi_tickers"] = df["tickers"].map(lambda ts: "+".join(ts))
    extras = ["h", "kind", "event", "kalshi_tickers", "kalshi_spread", "kalshi_tail", "price_age_h", "end_time",
              "event_slug"]
    for c in ("as_of", "t", "start_time", "closed_time", "end_time"):
        df[c] = pd.to_datetime(df[c], utc=True)
    return df[list(FRAME_COLUMNS) + extras].sort_values(["t", "condition_id"]).reset_index(drop=True)


def build(*, refresh_universe: bool = False, f: D.Fetcher | None = None) -> Built:
    """Pairs, decisions, Kalshi mids and Polymarket prices, from the caches (fetching what is
    missing: Kalshi markets and candles, Polymarket rules)."""
    universe, pts = D.load_universe(refresh=refresh_universe)
    universe = universe[universe["payout"].notna()]
    own = f is None
    f = f or D.Fetcher()
    try:
        pairs, rejected = build_pairs(universe, f)
        dec = decisions(pairs, universe)
        dec = kalshi_probabilities(dec, f)
    finally:
        if own:
            f.close()
    dec = attach_market_prices(dec, pts)
    return Built(to_frame(dec), dec, pairs, rejected)


class KalshiPoliticsOracle:
    name = NAME
    version = VERSION
    description = ("Política de EE. UU. (Fed, control del Congreso, carreras al Senado, gobernaciones y cámara): "
                   "el precio medio de Kalshi para la misma pregunta.")

    def __init__(self) -> None:
        self._fetcher: D.Fetcher | None = None
        self._by_series: dict[str, list[dict]] = {}

    def applies(self, market: Market) -> bool:
        return PM.parse_question(market.question) is not None

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        """Kalshi's mid now, for an open Polymarket market whose rules match. Kalshi data is cached
        for the run (markets 6 h, candles 30 min)."""
        spec = PM.parse_question(market.question)
        if spec is None or len(market.outcomes) != 2:
            return []
        f = self._fetcher = self._fetcher or D.Fetcher()
        known = {str(x.get("ticker")) for x in D.kalshi_series(f, max_age_hours=24.0)}
        series, event, kalshi = find_event(spec, f, self._by_series, known, max_age_hours=6.0)
        kalshi = [m for m in kalshi if not m.get("result")]
        rules = D.poly_rules(f, market.event_slug or "", market.condition_id)
        end = pd.Timestamp(market.end_time) if market.end_time else pd.Timestamp(as_of)
        res = PM.match_one(market.condition_id, market.question, spec, kalshi, rules, end, (series, event))
        if not isinstance(res, PM.Pair):
            return []
        t = pd.Timestamp(as_of).tz_convert("UTC")
        quotes = []
        for ticker in res.tickers:
            m = next(k for k in kalshi if k["ticker"] == ticker)
            lo, hi = int((t - pd.Timedelta(hours=6)).timestamp()), int(t.timestamp())
            c = D.candles_frame(D.kalshi_candles(f, series, m, start=lo - lo % 3600, end=hi - hi % 1800,
                                                 max_age_hours=0.5))
            quotes.append(quote(c, t))
        if not quotes or not all(np.isfinite(q[0]) for q in quotes):
            return []
        p = float(np.clip(sum(q[0] for q in quotes), 0.0, 1.0))
        stamp = min(q[1] for q in quotes).to_pydatetime()
        note = f"Kalshi {res.note}: medio {p:.3f}, spread máx. {max(q[2] for q in quotes) * 100:.0f}¢"
        until = (stamp + timedelta(hours=6))
        yes, no = market.outcomes[0].token_id, market.outcomes[1].token_id
        return [Forecast(NAME, market.condition_id, yes, p, stamp, until, version=VERSION, note=note),
                Forecast(NAME, market.condition_id, no, 1.0 - p, stamp, until, version=VERSION, note=note)]

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        """Rows with t in [since, until), from the caches (see politica_run)."""
        df = build().frame
        return df[(df["t"] >= pd.Timestamp(since)) & (df["t"] < pd.Timestamp(until))].reset_index(drop=True)


ORACLE = KalshiPoliticsOracle()
