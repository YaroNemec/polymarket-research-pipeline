"""Market prices for oracle backtests, with the explorer's one availability rule.

The explorer store holds 3 h histories of non-recurring markets only. Daily series such as
temperatures or crypto thresholds are recurring, so an oracle fetches their histories itself:
`PriceCache` downloads them once (public Data API, read only) into its own DuckDB file, and
`FetchedHistory` loads them into an in-memory database with the store's table layout, so that
`pmidas.explorer.history.prices_at` decides what was tradable at each decision time. One rule,
one implementation: nothing here re-implements it.

Never point PriceCache at data/explorer.duckdb: a collection may be writing it.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Iterable, Sequence

import duckdb
import pandas as pd

from pmidas.explorer import history
from pmidas.venue.data_api import BUCKET_3H, DataApiClient
from pmidas.venue.http import HttpClient, RateLimiter

__all__ = ["FetchedHistory", "PriceCache", "RESEARCH_SAFETY", "cached_points"]

log = logging.getLogger(__name__)

# Share of the documented limits an oracle backtest may use. The explorer's collection runs at
# 0.5 of /prices-history (200 per 10 s); three oracle jobs at 0.05 add 3 requests a second.
RESEARCH_SAFETY = 0.05

POINT_COLUMNS = ("token_id", "ts", "price", "bucket_seconds")


class FetchedHistory:
    """Price points and market close times in an in-memory DuckDB laid out like the store
    (tables prices, outcomes, markets), so history.prices_at applies unchanged."""

    def __init__(self, points: pd.DataFrame, markets: pd.DataFrame) -> None:
        """`points`: token_id, ts, price, bucket_seconds. `markets`: condition_id, token_id,
        closed_time (one row per token whose prices are given)."""
        self.con = duckdb.connect()
        pts = points.loc[:, list(POINT_COLUMNS)].copy()
        pts["ts"] = pd.to_datetime(pts["ts"], utc=True)
        mk = markets.loc[:, ["condition_id", "token_id", "closed_time"]].copy()
        mk["closed_time"] = pd.to_datetime(mk["closed_time"], utc=True)
        self.con.register("_pts", pts)
        self.con.register("_mk", mk)
        self.con.execute("CREATE TABLE prices AS SELECT token_id, ts, price, CAST(bucket_seconds AS INTEGER) "
                         "AS bucket_seconds FROM _pts")
        self.con.execute("CREATE TABLE outcomes AS SELECT DISTINCT token_id, condition_id FROM _mk")
        self.con.execute("CREATE TABLE markets AS SELECT condition_id, max(closed_time) AS closed_time "
                         "FROM _mk GROUP BY condition_id")
        self.con.unregister("_pts")
        self.con.unregister("_mk")

    def prices_at(self, decisions: pd.DataFrame, *, max_age: timedelta = timedelta(days=1)) -> pd.DataFrame:
        """history.prices_at on these prices: `decisions` needs token_id and t."""
        return history.prices_at(self, decisions, max_age=max_age)  # type: ignore[arg-type]

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> FetchedHistory:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class PriceCache:
    """Histories of tokens downloaded once into `path` (a DuckDB file of the oracle's own)."""

    def __init__(self, path: Path | str, *, bucket_seconds: int = BUCKET_3H) -> None:
        self.path = Path(path)
        if self.path.name == "explorer.duckdb":
            raise ValueError("la caché de un oráculo no puede ser la base del explorador")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.bucket_seconds = bucket_seconds
        self.con = duckdb.connect(str(self.path))
        self.con.execute("CREATE TABLE IF NOT EXISTS prices (token_id VARCHAR, ts TIMESTAMPTZ, price DOUBLE, "
                         "bucket_seconds INTEGER)")
        self.con.execute("CREATE TABLE IF NOT EXISTS fetched (token_id VARCHAR PRIMARY KEY, bucket_seconds INTEGER, "
                         "points INTEGER, fetched_at TIMESTAMPTZ DEFAULT now())")

    def missing(self, token_ids: Iterable[str]) -> list[str]:
        ids = pd.DataFrame({"token_id": pd.unique(pd.Series(list(token_ids), dtype=object).astype(str))})
        self.con.register("_ids", ids)
        try:
            rows = self.con.execute("SELECT token_id FROM _ids WHERE token_id NOT IN "
                                    "(SELECT token_id FROM fetched WHERE bucket_seconds = ?)",
                                    [self.bucket_seconds]).fetchall()
        finally:
            self.con.unregister("_ids")
        return [r[0] for r in rows]

    def fetch(self, token_ids: Sequence[str], *, client: DataApiClient | None = None,
              safety: float = RESEARCH_SAFETY, log_every: int = 100) -> int:
        """Download the tokens not cached yet. Returns how many were fetched. A token that
        fails is logged and left for the next run."""
        todo = self.missing(token_ids)
        if not todo:
            return 0
        own = client is None
        http = HttpClient(limiter=RateLimiter(safety=safety)) if own else None
        api = client or DataApiClient(http)  # type: ignore[arg-type]
        done = 0
        try:
            for i, token in enumerate(todo, 1):
                try:
                    pts = api.price_history(token, bucket_seconds=self.bucket_seconds)
                except Exception as exc:  # noqa: BLE001 - one bad token must not stop the rest
                    log.warning("Historia de %s no disponible: %s", token, exc)
                    continue
                if pts:
                    df = pd.DataFrame([(p.token_id, p.ts, p.price, p.bucket_seconds) for p in pts],
                                      columns=list(POINT_COLUMNS))
                    self.con.register("_new", df)
                    self.con.execute("INSERT INTO prices SELECT token_id, ts, price, bucket_seconds FROM _new")
                    self.con.unregister("_new")
                self.con.execute("INSERT OR REPLACE INTO fetched (token_id, bucket_seconds, points) VALUES (?, ?, ?)",
                                 [token, self.bucket_seconds, len(pts)])
                done += 1
                if i % log_every == 0:
                    log.info("Historias: %d/%d", i, len(todo))
        finally:
            if own and http is not None:
                http.close()
        return done

    def points(self, token_ids: Iterable[str]) -> pd.DataFrame:
        ids = pd.DataFrame({"token_id": pd.unique(pd.Series(list(token_ids), dtype=object).astype(str))})
        self.con.register("_ids", ids)
        try:
            df = self.con.execute("SELECT token_id, ts, price, bucket_seconds FROM prices "
                                  "WHERE token_id IN (SELECT token_id FROM _ids) ORDER BY token_id, ts").df()
        finally:
            self.con.unregister("_ids")
        if len(df):
            df["ts"] = pd.to_datetime(df["ts"], utc=True)
        return df

    def history(self, markets: pd.DataFrame) -> FetchedHistory:
        """A FetchedHistory for `markets` (condition_id, token_id, closed_time) from the cache."""
        return FetchedHistory(self.points(markets["token_id"]), markets)

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> PriceCache:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def cached_points(path: Path, token_ids: Iterable[str], *, wait_seconds: float = 300.0) -> pd.DataFrame:
    """Price points of these tokens from a PriceCache file, opened read only. A fetch job may
    hold the file for a while, so a busy file is retried every 5 s for up to `wait_seconds`."""
    import time

    empty = pd.DataFrame({"token_id": pd.Series(dtype=str), "ts": pd.Series(dtype="datetime64[ns, UTC]"),
                          "price": pd.Series(dtype=float), "bucket_seconds": pd.Series(dtype=int)})
    if not Path(path).exists():
        return empty
    ids = pd.DataFrame({"token_id": pd.unique(pd.Series(list(token_ids), dtype=str))})
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            con = duckdb.connect(str(path), read_only=True)
            break
        except duckdb.IOException:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{path} sigue ocupado por otro proceso") from None
            time.sleep(5)
    try:
        con.register("_ids", ids)
        df = con.execute("SELECT token_id, ts, price, bucket_seconds FROM prices "
                         "WHERE token_id IN (SELECT token_id FROM _ids) ORDER BY token_id, ts").df()
    finally:
        con.close()
    if len(df):
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
    return df if len(df) else empty
