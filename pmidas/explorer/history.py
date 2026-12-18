"""Point-in-time prices from the explorer store, for lenses and backtests.

Every number a lens or a backtest uses must have been KNOWN at decision time. The store makes
that easy to get wrong, so the rules live here, once:

- A history point is a bucket: `ts` is its start and its price is known only at its end,
  `available_at = ts + effective width`. Old histories (before ~July 2026) arrive every 12 h
  even when labelled 10800 s, so the effective width is max(bucket_seconds, min(gap to the
  previous point of the token, 12 h)); the first point of a token uses the gap to the next
  point instead. A missing bucket only delays availability, never advances it. This is the
  single implementation (`tradable_points_sql`); the backtest engine uses it too.
- Settlement points (`bucket_seconds = 0`, price 0/1) are never tradable.
- Points at or after the market's `closed_time` are not tradable either (histories keep going
  for a day after the close, e.g. at 0.0005), nor those whose price is known only after it.
- A "price at t" is the last point with `available_at <= t`, and only if it is not older than
  a maximum age.
- Only outcome 0 ("Yes") histories are collected; the other side of a binary market is 1 - Yes.

Decision grids anchor on the scheduled `end_time` (known in advance) and keep a market only
while it is still open (`closed_time > t`). `closed_time - h` would be look-ahead: 82k markets
closed days early because the event happened.

Also here: event clustering (event_id and negRisk sets), so that one event counts once. What a
trade at these prices would have cost and earned lives in evaluation.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Mapping, Sequence

import numpy as np
import pandas as pd


if TYPE_CHECKING:
    from pmidas.explorer.store import ExplorerStore

__all__ = [
    "MAX_BUCKET_SECONDS", "StoreHistory", "cluster_ids", "epoch_seconds", "horizon_prices", "prices_at",
    "tradable_points", "tradable_points_sql", "universe",
]

MAX_BUCKET_SECONDS = 43_200  # widest bucket the API serves (12 h)


def tradable_points_sql(token_filter: str = "TRUE") -> str:
    """SQL returning (token_id, ts, available_at, price) for every tradable point of the tokens
    matching `token_filter` (a predicate on `p.token_id`, e.g. "p.token_id IN (SELECT ...)").

    Tradable: bucket_seconds > 0, and known while the market was open (ts before closed_time and
    available_at at or before it: a price learned after the close cannot be traded). available_at = ts +
    effective width, with width = max(bucket_seconds, min(gap to the previous point, 43200 s))
    and, for a token's first point, the gap to the next point instead of the previous one.
    Filter tokens here: a window over the whole prices table is needlessly slow.
    """
    return f"""
        WITH tp AS (
            SELECT p.token_id, p.ts, p.price, p.bucket_seconds, m.closed_time
            FROM prices p
            LEFT JOIN outcomes o ON o.token_id = p.token_id
            LEFT JOIN markets m ON m.condition_id = o.condition_id
            WHERE p.bucket_seconds > 0 AND (m.closed_time IS NULL OR p.ts < m.closed_time) AND ({token_filter})
        ),
        tw AS (
            SELECT token_id, ts, price, closed_time,
                   ts + to_seconds(CAST(greatest(bucket_seconds, least(coalesce(
                       epoch(ts) - epoch(lag(ts) OVER w),
                       epoch(lead(ts) OVER w) - epoch(ts),
                       bucket_seconds), {MAX_BUCKET_SECONDS})) AS BIGINT)) AS available_at
            FROM tp
            WINDOW w AS (PARTITION BY token_id ORDER BY ts)
        )
        SELECT token_id, ts, available_at, price FROM tw
        WHERE closed_time IS NULL OR available_at <= closed_time
    """


def tradable_points(store: ExplorerStore, token_ids: Sequence[str]) -> pd.DataFrame:
    """Bulk version of `tradable_points_sql` for a list of tokens: a DataFrame with token_id,
    ts, available_at (UTC) and price, sorted by token and available_at."""
    ids = pd.DataFrame({"token_id": pd.unique(pd.Series(list(token_ids), dtype=object).astype(str))})
    store.con.register("_tokens", ids)
    try:
        df = store.con.execute(
            f"SELECT * FROM ({tradable_points_sql('p.token_id IN (SELECT token_id FROM _tokens)')}) "
            "ORDER BY token_id, available_at"
        ).df()
    finally:
        store.con.unregister("_tokens")
    for c in ("ts", "available_at"):
        if len(df):
            df[c] = _utc(df[c])
    return df


def _utc(series: pd.Series) -> pd.Series:
    s = pd.to_datetime(series)
    return s.dt.tz_localize(UTC) if s.dt.tz is None else s.dt.tz_convert(UTC)


def prices_at(store: ExplorerStore, decisions: pd.DataFrame, *, max_age: timedelta = timedelta(days=1)) -> pd.DataFrame:
    """For each row (`token_id`, `t`) the last tradable price known at t.

    Returns `decisions` with `price`, `available_at`, `age_hours` and `price_ts` added (same row
    order). `price` is NaN when there is no earlier point or it is older than `max_age`. Prices
    are those of `token_id` itself: for the NO side of a collected YES token use 1 - price.

    `price_ts` is the point's `ts`, the start of its bucket. Measured against Kalshi's hourly
    book, a point's price is the market at that start, not at `available_at`: outside data
    compared with this price must be read at `price_ts`, never at t (docs/DATOS.md §7).
    """
    d = pd.DataFrame({"token_id": decisions["token_id"].astype(str).to_numpy()})
    d["t"] = _utc(pd.Series(list(decisions["t"]))).to_numpy()
    d["t"] = _utc(d["t"])
    d["_row"] = np.arange(len(d), dtype=np.int64)
    out = decisions.copy()
    if d.empty:
        out["price"], out["available_at"], out["age_hours"], out["price_ts"] = np.nan, pd.NaT, np.nan, pd.NaT
        return out
    store.con.register("_decisions", d)
    try:
        res = store.con.execute(f"""
            WITH pts AS ({tradable_points_sql("p.token_id IN (SELECT DISTINCT token_id FROM _decisions)")})
            SELECT d._row, pts.price, pts.available_at, pts.ts AS price_ts
            FROM _decisions d ASOF LEFT JOIN pts ON d.token_id = pts.token_id AND d.t >= pts.available_at
        """).df()
    finally:
        store.con.unregister("_decisions")
    res = res.sort_values("_row").reset_index(drop=True)
    avail = _utc(res["available_at"])
    age = ((d["t"] - avail) / pd.Timedelta(hours=1)).to_numpy(dtype=float)
    price = res["price"].to_numpy(dtype=float)
    stale = ~(age <= max_age.total_seconds() / 3600.0)
    out["price"] = np.where(stale, np.nan, price)
    out["available_at"] = avail.set_axis(out.index)
    out["age_hours"] = age
    out["price_ts"] = _utc(res["price_ts"]).set_axis(out.index)
    return out


# ----------------------------------------------------------------------------------- universe

UNIVERSE_COLS = (
    "condition_id", "token_id", "question", "category", "event_id", "neg_risk_id", "neg_risk", "start_time", "end_time",
    "closed_time", "volume_usd", "taker_rate", "fee_exponent", "fee_type", "payout_yes",
)


def universe(store: ExplorerStore, *, min_volume: float = 5_000.0, include_recurring: bool = False,
             with_prices_only: bool = True) -> str:
    """SQL for the markets a lens studies: resolved, binary, with a known Yes payout, a
    scheduled end and a close; by default non-recurring and with a collected history.

    Fees: `fee_type` NULL means the market charged nothing (2025), whatever the rate column
    says. Returns SQL (a subquery) so callers can join it without pulling it into Python.
    """
    del store  # kept in the signature so callers do not depend on the SQL being static
    return f"""
        SELECT m.condition_id, o.token_id, m.question, coalesce(m.category, 'other') AS category,
               m.event_id, m.neg_risk_id, coalesce(m.neg_risk, FALSE) AS neg_risk, m.start_time, m.end_time, m.closed_time, m.volume_usd,
               CASE WHEN m.fee_type IS NULL THEN 0.0 ELSE coalesce(m.taker_fee_rate, 0.0) END AS taker_rate,
               coalesce(m.fee_exponent, 1.0) AS fee_exponent, m.fee_type,
               coalesce(o.payout, CASE WHEN o.winner THEN 1.0 WHEN NOT o.winner THEN 0.0 END) AS payout_yes
        FROM markets m JOIN outcomes o ON o.condition_id = m.condition_id AND o.outcome_index = 0
        WHERE m.resolved AND m.n_outcomes = 2 AND m.end_time IS NOT NULL AND m.closed_time IS NOT NULL
          AND coalesce(m.volume_usd, 0) >= {float(min_volume)!r}
          AND coalesce(o.payout, CASE WHEN o.winner THEN 1.0 WHEN NOT o.winner THEN 0.0 END) BETWEEN 0 AND 1
          {"" if include_recurring else "AND m.recurring_kind IS NULL"}
          {"AND o.token_id IN (SELECT DISTINCT token_id FROM prices WHERE bucket_seconds > 0)" if with_prices_only else ""}
    """


def horizon_prices(store: ExplorerStore, horizons: Mapping[str, timedelta], *, max_age: timedelta = timedelta(days=1),
                   min_volume: float = 5_000.0, include_recurring: bool = False) -> pd.DataFrame:
    """One row per (market, horizon) at t = end_time - horizon, for markets still open at t.

    Columns: the universe columns plus `horizon`, `t`, `price` (Yes, NaN if none or stale),
    `available_at`, `age_hours`, `cluster` (int id of the event group). Rows without a fresh
    price are kept (price NaN) so callers can report coverage.
    """
    if not horizons:
        raise ValueError("hace falta al menos un horizonte")
    hz = pd.DataFrame({"horizon": list(horizons), "seconds": [int(h.total_seconds()) for h in horizons.values()]})
    store.con.register("_horizons", hz)
    try:
        df = store.con.execute(f"""
            WITH u AS ({universe(store, min_volume=min_volume, include_recurring=include_recurring)}),
            d AS (
                SELECT u.*, h.horizon, u.end_time - to_seconds(CAST(h.seconds AS BIGINT)) AS t
                FROM u CROSS JOIN _horizons h
            ),
            dd AS (SELECT * FROM d WHERE t < closed_time AND (start_time IS NULL OR start_time < t)),
            pts AS ({tradable_points_sql("p.token_id IN (SELECT token_id FROM u)")})
            SELECT dd.*, pts.price, pts.available_at
            FROM dd ASOF LEFT JOIN pts ON dd.token_id = pts.token_id AND dd.t >= pts.available_at
        """).df()
    finally:
        store.con.unregister("_horizons")
    if df.empty:
        cols = [*UNIVERSE_COLS, "horizon", "t", "price", "available_at", "age_hours", "cluster"]
        return pd.DataFrame(columns=cols)
    for c in ("start_time", "end_time", "closed_time", "t", "available_at"):
        df[c] = _utc(df[c])
    df["age_hours"] = (df["t"] - df["available_at"]) / pd.Timedelta(hours=1)
    df.loc[~(df["age_hours"] <= max_age.total_seconds() / 3600.0), "price"] = np.nan
    df["cluster"] = cluster_ids(df["event_id"], df["neg_risk_id"], df["condition_id"])
    order = {h: i for i, h in enumerate(horizons)}
    df["_h"] = df["horizon"].map(order)
    return df.sort_values(["_h", "t", "condition_id"]).drop(columns="_h").reset_index(drop=True)


# ------------------------------------------------------------------------------- clustering


def cluster_ids(event_id: Sequence[object], neg_risk_id: Sequence[object], condition_id: Sequence[object]) -> np.ndarray:
    """An integer per row: rows that share an event or a negRisk set get the same id.

    Outcomes of one event are not independent trials (one candidate wins, a game's lines move
    together), so statistics resample these groups, never single markets.
    """
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    ev = pd.Series(np.asarray(event_id, dtype=object))
    nr = pd.Series(np.asarray(neg_risk_id, dtype=object))
    cid = pd.Series(np.asarray(condition_id, dtype=object)).astype(str)
    n = len(cid)
    if n == 0:
        return np.zeros(0, dtype=np.int64)
    m_codes, _ = pd.factorize(cid)
    n_m = int(m_codes.max()) + 1
    rows, cols, offset = [], [], n_m
    for labels in (ev, nr):
        mask = labels.notna().to_numpy() & (labels.astype(str) != "").to_numpy()
        codes, uniq = pd.factorize(labels[mask].astype(str))
        rows.append(m_codes[mask])
        cols.append(codes + offset)
        offset += len(uniq)
    r, c = np.concatenate(rows), np.concatenate(cols)
    graph = coo_matrix((np.ones(len(r)), (r, c)), shape=(offset, offset))
    _, labels = connected_components(graph, directed=False)
    return labels[m_codes].astype(np.int64)


# ---------------------------------------------------------------------------------- time


def epoch_seconds(series: pd.Series) -> np.ndarray:
    """UTC datetimes -> float seconds since 1970, whatever the pandas resolution (ns or us)."""
    if len(series) == 0:
        return np.zeros(0)
    return ((_utc(series) - pd.Timestamp(0, tz=UTC)) / pd.Timedelta(seconds=1)).to_numpy(dtype=float)



# ------------------------------------------------------------------------------ backtests


class StoreHistory:
    """`pmidas.models.HistoryView` over the explorer store, with the same point-in-time rules.

    Caches one series per token: a backtest asks for the same tokens at every step.
    """

    def __init__(self, store: ExplorerStore) -> None:
        self._store = store
        self._cache: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    def _load(self, token_id: str) -> tuple[np.ndarray, np.ndarray]:
        """(available_at as int64 microseconds UTC, price), sorted by available_at."""
        cached = self._cache.get(token_id)
        if cached is not None:
            return cached
        con = self._store.con
        own = con.execute(f"SELECT epoch_us(available_at), price FROM ({tradable_points_sql('p.token_id = $tok')}) "
                          "ORDER BY available_at", {"tok": token_id}).fetchall()
        flip = False
        if not own:
            yes = con.execute(
                "SELECT y.token_id FROM outcomes o JOIN outcomes y ON y.condition_id = o.condition_id "
                "AND y.outcome_index = 0 JOIN markets m ON m.condition_id = o.condition_id "
                "WHERE o.token_id = ? AND o.outcome_index = 1 AND coalesce(m.n_outcomes, 2) = 2", [token_id]
            ).fetchall()
            if yes:
                own = con.execute(f"SELECT epoch_us(available_at), price FROM ({tradable_points_sql('p.token_id = $tok')}) "
                                  "ORDER BY available_at", {"tok": yes[0][0]}).fetchall()
                flip = True
        at = np.array([r[0] for r in own], dtype=np.int64)
        px = np.array([r[1] for r in own], dtype=float)
        if flip:
            px = 1.0 - px
        self._cache[token_id] = (at, px)
        return at, px

    def preload(self, token_ids: Sequence[str]) -> None:
        """Fill the cache for many tokens with one bulk query.

        Read-only snapshots carry no indexes, so each single-token load scans the prices table;
        a backtest should call this once with every token it may ask about.
        """
        want = [t for t in dict.fromkeys(map(str, token_ids)) if t not in self._cache]
        if not want:
            return
        ids = pd.DataFrame({"token_id": want})
        self._store.con.register("_want", ids)
        try:
            yes_of = dict(self._store.con.execute(
                "SELECT o.token_id, y.token_id FROM outcomes o JOIN outcomes y ON y.condition_id = o.condition_id "
                "AND y.outcome_index = 0 JOIN markets m ON m.condition_id = o.condition_id "
                "WHERE o.outcome_index = 1 AND coalesce(m.n_outcomes, 2) = 2 "
                "AND o.token_id IN (SELECT token_id FROM _want)").fetchall())
        finally:
            self._store.con.unregister("_want")
        pts = tradable_points(self._store, [*want, *yes_of.values()])
        epoch, us = pd.Timestamp(0, tz=UTC), pd.Timedelta(microseconds=1)
        series = {tok: (((g["available_at"] - epoch) // us).to_numpy(dtype=np.int64), g["price"].to_numpy(dtype=float))
                  for tok, g in pts.groupby("token_id", sort=False)}
        empty = (np.zeros(0), np.zeros(0))
        for tok in want:
            at, px = series.get(tok, empty)
            if not len(at) and tok in yes_of:
                at, px = series.get(yes_of[tok], empty)
                px = 1.0 - px
            self._cache[tok] = (np.asarray(at, dtype=np.int64), np.asarray(px, dtype=float))

    @staticmethod
    def _us(t: datetime) -> int:
        if t.tzinfo is None:
            raise ValueError("las fechas deben llevar zona horaria (UTC)")
        return int(round(t.timestamp() * 1_000_000))

    def prices(self, token_id: str, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        """(available_at, price) for each tradable point of token_id whose price became known
        within [start, end]; available_at = ts + effective width, where width =
        max(bucket_seconds, min(gap to the previous point, 43200 s)) and a token's first point
        uses the gap to the next one (old histories labelled 3 h are really 12 h apart);
        settlement points (bucket_seconds = 0) and points not known before closed_time excluded;
        for a NO token (outcome_index 1) the price is 1 - YES."""
        at, px = self._load(token_id)
        lo = np.searchsorted(at, self._us(start), side="left")
        hi = np.searchsorted(at, self._us(end), side="right")
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        return [(epoch + timedelta(microseconds=int(a)), float(p)) for a, p in zip(at[lo:hi], px[lo:hi])]

    def price_at(self, token_id: str, t: datetime, max_age: timedelta = timedelta(days=2)) -> float | None:
        """Last price known at t, or None when there is none or it is older than max_age."""
        at, px = self._load(token_id)
        now = self._us(t)
        i = int(np.searchsorted(at, now, side="right")) - 1
        if i < 0 or now - int(at[i]) > max_age.total_seconds() * 1_000_000:
            return None
        return float(px[i])
