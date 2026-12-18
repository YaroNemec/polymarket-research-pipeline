"""The forecast journal: every live or human forecast, written down before the outcome is known.

Backtests can leak the future in subtle ways (a revised archive, a model fitted on everything,
a forecaster who remembers what happened). A forecast recorded with the market price of that
moment, and scored only after the market resolves, cannot. So no oracle trades with real money
until its journal, not only its backtest, shows it beats the market after costs.

SQLite (stdlib) in WAL mode, because the trading runner may read while a forecasting job
writes. Rows are never updated: a new opinion is a new row, and scoring uses the opinions as
they were.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import pandas as pd

from pmidas.models import Forecast, Market
from pmidas.paths import STATE_DIR

__all__ = ["DEFAULT_PATH", "MODES", "MarketContext", "OracleJournal"]

DEFAULT_PATH = STATE_DIR / "oracle_journal.sqlite"
MODES = ("vivo", "humano")  # live oracle runs and the user's own judgments

SCHEMA = """
CREATE TABLE IF NOT EXISTS forecasts (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    oracle TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    condition_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    question TEXT,
    event_id TEXT,
    end_time TEXT,
    p REAL NOT NULL,
    sd REAL,
    as_of TEXT NOT NULL,
    valid_until TEXT,
    recorded_at TEXT NOT NULL,
    market_price REAL,
    market_source TEXT,
    fee_rate REAL,
    fee_exponent REAL,
    volume_usd REAL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS forecasts_token ON forecasts (token_id, as_of);
CREATE TABLE IF NOT EXISTS resolutions (
    token_id TEXT PRIMARY KEY,
    condition_id TEXT NOT NULL,
    payout REAL NOT NULL,
    closed_time TEXT,
    checked_at TEXT NOT NULL
);
"""


class MarketContext:
    """What the journal stores about a market next to a forecast (known when recording)."""

    __slots__ = ("market", "price", "source")

    def __init__(self, market: Market, price: float | None, source: str | None) -> None:
        self.market, self.price, self.source = market, price, source


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(UTC).isoformat()


def _dt(value: str | None) -> datetime | None:
    return None if not value else datetime.fromisoformat(value).astimezone(UTC)


def forecast_id(mode: str, f: Forecast) -> str:
    key = json.dumps([mode, f.oracle, f.version, f.token_id, _iso(f.as_of)])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


class OracleJournal:
    def __init__(self, path: Path | str = DEFAULT_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(self.path), timeout=30)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(SCHEMA)

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> OracleJournal:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------------------ writing

    def record(self, forecasts: Sequence[Forecast], context: Mapping[str, MarketContext], *, mode: str,
               recorded_at: datetime | None = None) -> int:
        """Store forecasts; `context` maps token_id to its market and price when recorded.
        Returns how many were new (the same opinion recorded twice is kept once)."""
        if mode not in MODES:
            raise ValueError(f"modo desconocido: {mode!r} (usa {', '.join(MODES)})")
        now = _iso(recorded_at or datetime.now(UTC))
        rows = []
        for f in forecasts:
            if not 0.0 <= f.p <= 1.0:
                raise ValueError(f"probabilidad fuera de [0, 1]: {f.p}")
            ctx = context.get(f.token_id)
            m = ctx.market if ctx else None
            rate, expo = (m.fees.taker_rate, m.fees.exponent) if m else (0.0, 1.0)  # as core.fees charges
            rows.append((
                forecast_id(mode, f), mode, f.oracle, f.version, f.condition_id, f.token_id,
                m.question if m else None, m.event_id if m else None, _iso(m.end_time) if m else None,
                float(f.p), f.sd, _iso(f.as_of), _iso(f.valid_until), now,
                ctx.price if ctx else None, ctx.source if ctx else None,
                rate, expo, m.volume_usd if m else None, f.note,
            ))
        before = self.con.total_changes
        self.con.executemany(f"INSERT OR IGNORE INTO forecasts VALUES ({', '.join('?' * 20)})", rows)
        self.con.commit()
        return self.con.total_changes - before

    def record_resolutions(self, markets: Iterable[Market], *, checked_at: datetime | None = None) -> int:
        """Payouts of resolved markets (Outcome.payout, else winner as 1/0). Unresolved are skipped."""
        now = _iso(checked_at or datetime.now(UTC))
        rows = []
        for m in markets:
            for o in m.outcomes:
                pay = o.payout if o.payout is not None else (None if o.winner is None else float(o.winner))
                if pay is not None:
                    rows.append((o.token_id, m.condition_id, float(pay), _iso(m.closed_time), now))
        self.con.executemany("INSERT OR REPLACE INTO resolutions VALUES (?, ?, ?, ?, ?)", rows)
        self.con.commit()
        return len(rows)

    # ------------------------------------------------------------------------------ reading

    def unresolved_conditions(self, now: datetime) -> list[str]:
        """Markets with forecasts, no recorded resolution and a scheduled end already past."""
        rows = self.con.execute(
            "SELECT DISTINCT condition_id FROM forecasts WHERE token_id NOT IN (SELECT token_id FROM resolutions) "
            "AND (end_time IS NULL OR end_time <= ?)", [_iso(now)]).fetchall()
        return [r[0] for r in rows]

    def fresh(self, now: datetime, oracles: Sequence[str], *, mode: str | None = None,
              default_ttl: timedelta = timedelta(hours=24)) -> tuple[Forecast, ...]:
        """The latest forecast per (oracle, token) that is still valid at `now` (any mode unless
        `mode` is given: the user's judgments are the oracle "humano")."""
        if not oracles:
            return ()
        marks = ", ".join("?" * len(oracles))
        rows = self.con.execute(f"""
            SELECT oracle, condition_id, token_id, p, as_of, valid_until, sd, version, note FROM (
                SELECT *, row_number() OVER (PARTITION BY oracle, token_id ORDER BY as_of DESC) AS k
                FROM forecasts WHERE (? IS NULL OR mode = ?) AND oracle IN ({marks}) AND as_of <= ?)
            WHERE k = 1""", [mode, mode, *oracles, _iso(now)]).fetchall()
        out = []
        for oracle, cid, tok, p, as_of, until, sd, version, note in rows:
            a, u = _dt(as_of), _dt(until)
            if (u is not None and u <= now) or (u is None and a is not None and now - a > default_ttl):
                continue
            out.append(Forecast(oracle=oracle, condition_id=cid, token_id=tok, p=float(p), as_of=a,  # type: ignore[arg-type]
                                valid_until=u, sd=sd, version=version or "", note=note or ""))
        return tuple(sorted(out, key=lambda f: (f.oracle, f.token_id)))

    def forecasts(self, *, mode: str | None = None, oracle: str | None = None) -> pd.DataFrame:
        sql, args = "SELECT * FROM forecasts WHERE 1=1", []
        if mode:
            sql, args = sql + " AND mode = ?", [*args, mode]
        if oracle:
            sql, args = sql + " AND oracle = ?", [*args, oracle]
        return pd.read_sql_query(sql + " ORDER BY as_of", self.con, params=args)

    def scored_frame(self, *, mode: str | None = None, oracle: str | None = None) -> pd.DataFrame:
        """Resolved forecasts that had a market price, as a scoring frame (oracles.base): the
        decision is the moment of recording and the price is the one recorded with it."""
        df = self.forecasts(mode=mode, oracle=oracle)
        res = pd.read_sql_query("SELECT token_id, payout, closed_time FROM resolutions", self.con)
        df = df.merge(res, on="token_id", how="inner")
        df = df[df["market_price"].notna()].copy()
        if df.empty:
            return df
        for c in ("as_of", "recorded_at", "end_time", "closed_time"):
            df[c] = pd.to_datetime(df[c], utc=True, format="ISO8601")
        df["t"] = df[["as_of", "recorded_at"]].max(axis=1)
        df["closed_time"] = df["closed_time"].fillna(df["end_time"])
        df = df[df["t"] < df["closed_time"]]
        return pd.DataFrame({
            "oracle": df["oracle"], "condition_id": df["condition_id"], "token_id": df["token_id"],
            "cluster": df["event_id"].fillna(df["condition_id"]), "question": df["question"].fillna(""),
            "as_of": df["as_of"], "t": df["t"], "p_oracle": df["p"], "p_market": df["market_price"],
            "payout": df["payout"], "fee_rate": df["fee_rate"].fillna(0.0), "fee_exponent": df["fee_exponent"].fillna(1.0),
            "start_time": df["t"] - pd.Timedelta(days=1), "closed_time": df["closed_time"],
            "volume_usd": df["volume_usd"].fillna(0.0), "mode": df["mode"], "note": df["note"],
        }).reset_index(drop=True)
