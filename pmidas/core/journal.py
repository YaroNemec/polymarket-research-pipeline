"""What happened in every run, in `state/journal.sqlite` (stdlib sqlite3), plus `last_run.json`.

The journal is also the system's memory of which orders it placed: the reconciler compares it
with the account, and the runner uses it to tell its own open orders from manual ones.

Tables: runs, signals, targets, plan, orders (planned, with the risk verdict), results
(cancels and orders actually sent), portfolio (snapshots before and after).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from pmidas.core.executor import Execution
from pmidas.fsutil import write_json_atomic
from pmidas.models import LegPlan, PlannedOrder, Portfolio, RiskVerdict, Signal, Target

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, mode TEXT NOT NULL, started_utc TEXT NOT NULL, finished_utc TEXT,
    ok INTEGER, exit_code INTEGER, summary_json TEXT
);
CREATE TABLE IF NOT EXISTS signals (
    run_id TEXT, strategy TEXT, token_id TEXT, condition_id TEXT, fair_price REAL, confidence REAL,
    min_edge REAL, resolves_by TEXT, expires TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS targets (
    run_id TEXT, token_id TEXT, condition_id TEXT, shares REAL, max_buy_price REAL,
    min_sell_price REAL, strategy TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS plan (
    run_id TEXT, token_id TEXT, condition_id TEXT, action TEXT, reason TEXT, current_shares REAL,
    target_shares REAL, n_orders INTEGER, cancels_json TEXT, warning TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    run_id TEXT, seq INTEGER, token_id TEXT, condition_id TEXT, side TEXT, price REAL, shares REAL,
    post_only INTEGER, time_in_force TEXT, expires TEXT, strategy TEXT, reason TEXT,
    verdict TEXT, block_reason TEXT
);
CREATE TABLE IF NOT EXISTS results (
    run_id TEXT, kind TEXT, seq INTEGER, token_id TEXT, condition_id TEXT, side TEXT, price REAL,
    shares REAL, strategy TEXT, ok INTEGER, order_id TEXT, status TEXT, filled_shares REAL,
    avg_price REAL, error TEXT
);
CREATE TABLE IF NOT EXISTS portfolio (
    run_id TEXT, label TEXT, ts TEXT, cash_usd REAL, free_cash_usd REAL, equity_usd REAL,
    positions_json TEXT, open_orders_json TEXT
);
CREATE INDEX IF NOT EXISTS results_order_id ON results(order_id);
"""


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


def new_run_id(mode: str, now: datetime) -> str:
    return f"{now:%Y%m%dT%H%M%SZ}-{mode}-{uuid.uuid4().hex[:6]}"


class Journal:
    """Thin wrapper over one SQLite file. Each write commits: a crash loses at most one step."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(path)
        self._db.executescript(SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "Journal":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _many(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        with self._db:
            self._db.executemany(sql, list(rows))

    # ----------------------------------------------------------------------------- writes

    def start_run(self, run_id: str, mode: str, started: datetime) -> None:
        with self._db:
            self._db.execute("INSERT INTO runs (run_id, mode, started_utc) VALUES (?, ?, ?)",
                             (run_id, mode, _iso(started)))

    def finish_run(self, run_id: str, finished: datetime, ok: bool, exit_code: int, summary: Mapping) -> None:
        with self._db:
            self._db.execute(
                "UPDATE runs SET finished_utc = ?, ok = ?, exit_code = ?, summary_json = ? WHERE run_id = ?",
                (_iso(finished), int(ok), exit_code, json.dumps(summary, ensure_ascii=False, default=str), run_id),
            )

    def record_signals(self, run_id: str, signals: Sequence[Signal]) -> None:
        self._many("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?)", (
            (run_id, s.strategy, s.token_id, s.condition_id, s.fair_price, s.confidence, s.min_edge,
             _iso(s.resolves_by), _iso(s.expires), s.reason) for s in signals))

    def record_targets(self, run_id: str, targets: Sequence[Target]) -> None:
        self._many("INSERT INTO targets VALUES (?,?,?,?,?,?,?,?)", (
            (run_id, t.token_id, t.condition_id, t.shares, t.max_buy_price, t.min_sell_price, t.strategy,
             t.reason) for t in targets))

    def record_plan(self, run_id: str, legs: Sequence[LegPlan]) -> None:
        self._many("INSERT INTO plan VALUES (?,?,?,?,?,?,?,?,?,?)", (
            (run_id, lg.token_id, lg.condition_id, lg.action, lg.reason, lg.current_shares, lg.target_shares,
             len(lg.orders), json.dumps(list(lg.cancels)), lg.warning) for lg in legs))

    def record_verdict(self, run_id: str, verdict: RiskVerdict) -> None:
        rows: list[tuple] = []

        def row(seq: int, o: PlannedOrder, verdict_: str, why: str) -> tuple:
            return (run_id, seq, o.token_id, o.condition_id, o.side, o.price, o.shares, int(o.post_only),
                    o.time_in_force, _iso(o.expires), o.strategy, o.reason, verdict_, why)

        for i, o in enumerate(verdict.allowed):
            rows.append(row(i, o, "allowed", ""))
        for j, (o, why) in enumerate(verdict.blocked, start=len(verdict.allowed)):
            rows.append(row(j, o, "blocked", why))
        self._many("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def record_execution(self, run_id: str, ex: Execution) -> None:
        rows: list[tuple] = []
        for i, c in enumerate(ex.cancels):
            rows.append((run_id, "cancel", i, None, None, None, None, None, None, int(c.ok), c.order_id,
                         "canceled" if c.ok else "failed", None, None, c.error))
        for i, r in enumerate(ex.orders):
            o = r.order
            rows.append((run_id, "order", i, o.token_id, o.condition_id, o.side, o.price, o.shares,
                         o.strategy or "pmidas", int(r.ok), r.order_id, r.status, r.filled_shares,
                         r.avg_price, r.error))
        self._many("INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def record_portfolio(self, run_id: str, label: str, pf: Portfolio, equity_usd: float) -> None:
        positions = [{"token_id": p.token_id, "condition_id": p.condition_id, "shares": p.shares,
                      "avg_price": p.avg_price} for p in pf.positions.values()]
        orders = [{"order_id": o.order_id, "token_id": o.token_id, "side": o.side, "price": o.price,
                   "shares": o.shares, "strategy": o.strategy} for o in pf.open_orders]
        with self._db:
            self._db.execute("INSERT INTO portfolio VALUES (?,?,?,?,?,?,?,?)", (
                run_id, label, _iso(pf.timestamp), pf.cash_usd, pf.free_cash_usd, equity_usd,
                json.dumps(positions), json.dumps(orders)))

    # ------------------------------------------------------------------------------ reads

    @staticmethod
    def _mode_filter(modes: Sequence[str] | None) -> tuple[str, tuple]:
        if modes is None:
            return "", ()
        return (" AND r.run_id IN (SELECT run_id FROM runs WHERE mode IN (%s))" % ",".join("?" * len(modes)),
                tuple(modes))

    def known_orders(self, modes: Sequence[str] | None = None) -> dict[str, str]:
        """order_id -> strategy, for every order a run (of `modes`, None = any) placed successfully."""
        extra, args = self._mode_filter(modes)
        cur = self._db.execute(
            "SELECT r.order_id, r.strategy FROM results r WHERE r.kind = 'order' AND r.ok = 1 "
            "AND r.order_id IS NOT NULL" + extra, args)
        return {oid: strat or "pmidas" for oid, strat in cur.fetchall()}

    def traded_tokens(self, modes: Sequence[str] | None = None) -> set[str]:
        extra, args = self._mode_filter(modes)
        cur = self._db.execute(
            "SELECT DISTINCT r.token_id FROM results r WHERE r.kind = 'order' AND r.ok = 1" + extra, args)
        return {t for (t,) in cur.fetchall() if t}

    def last_runs(self, n: int = 10) -> list[dict[str, Any]]:
        cur = self._db.execute(
            "SELECT run_id, mode, started_utc, finished_utc, ok, exit_code FROM runs "
            "ORDER BY started_utc DESC, rowid DESC LIMIT ?", (n,))
        cols = ("run_id", "mode", "started_utc", "finished_utc", "ok", "exit_code")
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def count(self, table: str, run_id: str) -> int:
        if table not in ("signals", "targets", "plan", "orders", "results", "portfolio"):
            raise ValueError(table)
        return self._db.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,)).fetchone()[0]


def write_last_run(path: Path, report: Mapping[str, Any]) -> None:
    """Atomic: a crash halfway never leaves a broken JSON the monitoring would read as valid."""
    write_json_atomic(path, dict(report))
