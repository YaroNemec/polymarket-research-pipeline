"""Decisions, point-in-time prices and outside probabilities shared by the US sports oracles.

One decision per paired game and label `h` ("24h", "6h", "2h" before Polymarket's
`game_start_time`), kept only while the market was open: start_time < t < closed_time and t
before the game. Rows are the outcome-0 token (the first-named team).

The market price is the explorer's one rule (history.prices_at): the explorer snapshot for the
tokens it holds, our PriceCache for the rest. That rule treats a point as known only at the end
of its bucket (`price_available_at`), and before July 2026 buckets are 12 h wide, so the price
used at t is often many hours old. Measured against Kalshi's hourly book, a point's price is the
price at the START of its bucket (`price_ts`): the market price at t carries the news of
price_ts, not of t. An outside price read at t would know news the market price we compare with
does not: a fake edge. So Kalshi is read at `price_ts` (never after t): both sides of the
comparison carry the same information time. The Kalshi mid at t is kept as `p_kalshi_t`, for
a diagnostic only.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
import pandas as pd
from scipy.optimize import brentq

from pmidas.explorer import history
from pmidas.oracles.base import FRAME_COLUMNS
from pmidas.oracles.prices import FetchedHistory

__all__ = [
    "HOURS", "KALSHI_MAX_SPREAD", "METHODS", "attach_prices", "decisions", "devig2", "kalshi_mid", "kalshi_pair_mid",
    "to_frame",
]

HOURS = {"24h": 24, "6h": 6, "2h": 2}
KALSHI_MAX_SPREAD = 0.06  # wider books are not a price
KALSHI_MAX_AGE_H = 2.0  # the last hourly candle must be this recent
METHODS = ("multiplicativo", "potencia", "shin")


def decisions(pairs: pd.DataFrame, hours: dict[str, float] = HOURS, require_espn: bool = True) -> pd.DataFrame:
    """One row per (paired game, label) with t = game_start_time - h, market open at t."""
    g = pairs[pairs["espn_id"].notna()] if require_espn else pairs
    parts = []
    for label, h in hours.items():
        t = g["game_start_time"] - pd.Timedelta(hours=h)
        parts.append(g.assign(h=label, t=t))
    if not parts:
        return pairs.iloc[0:0].assign(h=pd.Series(dtype=str), t=pd.Series(dtype="datetime64[ns, UTC]"))
    d = pd.concat(parts, ignore_index=True)
    start = pd.to_datetime(d["start_time"], utc=True)
    keep = (start.isna() | (start < d["t"])) & (d["t"] < pd.to_datetime(d["closed_time"], utc=True))
    keep &= d["t"] < d["game_start_time"]
    return d[keep].reset_index(drop=True)


def read_points(path: Path, token_ids: Iterable[str]) -> pd.DataFrame:
    """Price points of these tokens from our PriceCache file, read only; a download job may hold
    the file for a moment between batches, so retry for a while."""
    import duckdb

    empty = pd.DataFrame({"token_id": pd.Series(dtype=str), "ts": pd.Series(dtype="datetime64[ns, UTC]"),
                          "price": pd.Series(dtype=float), "bucket_seconds": pd.Series(dtype=int)})
    if not Path(path).exists():
        return empty
    ids = pd.DataFrame({"token_id": pd.unique(pd.Series(list(token_ids), dtype=object).astype(str))})
    for _ in range(120):
        try:
            con = duckdb.connect(str(path), read_only=True)
            break
        except duckdb.IOException:
            time.sleep(2)
    else:
        raise RuntimeError(f"{path} sigue ocupado por otro proceso")
    try:
        con.register("_ids", ids)
        df = con.execute("SELECT token_id, ts, price, bucket_seconds FROM prices "
                         "WHERE token_id IN (SELECT token_id FROM _ids) ORDER BY token_id, ts").df()
    finally:
        con.close()
    if df.empty:
        return empty
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    return df


def attach_prices(dec: pd.DataFrame, cache_path: Path, store=None, t_col: str = "t") -> pd.DataFrame:
    """p_market, price_available_at and price_age_h at `t_col`: explorer store for the tokens it
    holds, our PriceCache for the rest. Rows without a fresh price get NaN."""
    dec = dec.reset_index(drop=True)
    price, age = np.full(len(dec), np.nan), np.full(len(dec), np.nan)
    avail = pd.Series(pd.NaT, index=dec.index, dtype="datetime64[ns, UTC]")
    q = dec[["token_id"]].assign(t=dec[t_col])

    def put(mask: np.ndarray, got: pd.DataFrame) -> None:
        price[mask] = got["price"].to_numpy(dtype=float)
        age[mask] = got["age_hours"].to_numpy(dtype=float)
        avail[mask] = pd.to_datetime(got["available_at"], utc=True).to_numpy()

    starts = []
    exp = dec["explorer_prices"].astype(bool).to_numpy()
    if exp.any() and store is not None:
        put(exp, history.prices_at(store, q[exp]))
        starts.append(history.tradable_points(store, dec.loc[exp, "token_id"].unique()))
    rest = ~exp
    if rest.any():
        pts = read_points(cache_path, dec.loc[rest, "token_id"])
        mk = dec.loc[rest, ["condition_id", "token_id", "closed_time"]].drop_duplicates("token_id")
        with FetchedHistory(pts, mk) as h:
            put(rest, h.prices_at(q[rest]))
            starts.append(history.tradable_points(h, dec.loc[rest, "token_id"].unique()))  # type: ignore[arg-type]
    out = dec.assign(p_market=price, price_available_at=avail, price_age_h=age)
    ts, moves = _point_starts(out, starts)
    return out.assign(price_ts=ts, price_moves=moves)


def _point_starts(dec: pd.DataFrame, starts: list[pd.DataFrame]) -> tuple[pd.Series, np.ndarray]:
    """`ts` of the history point each row priced from (the bucket start), and how many times the
    token's price had changed up to that point. Measured against Kalshi's book, a point's price is
    the price at its start, not at its end (diagnostic `sincronia`), so that is the information
    time of the market price. A price that never moved since the market opened is the opening
    quote of an untraded book, not a price anyone could trade at."""
    pts = [s[["token_id", "ts", "available_at", "price"]] for s in starts if len(s)]
    if not pts or dec.empty:
        return pd.Series(pd.NaT, index=dec.index, dtype="datetime64[ns, UTC]"), np.full(len(dec), np.nan)
    allp = pd.concat(pts, ignore_index=True).drop_duplicates(["token_id", "available_at"])
    allp = allp.sort_values(["token_id", "ts"])
    step = allp.groupby("token_id")["price"].diff()
    allp["moves"] = (step.notna() & (step.abs() > 1e-9)).groupby(allp["token_id"]).cumsum()
    key = dec[["token_id"]].assign(available_at=pd.to_datetime(dec["price_available_at"], utc=True))
    allp["available_at"] = pd.to_datetime(allp["available_at"], utc=True)
    got = key.merge(allp, on=["token_id", "available_at"], how="left")
    return (pd.Series(pd.to_datetime(got["ts"], utc=True).to_numpy(), index=dec.index),
            got["moves"].to_numpy(dtype=float))


def priced(pairs: pd.DataFrame, cache_path: Path, hours: dict[str, float] = HOURS) -> pd.DataFrame:
    """decisions() with market prices, opening the explorer snapshot only when needed."""
    dec = decisions(pairs, hours)
    store = None
    if len(dec) and dec["explorer_prices"].astype(bool).any():
        from pmidas.explorer.snapshot import open_for_reading

        store = open_for_reading()
    try:
        return attach_prices(dec, cache_path, store)
    finally:
        if store is not None:
            store.close()


def price_by_start(dec: pd.DataFrame, cache_path: Path, t_col: str) -> pd.DataFrame:
    """For diagnostics only: the price of the last history point whose bucket STARTED at or
    before `t_col` (the price as of that start), with `pm_ts`. Fresher than the tradable rule,
    which waits for the bucket's end; never used for a decision."""
    dec = dec.reset_index(drop=True)
    exp = dec["explorer_prices"].astype(bool).to_numpy()
    pts = []
    if exp.any():
        from pmidas.explorer.snapshot import open_for_reading

        store = open_for_reading()
        try:
            pts.append(history.tradable_points(store, dec.loc[exp, "token_id"].unique()))
        finally:
            store.close()
    if (~exp).any():
        raw = read_points(cache_path, dec.loc[~exp, "token_id"])
        mk = dec.loc[~exp, ["condition_id", "token_id", "closed_time"]].drop_duplicates("token_id")
        with FetchedHistory(raw, mk) as h:
            pts.append(history.tradable_points(h, dec.loc[~exp, "token_id"].unique()))  # type: ignore[arg-type]
    allp = pd.concat([p[["token_id", "ts", "price"]] for p in pts if len(p)], ignore_index=True)
    allp["ts"] = pd.to_datetime(allp["ts"], utc=True).astype("datetime64[ns, UTC]")
    q = dec[["token_id"]].assign(_t=pd.to_datetime(dec[t_col], utc=True).astype("datetime64[ns, UTC]"),
                                 _i=np.arange(len(dec)))
    got = pd.merge_asof(q.sort_values("_t"), allp.sort_values("ts").rename(columns={"ts": "pm_ts"}),
                        left_on="_t", right_on="pm_ts", by="token_id", direction="backward").sort_values("_i")
    return dec.assign(pm_price=got["price"].to_numpy(dtype=float), pm_ts=got["pm_ts"].to_numpy())


def window(df: pd.DataFrame, since: object, until: object) -> pd.DataFrame:
    t = pd.to_datetime(df["t"], utc=True)
    return df[(t >= pd.Timestamp(since)) & (t < pd.Timestamp(until))].reset_index(drop=True)


# ----------------------------------------------------------------------------------- Kalshi


def kalshi_mid(candles: Sequence[Sequence], as_of: pd.Timestamp) -> tuple[float, float, float]:
    """(mid, spread, age in hours) of the last hourly candle that ended at or before `as_of`;
    NaN mid when a side is empty, the spread is wider than KALSHI_MAX_SPREAD or the candle is
    older than KALSHI_MAX_AGE_H."""
    if not candles or pd.isna(as_of):
        return np.nan, np.nan, np.nan
    ts = np.fromiter((c[0] for c in candles), dtype=float, count=len(candles))
    i = int(np.searchsorted(ts, pd.Timestamp(as_of).timestamp(), side="right")) - 1
    if i < 0:
        return np.nan, np.nan, np.nan
    _, bid, ask = candles[i][:3]
    age = (pd.Timestamp(as_of).timestamp() - ts[i]) / 3600.0
    if bid is None or ask is None or not (0.0 < bid < ask < 1.0):
        return np.nan, np.nan, age
    spread = ask - bid
    if spread > KALSHI_MAX_SPREAD + 1e-9 or age > KALSHI_MAX_AGE_H:
        return np.nan, spread, age
    return (bid + ask) / 2.0, spread, age


def kalshi_pair_mid(c0: Sequence | None, c1: Sequence | None, as_of: pd.Timestamp) -> tuple[float, float]:
    """Probability that team 0 wins from both team markets: the mean of mid0 and 1 - mid1 when
    both books qualify, the one that does otherwise. Returns (p, widest spread used)."""
    m0, s0, _ = kalshi_mid(c0 or [], as_of)
    m1, s1, _ = kalshi_mid(c1 or [], as_of)
    vals = [v for v in (m0, 1.0 - m1 if np.isfinite(m1) else np.nan) if np.isfinite(v)]
    if not vals:
        return np.nan, np.nan
    spreads = [s for s, m in ((s0, m0), (s1, m1)) if np.isfinite(m)]
    return float(np.mean(vals)), float(max(spreads))


# ----------------------------------------------------------------------------------- de-vig


def devig2(q0: np.ndarray, q1: np.ndarray, method: str) -> np.ndarray:
    """Probability of side 0 from the implied probabilities of a two-way line (with margin).
    multiplicativo: q0 / (q0 + q1); potencia: q^k summing to 1; shin: Shin's insider model,
    which shades longshots most. NaN when a side is missing or the book is implausible."""
    q0, q1 = np.asarray(q0, dtype=float), np.asarray(q1, dtype=float)
    out = np.full(q0.shape, np.nan)
    book = q0 + q1
    ok = np.isfinite(book) & (q0 > 0) & (q1 > 0) & (book >= 0.98) & (book <= 1.25)
    for i in np.flatnonzero(ok):
        a, b = q0[i], q1[i]
        if method == "multiplicativo" or a + b <= 1.0:
            out[i] = a / (a + b)
        elif method == "potencia":
            k = brentq(lambda k: a ** k + b ** k - 1.0, 1.0, 50.0)
            out[i] = a ** k
        elif method == "shin":
            tot = a + b

            def probs(z: float) -> tuple[float, float]:
                f = lambda q: (np.sqrt(z * z + 4.0 * (1.0 - z) * q * q / tot) - z) / (2.0 * (1.0 - z))  # noqa: E731
                return f(a), f(b)

            z = brentq(lambda z: sum(probs(z)) - 1.0, 0.0, 0.5)
            pa, pb = probs(z)
            out[i] = pa / (pa + pb)
        else:
            raise ValueError(f"método desconocido: {method}")
    return out


def log_loss(p: np.ndarray, y: np.ndarray) -> np.ndarray:
    p = np.clip(np.asarray(p, dtype=float), 1e-6, 1 - 1e-6)
    y = np.asarray(y, dtype=float)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


# ------------------------------------------------------------------------------------ frame

EXTRAS = ("h", "league", "espn_id", "home0", "label0", "label1", "slug", "game_start_time", "price_available_at",
          "price_ts", "price_moves", "price_age_h", "event_id", "fee_type")


def to_frame(df: pd.DataFrame, oracle_name: str, extras: Sequence[str] = ()) -> pd.DataFrame:
    """FRAME_COLUMNS (+ extras) for rows with both a market price and an oracle probability."""
    ok = np.isfinite(df["p_market"].to_numpy(dtype=float)) & np.isfinite(df["p_oracle"].to_numpy(dtype=float))
    ok &= np.isfinite(df["payout"].to_numpy(dtype=float))
    out = df[ok].copy()
    out["oracle"] = oracle_name
    out["cluster"] = history.cluster_ids(out["event_id"], out["neg_risk_id"], out["condition_id"])
    out["p_oracle"] = out["p_oracle"].clip(0.0, 1.0)
    for c in ("as_of", "t", "start_time", "closed_time", "game_start_time", "price_available_at", "price_ts"):
        if c in out:
            out[c] = pd.to_datetime(out[c], utc=True)
    cols = list(FRAME_COLUMNS) + [c for c in (*EXTRAS, *extras) if c in out.columns and c not in FRAME_COLUMNS]
    return out[cols].sort_values(["h", "t", "condition_id"]).reset_index(drop=True)
