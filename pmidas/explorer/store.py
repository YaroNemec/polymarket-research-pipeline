"""Explorer store: one DuckDB file (data/explorer.duckdb) with the public data we collect.

Design
- Every write is an idempotent upsert keyed by the table's natural primary key, so a collector
  can be re-run or resumed at any point without duplicating rows.
- Bulk writes go through Arrow tables (fast); one connection, one writer process at a time.
- Timestamps are TIMESTAMPTZ in UTC (the session time zone is pinned to UTC).
- `collect_runs` remembers each unit of work (a month of markets, a board, a wallet) with its
  status and last cursor: that is what makes collection resumable.
- `price_fetches` remembers which token histories were already downloaded.
- While a collector writes, readers use a periodic read-only copy (see snapshot.py).

The schema is documented for humans in docs/DATOS.md; keep both in sync.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import duckdb
import pyarrow as pa

from pmidas.explorer.schema import DDL, MIGRATIONS, SCHEMA_VERSION, TABLES
from pmidas.models import EventInfo, LeaderboardEntry, Market, PnlPoint, PricePoint, TradeRecord, WalletPosition
from pmidas.paths import DATA_DIR

__all__ = ["DEFAULT_DB", "ExplorerStore", "PriceTask", "RunState", "SCHEMA_VERSION", "TABLES"]

DEFAULT_DB = DATA_DIR / "explorer.duckdb"


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class RunState:
    kind: str
    unit: str
    status: str  # running | done | error
    cursor: str | None
    rows: int
    pages: int
    params: str | None
    finished_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PriceTask:
    token_id: str
    condition_id: str
    category: str | None
    volume_usd: float


class ExplorerStore:
    """Thin, typed wrapper over the DuckDB file. Not thread-safe: write from one thread."""

    def __init__(self, path: Path | str = DEFAULT_DB, read_only: bool = False) -> None:
        self.path = Path(path) if str(path) != ":memory:" else path
        if isinstance(self.path, Path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # Called after every successful upsert; the collector hangs its snapshot timer here.
        self.after_write: Callable[[], None] | None = None
        # Set by snapshot.open_for_reading when this is a snapshot: the time it was taken.
        self.snapshot_time: datetime | None = None
        self.con = duckdb.connect(str(path), read_only=read_only)
        self.con.execute("SET TimeZone = 'UTC'")
        if not read_only:
            self.con.execute(DDL)
            for col, typ in MIGRATIONS:  # columns added after a store was first created
                self.con.execute(f"ALTER TABLE {col.split('.')[0]} ADD COLUMN IF NOT EXISTS {col.split('.')[1]} {typ}")
            # Rows written before FeeSchedule had an exponent hold the linear rate matched at
            # p = 0.5 (rate * 0.25 for exponent 2). Restore the published rate: idempotent.
            self.con.execute(
                "UPDATE markets SET taker_fee_rate = fee_rate WHERE fee_exponent IS NOT NULL "
                "AND fee_exponent <> 1 AND fee_rate IS NOT NULL AND taker_fee_rate IS DISTINCT FROM fee_rate"
            )
            self.con.execute("INSERT OR REPLACE INTO schema_info VALUES ('schema_version', ?)", [SCHEMA_VERSION])

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> ExplorerStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ----------------------------------------------------------------------------- generic

    def upsert(self, table: str, columns: Sequence[str], rows: Iterable[Sequence[Any]], key: Sequence[int]) -> int:
        """INSERT OR REPLACE a batch into any table with a primary key (the typed upsert_* methods
        and extension tables such as the sample's use it). Rows sharing a key keep the last one (DuckDB rejects
        duplicate keys inside one statement)."""
        dedup: dict[tuple[Any, ...], Sequence[Any]] = {}
        for r in rows:
            dedup[tuple(r[i] for i in key)] = r
        if not dedup:
            return 0
        cols = list(zip(*dedup.values()))
        arrow = pa.table({c: list(v) for c, v in zip(columns, cols)})
        self.con.register("_batch", arrow)
        try:
            self.con.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) SELECT * FROM _batch")
        finally:
            self.con.unregister("_batch")
        if self.after_write is not None:
            self.after_write()
        return len(dedup)

    def count(self, table: str) -> int:
        return int(self.con.execute(f"SELECT count(*) FROM {table}").fetchall()[0][0])  # fetchall: DuckDB 2 keeps a half-read result open

    def query(self, sql: str, params: Sequence[Any] | None = None) -> list[tuple[Any, ...]]:
        return self.con.execute(sql, params or []).fetchall()

    # ----------------------------------------------------------------------------- markets

    MARKET_COLS = (
        "condition_id", "market_id", "question", "slug", "event_id", "event_slug", "category", "tags",
        "protocol_version", "neg_risk", "neg_risk_id", "active", "closed", "accepting_orders", "resolved",
        "resolution_status", "winner_index", "start_time", "end_time", "closed_time", "game_start_time",
        "volume_usd", "liquidity_usd", "tick_size", "min_order_size", "taker_fee_rate", "maker_fee_rate",
        "fee_type", "fee_rate", "fee_exponent", "n_outcomes", "series_slug", "recurrence", "recurring_kind",
        "updated_at",
    )
    OUTCOME_COLS = ("token_id", "condition_id", "outcome_index", "label", "last_price", "winner", "payout")
    EVENT_COLS = (
        "event_id", "slug", "title", "category", "tags", "neg_risk", "neg_risk_augmented", "series_slug",
        "recurrence", "start_time", "end_time", "closed_time", "closed", "volume_usd", "updated_at",
    )

    def upsert_markets(self, markets: Sequence[Market], recurring: dict[str, str | None] | None = None) -> int:
        """Markets and their outcomes. `recurring` maps condition_id -> recurring kind label."""
        now = _now()
        recurring = recurring or {}
        mrows, orows = [], []
        for m in markets:
            winners = [i for i, o in enumerate(m.outcomes) if o.winner]
            mrows.append((
                m.condition_id, m.market_id, m.question, m.slug, m.event_id, m.event_slug, m.category,
                list(m.tags), m.protocol_version, m.neg_risk, m.neg_risk_id, m.active, m.closed,
                m.accepting_orders, m.resolved, m.resolution_status, winners[0] if len(winners) == 1 else None,
                m.start_time, m.end_time, m.closed_time, m.game_start_time, m.volume_usd, m.liquidity_usd,
                m.tick_size, m.min_order_size, m.fees.taker_rate, m.fees.maker_rate,
                m.fee_type, m.fee_rate, m.fee_exponent, len(m.outcomes),
                m.series_slug, m.recurrence, recurring.get(m.condition_id), now,
            ))
            for i, o in enumerate(m.outcomes):
                payout = o.payout if o.payout is not None else (None if o.winner is None else float(o.winner))
                orows.append((o.token_id, m.condition_id, i, o.label, o.price, o.winner, payout))
        n = self.upsert("markets", self.MARKET_COLS, mrows, key=(0,))
        self.upsert("outcomes", self.OUTCOME_COLS, orows, key=(0,))
        return n

    def upsert_events(self, events: Sequence[EventInfo]) -> int:
        now = _now()
        rows = [
            (e.event_id, e.slug, e.title, e.category, list(e.tags), e.neg_risk, e.neg_risk_augmented,
             e.series_slug, e.recurrence, e.start_time, e.end_time, e.closed_time, e.closed, e.volume_usd, now)
            for e in events if e.event_id
        ]
        return self.upsert("events", self.EVENT_COLS, rows, key=(0,))

    # ------------------------------------------------------------------------------ prices

    def upsert_prices(self, points: Sequence[PricePoint]) -> int:
        rows = [(p.token_id, p.ts, p.price, p.bucket_seconds) for p in points]
        return self.upsert("prices", ("token_id", "ts", "price", "bucket_seconds"), rows, key=(0, 1, 3))

    def mark_price_fetch(
        self, token_id: str, condition_id: str, bucket: int, points: Sequence[PricePoint], error: str = ""
    ) -> None:
        first = min((p.ts for p in points), default=None)
        last = max((p.ts for p in points), default=None)
        status = "error" if error else ("ok" if points else "empty")
        self.upsert(
            "price_fetches",
            ("token_id", "bucket_requested", "condition_id", "n_points", "first_ts", "last_ts", "status", "error",
             "fetched_at"),
            [(token_id, bucket, condition_id, len(points), first, last, status, error or None, _now())],
            key=(0, 1),
        )

    def price_tasks(
        self,
        *,
        bucket: int,
        min_volume: float,
        closed_since: datetime,
        include_recurring: bool = False,
        limit: int | None = None,
        retry_errors: bool = True,
        order: str = "random",
    ) -> list[PriceTask]:
        """Resolved binary markets still missing their history, one token each (outcome 0).

        Ordered round-robin across categories, so an interrupted run still covers every
        category. Inside each category `order="random"` (a fixed pseudo-random order) keeps a
        half-done collection a fair sample for the lenses; `order="volume"` takes the largest
        markets first, which over-represents the most efficient ones until the end."""
        if order not in ("random", "volume"):
            raise ValueError(f"unknown price task order {order!r}")
        within = "hash(o.token_id)" if order == "random" else "m.volume_usd DESC"
        done_status = "('ok','empty')" if retry_errors else "('ok','empty','error')"
        sql = f"""
            WITH cand AS (
                SELECT o.token_id, m.condition_id, coalesce(m.category, 'other') AS category, m.volume_usd,
                       row_number() OVER (PARTITION BY coalesce(m.category, 'other') ORDER BY {within}) AS rk
                FROM markets m JOIN outcomes o ON o.condition_id = m.condition_id AND o.outcome_index = 0
                WHERE m.resolved AND m.n_outcomes = 2 AND m.volume_usd >= ?
                  AND coalesce(m.closed_time, m.end_time) >= ?
                  {"" if include_recurring else "AND m.recurring_kind IS NULL"}
                  AND NOT EXISTS (SELECT 1 FROM price_fetches f WHERE f.token_id = o.token_id
                                  AND f.bucket_requested = ? AND f.status IN {done_status})
            )
            SELECT token_id, condition_id, category, volume_usd FROM cand ORDER BY rk, category
            {"LIMIT " + str(int(limit)) if limit else ""}
        """
        rows = self.query(sql, [min_volume, closed_since, bucket])
        return [PriceTask(r[0], r[1], r[2], float(r[3] or 0.0)) for r in rows]

    # --------------------------------------------------------------------- boards, wallets

    def upsert_leaderboard(self, entries: Sequence[LeaderboardEntry], snapshot: date) -> int:
        now = _now()
        rows = [
            (snapshot, e.time_period, e.category, e.sort_by, e.wallet, e.rank, e.user_name, e.pnl_usd,
             e.volume_shares, e.verified, now)
            for e in entries
        ]
        cols = ("snapshot_date", "time_period", "category", "sort_by", "wallet", "rank", "user_name", "pnl_usd",
                "volume_shares", "verified", "collected_at")
        return self.upsert("leaderboard", cols, rows, key=(0, 1, 2, 3, 4))

    def top_wallets(self, n: int, time_period: str = "all", category: str = "overall") -> list[str]:
        rows = self.query(
            """SELECT wallet FROM leaderboard
               WHERE time_period = ? AND category = ? AND sort_by = 'PNL'
                 AND snapshot_date = (SELECT max(snapshot_date) FROM leaderboard
                                      WHERE time_period = ? AND category = ? AND sort_by = 'PNL')
               ORDER BY rank, pnl_usd DESC LIMIT ?""",
            [time_period, category, time_period, category, n],
        )
        return [r[0] for r in rows]

    def upsert_wallet_pnl(self, points: Sequence[PnlPoint]) -> int:
        rows = [
            (p.wallet, p.ts, p.realized_pnl, p.unrealized_pnl, p.position_pnl, p.economic_pnl, p.fees,
             p.volume_shares, p.volume_usd, p.trade_count, p.deposits, p.withdrawals)
            for p in points
        ]
        cols = ("wallet", "ts", "realized_pnl", "unrealized_pnl", "position_pnl", "economic_pnl", "fees",
                "volume_shares", "volume_usd", "trade_count", "deposits", "withdrawals")
        return self.upsert("wallet_pnl", cols, rows, key=(0, 1))

    def upsert_positions(self, positions: Sequence[WalletPosition]) -> int:
        now = _now()
        rows = [
            (p.wallet, p.token_id, p.status, p.condition_id, p.outcome, p.outcome_index, p.avg_price,
             p.total_shares, p.current_shares, p.current_price, p.realized_pnl, p.unrealized_pnl, p.total_pnl,
             p.first_entry, p.last_event, p.title, p.slug, p.event_id, p.end_date, p.neg_risk, now)
            for p in positions if p.wallet and p.token_id
        ]
        cols = ("wallet", "token_id", "status", "condition_id", "outcome", "outcome_index", "avg_price",
                "total_shares", "current_shares", "current_price", "realized_pnl", "unrealized_pnl", "total_pnl",
                "first_entry", "last_event", "title", "slug", "event_id", "end_date", "neg_risk", "collected_at")
        return self.upsert("wallet_positions", cols, rows, key=(0, 1, 2))

    def upsert_trades(self, trades: Sequence[TradeRecord]) -> int:
        now = _now()
        rows = []
        for t in trades:
            key = f"{t.tx_hash}|{t.wallet}|{t.token_id}|{t.side}|{t.price:.6f}|{t.shares:.6f}|{int(t.ts.timestamp())}"
            rows.append((key, t.tx_hash, t.wallet, t.token_id, t.condition_id, t.side, t.price, t.shares, t.ts,
                         t.outcome, t.outcome_index, now))
        cols = ("trade_key", "tx_hash", "wallet", "token_id", "condition_id", "side", "price", "shares", "ts",
                "outcome", "outcome_index", "collected_at")
        return self.upsert("trades", cols, rows, key=(0,))

    # ------------------------------------------------------------------------ collect_runs

    def run_state(self, kind: str, unit: str) -> RunState | None:
        r = self.query(
            "SELECT kind, unit, status, cursor, rows, pages, params, finished_at FROM collect_runs "
            "WHERE kind = ? AND unit = ?",
            [kind, unit],
        )
        if not r:
            return None
        k, u, s, c, rows, pages, params, fin = r[0]
        return RunState(k, u, s, c, int(rows or 0), int(pages or 0), params, fin)

    def runs(self, kind: str) -> list[RunState]:
        rows = self.query(
            "SELECT kind, unit, status, cursor, rows, pages, params FROM collect_runs WHERE kind = ? ORDER BY unit",
            [kind],
        )
        return [RunState(k, u, s, c, int(n or 0), int(p or 0), pa_) for k, u, s, c, n, p, pa_ in rows]

    def save_run(
        self,
        kind: str,
        unit: str,
        status: str,
        *,
        cursor: str | None = None,
        rows: int = 0,
        pages: int = 0,
        params: dict[str, Any] | None = None,
        error: str = "",
    ) -> None:
        prev = self.query("SELECT started_at FROM collect_runs WHERE kind = ? AND unit = ?", [kind, unit])
        now = _now()
        started = prev[0][0] if prev and prev[0][0] else now
        self.con.execute(
            "INSERT OR REPLACE INTO collect_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [kind, unit, status, cursor, rows, pages, json.dumps(params or {}, sort_keys=True, default=str),
             error or None, started, now, now if status == "done" else None],
        )
