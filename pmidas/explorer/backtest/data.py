"""Bulk load of what one backtest needs: the markets open in a window and their price paths.

Why bulk: a backtest steps through thousands of simulated runs; asking the store for one token
at a time at every step would spend the whole run in DuckDB. Everything is loaded once into
numpy arrays and each step only does binary searches on the markets the leaf asked about.

Point-in-time rules come from `pmidas.explorer.history.tradable_points_sql` (the single
implementation shared with the lenses): a point's price is known at `available_at` (bucket
end, with the 12 h width of old histories), settlement points and points not known before
`closed_time` are dropped. Only the Yes token has a history; the No side is 1 - Yes.

What a leaf may see of a market is built here once, as `MarketRecord.open_view`: the market as
it looked while it traded. It has no `closed_time`, no winner or payout, no resolution status,
no liquidity, and `volume_usd` is the same placeholder for every market (the store only knows
the FINAL volume, which is look-ahead). The universe is the store's price universe: resolved,
binary, non-recurring markets whose final volume reached `min_volume` (the collector's choice);
that selection is a residual bias the engine cannot remove, and docs/BACKTEST.md says so.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Sequence

import numpy as np
import pandas as pd

from pmidas.explorer.history import cluster_ids, tradable_points_sql, universe
from pmidas.models import FeeSchedule, Market, Outcome

__all__ = ["HistoricalData", "MarketRecord", "PathHistory", "ClippedHistory", "load_data", "to_dt", "to_s"]

log = logging.getLogger(__name__)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
TOKEN_CHUNK = 20_000  # tokens per bulk query: bounds the memory of one DataFrame


def to_s(t: datetime) -> int:
    """Epoch seconds of an aware datetime (the engine's clock unit)."""
    if t.tzinfo is None:
        raise ValueError("las fechas deben llevar zona horaria (UTC)")
    return int((t - EPOCH).total_seconds())


def to_dt(s: int | float) -> datetime:
    return EPOCH + timedelta(seconds=int(s))


@dataclass(frozen=True, slots=True)
class MarketRecord:
    """One market of the backtest universe: its open view, its life span and its outcome."""

    idx: int
    condition_id: str
    yes_token: str
    no_token: str
    start: int  # epoch s: visible from here (start_time, or its first known price)
    close: int  # epoch s: closed_time; from here on it is not tradable
    end: int  # epoch s: scheduled end_time
    payout_yes: float  # 1, 0 or a split such as 0.5
    cluster: int  # event group (event_id and negRisk set) for statistics
    category: str
    question: str
    open_view: Market  # what a leaf may see while it trades: no look-ahead fields
    lo: int  # slice of the price arrays
    hi: int

    def payout(self, token_id: str) -> float:
        return self.payout_yes if token_id == self.yes_token else 1.0 - self.payout_yes


@dataclass
class HistoricalData:
    """Markets and Yes price paths of a window, ready for HistoricalMarketData."""

    markets: tuple[MarketRecord, ...]
    at: np.ndarray  # available_at, epoch s (int64), sorted inside each market slice
    ts: np.ndarray  # bucket start, epoch s (int64)
    px: np.ndarray  # Yes price
    start: datetime
    end: datetime
    snapshot_time: datetime | None = None
    min_volume: float = 5_000.0
    notes: list[str] = field(default_factory=list)  # Spanish: coverage and dropped markets
    by_cid: dict[str, MarketRecord] = field(init=False)
    by_token: dict[str, tuple[MarketRecord, bool]] = field(init=False)  # token -> (market, is_yes)

    def __post_init__(self) -> None:
        self.by_cid = {m.condition_id: m for m in self.markets}
        self.by_token = {}
        for m in self.markets:
            self.by_token[m.yes_token] = (m, True)
            self.by_token[m.no_token] = (m, False)

    # ------------------------------------------------------------------------ point lookups

    def last_known(self, token_id: str, now: int, max_age_s: float | None = None) -> tuple[float, int] | None:
        """(price, available_at) of the last tradable point known at `now`; None if none or stale."""
        hit = self.by_token.get(token_id)
        if hit is None:
            return None
        m, is_yes = hit
        at = self.at[m.lo:m.hi]
        i = int(np.searchsorted(at, now, side="right")) - 1
        if i < 0:
            return None
        if max_age_s is not None and now - int(at[i]) > max_age_s:
            return None
        p = float(self.px[m.lo + i])
        return (p if is_yes else 1.0 - p), int(at[i])

    def known_between(self, token_id: str, after: int, until: int, *, min_ts: int) -> np.ndarray:
        """Prices of `token_id` that became known in (after, until] from buckets starting at or
        after `min_ts`. Used for maker fills: only trading after the order existed counts."""
        hit = self.by_token.get(token_id)
        if hit is None:
            return np.empty(0)
        m, is_yes = hit
        at = self.at[m.lo:m.hi]
        lo = int(np.searchsorted(at, after, side="right"))
        hi = int(np.searchsorted(at, until, side="right"))
        if hi <= lo:
            return np.empty(0)
        ts = self.ts[m.lo + lo:m.lo + hi]
        p = self.px[m.lo + lo:m.lo + hi][ts >= min_ts]
        return p if is_yes else 1.0 - p


# --------------------------------------------------------------------------------- loading


def _fees(fee_type: object, taker: object, maker: object, exponent: object) -> FeeSchedule:
    """`fee_type` NULL means the market charged nothing (2025), whatever the rate columns say."""
    if _opt(fee_type) is None:
        return FeeSchedule()

    def f(x: object, default: float) -> float:
        x = _opt(x)
        return default if x is None else float(x)  # type: ignore[arg-type]

    return FeeSchedule(taker_rate=f(taker, 0.0), maker_rate=f(maker, 0.0), exponent=f(exponent, 1.0))


def _opt(x: object) -> object:
    """None for every flavour of missing that DuckDB -> pandas produces (None, NaN, NaT, NA)."""
    if x is None:
        return None
    try:
        if pd.isna(x):
            return None
    except (TypeError, ValueError):  # lists and arrays (tags) are never "missing" as a whole
        return x
    return x


def _ts(x: object) -> datetime | None:
    x = _opt(x)
    if x is None:
        return None
    t = pd.Timestamp(x)
    t = t.tz_localize(UTC) if t.tzinfo is None else t.tz_convert(UTC)
    return t.to_pydatetime()


def _market_rows(store, start: datetime, end: datetime, *, min_volume: float, include_recurring: bool) -> pd.DataFrame:
    sql = f"""
        WITH u AS ({universe(store, min_volume=min_volume, include_recurring=include_recurring)})
        SELECT u.*, m.slug, m.event_slug, m.tags, m.protocol_version, m.neg_risk, m.game_start_time,
               m.market_id, m.min_order_size, m.maker_fee_rate, m.series_slug, m.recurrence,
               oy.label AS yes_label, n.token_id AS no_token, n.label AS no_label
        FROM u
        JOIN markets m ON m.condition_id = u.condition_id
        JOIN outcomes oy ON oy.token_id = u.token_id
        JOIN outcomes n ON n.condition_id = u.condition_id AND n.outcome_index = 1
        WHERE u.closed_time > $start AND coalesce(u.start_time, u.end_time - INTERVAL 3650 DAY) < $end
        ORDER BY u.condition_id
    """
    return store.con.execute(sql, {"start": start, "end": end}).df()


def _points(store, tokens: Sequence[str]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(token code, ts s, available_at s, price) for every tradable point, via history's SQL."""
    codes, tss, ats, pxs = [], [], [], []
    for i in range(0, len(tokens), TOKEN_CHUNK):
        chunk = pd.DataFrame({"token_id": list(tokens[i:i + TOKEN_CHUNK]),
                              "code": np.arange(i, min(i + TOKEN_CHUNK, len(tokens)), dtype=np.int64)})
        store.con.register("_bt_tokens", chunk)
        try:
            res = store.con.execute(f"""
                SELECT t.code, epoch(tp.ts) AS ts, epoch(tp.available_at) AS at, tp.price
                FROM ({tradable_points_sql('p.token_id IN (SELECT token_id FROM _bt_tokens)')}) tp
                JOIN _bt_tokens t ON t.token_id = tp.token_id
            """).fetchnumpy()
        finally:
            store.con.unregister("_bt_tokens")
        codes.append(np.asarray(res["code"], dtype=np.int64))
        tss.append(np.asarray(res["ts"], dtype=np.float64).astype(np.int64))
        ats.append(np.asarray(res["at"], dtype=np.float64).astype(np.int64))
        pxs.append(np.asarray(res["price"], dtype=np.float64))
    if not codes:
        e = np.empty(0, dtype=np.int64)
        return e, e, e, np.empty(0)
    return np.concatenate(codes), np.concatenate(tss), np.concatenate(ats), np.concatenate(pxs)


def load_data(store, start: datetime, end: datetime, *, min_volume: float = 5_000.0,
              include_recurring: bool = False, assumed_volume_usd: float = 10_000.0,
              tick_size: float = 0.01) -> HistoricalData:
    """Markets that traded at some point in [start, end) and have a history, with their paths.

    `assumed_volume_usd` is what every open view reports as `volume_usd`: a constant, so a
    leaf's volume filter acts like the live universe filter without leaking the final volume.
    """
    if end <= start:
        raise ValueError("el final del periodo debe ser posterior al inicio")
    df = _market_rows(store, start, end, min_volume=min_volume, include_recurring=include_recurring)
    notes: list[str] = []
    tokens = df["token_id"].astype(str).tolist()
    code, ts, at, px = _points(store, tokens)
    order = np.lexsort((ts, at, code))
    code, ts, at, px = code[order], ts[order], at[order], px[order]
    bounds = np.searchsorted(code, np.arange(len(tokens) + 1), side="left")
    clusters = cluster_ids(df["event_id"], df["neg_risk_id"], df["condition_id"]) if len(df) else np.zeros(0, int)

    records: list[MarketRecord] = []
    keep_slices: list[tuple[int, int]] = []
    no_points = 0
    offset = 0
    for i, row in enumerate(df.itertuples(index=False)):
        lo, hi = int(bounds[i]), int(bounds[i + 1])
        if hi <= lo:
            no_points += 1
            continue
        start_t = _ts(row.start_time)
        close_t = _ts(row.closed_time)
        end_t = _ts(row.end_time)
        first = int(at[lo])
        start_s = to_s(start_t) if start_t else first
        fees = _fees(_opt(row.fee_type), row.taker_rate, row.maker_fee_rate, row.fee_exponent)
        tags = tuple(str(t) for t in row.tags) if _opt_list(row.tags) else ()
        view = Market(
            condition_id=str(row.condition_id), question=str(row.question or ""), slug=str(row.slug or row.condition_id),
            outcomes=(Outcome(str(row.token_id), str(row.yes_label or "Yes")),
                      Outcome(str(row.no_token), str(row.no_label or "No"))),
            event_id=_opt(row.event_id), event_slug=_opt(row.event_slug), category=str(row.category),  # type: ignore[arg-type]
            tags=tags, end_time=end_t, closed_time=None, active=True, closed=False, accepting_orders=True,
            neg_risk=bool(_opt(row.neg_risk) or False), protocol_version=int(_opt(row.protocol_version) or 1),
            tick_size=tick_size, min_order_size=float(_opt(row.min_order_size) or 5.0), fees=fees,
            volume_usd=assumed_volume_usd, liquidity_usd=None, market_id=_opt(row.market_id),  # type: ignore[arg-type]
            start_time=start_t, game_start_time=_ts(row.game_start_time), neg_risk_id=_opt(row.neg_risk_id),  # type: ignore[arg-type]
            series_slug=_opt(row.series_slug), recurrence=_opt(row.recurrence), resolution_status=None,  # type: ignore[arg-type]
            fee_type=_opt(row.fee_type), fee_rate=fees.taker_rate if _opt(row.fee_type) else None,  # type: ignore[arg-type]
            fee_exponent=fees.exponent if _opt(row.fee_type) else None,
        )
        n = hi - lo
        records.append(MarketRecord(
            idx=len(records), condition_id=view.condition_id, yes_token=str(row.token_id), no_token=str(row.no_token),
            start=start_s, close=to_s(close_t), end=to_s(end_t), payout_yes=float(row.payout_yes),  # type: ignore[arg-type]
            cluster=int(clusters[i]), category=str(row.category), question=view.question, open_view=view,
            lo=offset, hi=offset + n,
        ))
        keep_slices.append((lo, hi))
        offset += n
    idx = np.concatenate([np.arange(a, b) for a, b in keep_slices]) if keep_slices else np.empty(0, dtype=np.int64)
    if no_points:
        notes.append(f"{no_points} mercado(s) del universo sin ningún precio operable: quedan fuera")
    data = HistoricalData(tuple(records), at[idx], ts[idx], px[idx], start, end,
                          snapshot_time=getattr(store, "snapshot_time", None), min_volume=min_volume, notes=notes)
    log.info("Backtest: %d mercados con historia, %d puntos de precio", len(records), len(idx))
    return data


def _opt_list(x: object) -> bool:
    if x is None:
        return False
    try:
        return len(x) > 0  # type: ignore[arg-type]
    except TypeError:
        return False


# ---------------------------------------------------------------------------------- history


class PathHistory:
    """`models.HistoryView` over the loaded paths that never shows anything known after `now`.

    Same contract as history.StoreHistory (prices, price_at), so a leaf behaves the same with
    either; the clip at `now` is what makes it safe to hand to a leaf inside a backtest.
    """

    def __init__(self, data: HistoricalData, now: datetime) -> None:
        self._data, self._now = data, to_s(now)

    def prices(self, token_id: str, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        hit = self._data.by_token.get(token_id)
        if hit is None:
            return []
        m, is_yes = hit
        at = self._data.at[m.lo:m.hi]
        lo = int(np.searchsorted(at, to_s(start), side="left"))
        hi = int(np.searchsorted(at, min(to_s(end), self._now), side="right"))
        px = self._data.px[m.lo + lo:m.lo + hi]
        return [(to_dt(a), float(p if is_yes else 1.0 - p)) for a, p in zip(at[lo:hi], px)]

    def price_at(self, token_id: str, t: datetime, max_age: timedelta = timedelta(days=2)) -> float | None:
        hit = self._data.last_known(token_id, min(to_s(t), self._now), max_age.total_seconds())
        return None if hit is None else hit[0]


class ClippedHistory:
    """Wraps any HistoryView (e.g. history.StoreHistory) so nothing known after `now` shows."""

    def __init__(self, inner, now: datetime) -> None:
        self._inner, self._now = inner, now

    def prices(self, token_id: str, start: datetime, end: datetime):
        return [(a, p) for a, p in self._inner.prices(token_id, start, min(end, self._now)) if a <= self._now]

    def price_at(self, token_id: str, t: datetime, max_age: timedelta = timedelta(days=2)) -> float | None:
        return self._inner.price_at(token_id, min(t, self._now), max_age)
