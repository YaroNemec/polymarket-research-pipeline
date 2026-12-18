"""A random CONTROL sample of wallets, drawn without looking at their PnL.

Why: the leaderboard only shows today's winners, so any "how many win consistently" read off
it is survivorship. This module draws wallets the way a survey would, and records what is
needed to weight them back to the population of active wallets:

1. Frame: resolved, non-recurring markets whose closing time falls in [since, until), taken
   from the main store's read-only copy. Strata = category x closing month. Each stratum gets
   n_s ~ sqrt(N_s) markets (at least `min_per_stratum`), drawn at random: f_s = n_s / N_s.
2. Per sampled market: every holder (positions CLOSED + OPEN, which also lists redeemable
   winners) plus the newest `max_trade_pages` pages of its trade feed (maker and taker rows).
   Positions alone miss ~25% of traders; the trade feed alone misses early traders of large
   markets; the union misses little. The distinct wallets form the pool.
3. Draw: a seeded random order over the whole pool. Wallets are collected in that order, so
   any prefix (the ~200-wallet pilot, or wherever a run is cut) is a uniform random draw.
4. Per drawn wallet: daily PnL series, closed positions (newest first, capped), open and
   redeemable positions, and the newest trades both with and without maker rows (maker share).

A wallet's chance to enter the pool grows with how many frame markets it traded, so the pool
over-represents active traders. The lenses undo that with inclusion weights computed from
each wallet's own positions: pi = 1 - prod_s (1 - f_s) ** k_s (see lenses/consistency.py).

Everything goes to its own store (data/explorer_sample.duckdb), never to the main one, plus
a read-only copy for lenses while it runs. Resumable: re-run the same command.

    pmidas explore sample recolectar --wallets 200
    pmidas explore sample estado
"""

from __future__ import annotations

import logging
import math
import os
import random
import time
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from pmidas.explorer.jobs import Deadline, _utc, run_parallel
from pmidas.explorer.progress import Progress
from pmidas.explorer.snapshot import open_for_reading, snapshot_path
from pmidas.explorer.store import TABLES, ExplorerStore
from pmidas.models import PnlPoint, TradeRecord, WalletPosition
from pmidas.paths import DATA_DIR
from pmidas.venue.data_api import DataApiClient
from pmidas.venue.http import ApiError

log = logging.getLogger("pmidas.explorer.sample")

SAMPLE_DB = DATA_DIR / "explorer_sample.duckdb"
SAMPLE_TABLES = ("sample_frame", "sample_markets", "sample_pool", "sample_wallets", "sample_meta")
SAMPLE_DDL = """
CREATE TABLE IF NOT EXISTS sample_meta (key VARCHAR PRIMARY KEY, value VARCHAR);
CREATE TABLE IF NOT EXISTS sample_frame (
    stratum VARCHAR PRIMARY KEY, category VARCHAR, month VARCHAR, frame_size INTEGER, sampled INTEGER, f DOUBLE);
CREATE TABLE IF NOT EXISTS sample_markets (
    condition_id VARCHAR PRIMARY KEY, stratum VARCHAR, event_id VARCHAR, volume_usd DOUBLE, status VARCHAR,
    trade_rows INTEGER, trades_truncated BOOLEAN, position_rows INTEGER, n_wallets INTEGER, error VARCHAR);
CREATE TABLE IF NOT EXISTS sample_pool (
    wallet VARCHAR, condition_id VARCHAR, trade_rows INTEGER, trade_usd DOUBLE, in_positions BOOLEAN,
    PRIMARY KEY (wallet, condition_id));
CREATE TABLE IF NOT EXISTS sample_wallets (
    wallet VARCHAR PRIMARY KEY, draw_order INTEGER, status VARCHAR, pnl_points INTEGER, closed_n INTEGER,
    closed_truncated BOOLEAN, oldest_closed TIMESTAMPTZ, open_n INTEGER, trades_n INTEGER,
    trades_oldest TIMESTAMPTZ, taker_n INTEGER, taker_oldest TIMESTAMPTZ, collected_at TIMESTAMPTZ, error VARCHAR);
"""
_ZERO = "0x0000000000000000000000000000000000000000"


# ---------------------------------------------------------------------------- design (pure)


def allocate(sizes: dict[str, int], total: int, min_per: int = 2) -> dict[str, int]:
    """Markets per stratum: proportional to sqrt(N_s), at least `min_per`, never above N_s.

    sqrt allocation keeps small categories (weather, economics) in the sample without letting
    sports, three quarters of all markets, take nearly every draw."""
    roots = {s: math.sqrt(n) for s, n in sizes.items() if n > 0}
    norm = sum(roots.values()) or 1.0
    return {s: min(sizes[s], max(min_per, round(total * r / norm))) for s, r in roots.items()}


def pick_markets(frame: Sequence[tuple[str, str, str | None, float]], total: int, seed: int,
                 min_per: int = 2) -> tuple[dict[str, tuple[int, int]], list[tuple[str, str, str | None, float]]]:
    """Stratified random draw. frame rows: (condition_id, stratum, event_id, volume_usd).
    Returns ({stratum: (N_s, n_s)}, sampled rows)."""
    by: dict[str, list[tuple[str, str, str | None, float]]] = {}
    for row in sorted(frame):  # sorted: the draw depends on the seed only, not on query order
        by.setdefault(row[1], []).append(row)
    alloc = allocate({s: len(v) for s, v in by.items()}, total, min_per)
    rng = random.Random(seed)
    picked: list[tuple[str, str, str | None, float]] = []
    for s in sorted(alloc):
        picked.extend(rng.sample(by[s], alloc[s]))
    return {s: (len(by[s]), alloc[s]) for s in alloc}, picked


def draw_order(pool: Sequence[str], seed: int) -> list[str]:
    """A seeded random permutation of the pool: any prefix is a uniform random draw."""
    out = sorted(set(pool))
    random.Random(seed + 1).shuffle(out)
    return out


def inclusion_probability(k: Any, f: dict[str, float], unseen: dict[str, tuple[list[str], int]] | None = None) -> Any:
    """pi_pool per wallet = 1 - prod_s (1 - f_s) ** k_s, from k (DataFrame wallet, stratum, k,
    month). `unseen[wallet] = (months seen, months missing)`: a truncated history adds, for each
    missing month, the average log(1 - pi) of the months it could see."""
    import pandas as pd

    d = k.copy()
    d["lf"] = d["k"] * np.log1p(-d["stratum"].map(f).fillna(0.0).clip(upper=0.999999))
    log_miss = d.groupby("wallet")["lf"].sum()
    extra = {w: d[(d["wallet"] == w) & d["month"].isin(seen)]["lf"].sum() / len(seen) * missing
             for w, (seen, missing) in (unseen or {}).items()}
    log_miss = log_miss.add(pd.Series(extra, dtype=float), fill_value=0.0)
    return (1.0 - np.exp(log_miss)).clip(lower=1e-9)


# ------------------------------------------------------------------------------- the store


def open_sample(path: Path | str = SAMPLE_DB, read_only: bool = False) -> ExplorerStore:
    store = ExplorerStore(path, read_only=read_only)
    if not read_only:
        store.con.execute(SAMPLE_DDL)
    return store


def open_sample_for_reading(path: Path | str = SAMPLE_DB) -> ExplorerStore:
    """The sample store read-only, or its copy while a sample collection holds it."""
    import duckdb

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    try:
        return ExplorerStore(path, read_only=True)
    except duckdb.IOException:
        snap = snapshot_path(path)
        if not snap.exists():
            raise
    store = ExplorerStore(snap, read_only=True)
    store.snapshot_time = datetime.fromtimestamp(snap.stat().st_mtime, UTC)
    return store


def publish_copy(store: ExplorerStore) -> bool:
    """Like snapshot.write_snapshot, but also copies the sample_* tables."""
    if not isinstance(store.path, Path):
        return False
    final = snapshot_path(store.path)
    tmp = final.with_name(final.name + ".tmp")
    tmp.unlink(missing_ok=True)
    quoted = tmp.resolve().as_posix().replace("'", "''")
    store.con.execute(f"ATTACH '{quoted}' AS sample_copy")
    try:
        for table in ("schema_info", *TABLES, *SAMPLE_TABLES):
            store.con.execute(f"CREATE TABLE sample_copy.{table} AS SELECT * FROM {table}")
        store.con.execute("CHECKPOINT sample_copy")
    finally:
        store.con.execute("DETACH sample_copy")
    try:
        Path(f"{final}.wal").unlink(missing_ok=True)
        os.replace(tmp, final)
        return True
    except PermissionError:
        tmp.unlink(missing_ok=True)
        return False


def _meta(store: ExplorerStore, key: str) -> str | None:
    r = store.query("SELECT value FROM sample_meta WHERE key = ?", [key])
    return r[0][0] if r else None


def _set_meta(store: ExplorerStore, key: str, value: Any) -> None:
    store.con.execute("INSERT OR REPLACE INTO sample_meta VALUES (?, ?)", [key, str(value)])


# --------------------------------------------------------------------------- stage 1: pool


def build_frame(store: ExplorerStore, source: Path, since: date, until: date, n_markets: int, seed: int,
                min_per: int, progress: Progress) -> int:
    """Choose the markets once (kept in sample_markets); later runs reuse them."""
    if _meta(store, "frame_done") == "1":
        return store.count("sample_markets")
    src = open_for_reading(source)
    try:
        rows = src.query(
            """SELECT condition_id, coalesce(category, 'other') || '|' || strftime(coalesce(closed_time, end_time), '%Y-%m'),
                      event_id, coalesce(volume_usd, 0)
               FROM markets WHERE resolved AND recurring_kind IS NULL
                 AND coalesce(closed_time, end_time) >= ? AND coalesce(closed_time, end_time) < ?""",
            [_utc(since), _utc(until)])
        source_time = src.snapshot_time
    finally:
        src.close()
    strata, picked = pick_markets(rows, n_markets, seed, min_per)
    store.con.executemany("INSERT OR REPLACE INTO sample_frame VALUES (?, ?, ?, ?, ?, ?)",
                          [(s, s.split("|")[0], s.split("|")[1], n, k, k / n) for s, (n, k) in strata.items()])
    store.upsert("sample_markets", ("condition_id", "stratum", "event_id", "volume_usd", "status"),
                  [(c, s, e, float(v), "pending") for c, s, e, v in picked], key=(0,))
    for k, v in {"since": since, "until": until, "seed": seed, "n_markets": n_markets, "frame_size": len(rows),
                 "source_snapshot": source_time, "frame_done": 1}.items():
        _set_meta(store, k, v)
    progress.note(f"Marco: {len(rows):,} mercados en {len(strata)} estratos; elegidos {len(picked)}.")
    return len(picked)


@dataclass(frozen=True, slots=True)
class _MarketWallets:
    wallets: dict[str, list[float]]  # wallet -> [trade rows, trade usd, in positions]
    trade_rows: int
    truncated: bool
    position_rows: int


def fetch_market_wallets(data: DataApiClient, condition_id: str, max_trade_pages: int) -> _MarketWallets:
    found: dict[str, list[float]] = {}
    pos_rows = 0
    for status in ("CLOSED", "OPEN"):
        cursor = None
        for _ in range(20):
            page = data.positions_page(condition=condition_id, status=status, limit=1000, cursor=cursor)
            pos_rows += len(page.items)
            for p in page.items:
                found.setdefault(p.wallet, [0, 0.0, 0])[2] = 1
            cursor = page.next_cursor
            if not cursor or not page.items:
                break
    rows, cursor = 0, None
    for _ in range(max_trade_pages):
        page = data.trades_page(condition=condition_id, taker_only=False, limit=1000, cursor=cursor)
        for t in page.items:
            w = found.setdefault(t.wallet, [0, 0.0, 0])
            w[0] += 1
            w[1] += t.price * t.shares
        rows += len(page.items)
        cursor = page.next_cursor
        if not cursor or not page.items:
            cursor = None
            break
    found.pop(_ZERO, None)
    found.pop("", None)
    return _MarketWallets(found, rows, cursor is not None, pos_rows)


def collect_pool(store: ExplorerStore, data: DataApiClient, progress: Progress, *, workers: int,
                 max_trade_pages: int, deadline: Deadline) -> bool:
    todo = [r[0] for r in store.query("SELECT condition_id FROM sample_markets WHERE status <> 'done' ORDER BY 1")]
    progress.stage("mercados de la muestra (tenedores y trades)", total=len(todo), unit="mercados")
    for i, (cid, res, exc) in enumerate(run_parallel(todo, lambda c: fetch_market_wallets(data, c, max_trade_pages),
                                                     workers, deadline), 1):
        if exc is not None or res is None:
            if not isinstance(exc, ApiError):
                raise exc  # type: ignore[misc]
            store.con.execute("UPDATE sample_markets SET status = 'error', error = ? WHERE condition_id = ?",
                              [str(exc)[:300], cid])
            continue
        store.upsert("sample_pool", ("wallet", "condition_id", "trade_rows", "trade_usd", "in_positions"),
                      [(w, cid, int(v[0]), float(v[1]), bool(v[2])) for w, v in res.wallets.items()], key=(0, 1))
        store.con.execute(
            "UPDATE sample_markets SET status = 'done', trade_rows = ?, trades_truncated = ?, position_rows = ?, "
            "n_wallets = ?, error = NULL WHERE condition_id = ?",
            [res.trade_rows, res.truncated, res.position_rows, len(res.wallets), cid])
        progress.update(i, f"{len(res.wallets)} wallets en el último", rows=store.count("sample_pool"))
    pending = store.query("SELECT count(*) FROM sample_markets WHERE status <> 'done'")[0][0]
    return pending == 0


def ensure_draw(store: ExplorerStore, seed: int, progress: Progress) -> int:
    """Fix the random order of the pool once, after every sampled market is done."""
    if _meta(store, "drawn") == "1":
        return int(_meta(store, "pool_size") or 0)
    pool = [r[0] for r in store.query("SELECT DISTINCT wallet FROM sample_pool")]
    order = draw_order(pool, seed)
    store.upsert("sample_wallets", ("wallet", "draw_order", "status"), [(w, i, "pending") for i, w in enumerate(order)],
                  key=(0,))
    _set_meta(store, "pool_size", len(order))
    _set_meta(store, "drawn", 1)
    progress.note(f"Pozo de {len(order):,} wallets distintos; orden aleatorio fijado.")
    return len(order)


# ------------------------------------------------------------------------ stage 2: wallets


@dataclass(frozen=True, slots=True)
class WalletBundle:
    pnl: list[PnlPoint]
    closed: list[WalletPosition]
    closed_truncated: bool
    open: list[WalletPosition]
    trades: list[TradeRecord]
    taker: list[TradeRecord]


OPEN_CAP = 500  # one page of OPEN positions (which include unredeemed resolved ones, mostly losers)


def fetch_wallet_bundle(data: DataApiClient, wallet: str, max_positions: int, max_trades: int) -> WalletBundle:
    pnl = data.user_pnl(wallet, interval="all", fidelity="1d")
    closed: list[WalletPosition] = []
    cursor = None
    while len(closed) < max_positions:
        page = data.positions_page(user=wallet, status="CLOSED", sort_by="TIMESTAMP", sort_direction="DESC",
                                   limit=min(1000, max_positions - len(closed)), cursor=cursor)
        closed.extend(page.items)
        cursor = page.next_cursor
        if not cursor or not page.items:
            cursor = None
            break
    opened = list(data.positions_page(user=wallet, status="OPEN", sort_by="TIMESTAMP", sort_direction="DESC",
                                      limit=OPEN_CAP).items)
    trades = list(data.trades_page(user=wallet, taker_only=False, limit=max_trades).items)
    taker = list(data.trades_page(user=wallet, taker_only=True, limit=max_trades).items)
    return WalletBundle(pnl, closed[:max_positions], cursor is not None, opened, trades, taker)


def _own(items: list[Any], wallet: str) -> list[Any]:
    return [x if x.wallet == wallet else replace(x, wallet=wallet) for x in items]


def collect_wallets(store: ExplorerStore, data: DataApiClient, progress: Progress, *, target: int, workers: int,
                    max_positions: int, max_trades: int, deadline: Deadline) -> int:
    todo = [r[0] for r in store.query(
        "SELECT wallet FROM sample_wallets WHERE status <> 'done' AND draw_order < ? ORDER BY draw_order", [target])]
    progress.stage("wallets de la muestra (PnL, posiciones, trades)", total=len(todo), unit="wallets")
    done = 0
    for i, (w, res, exc) in enumerate(run_parallel(
            todo, lambda x: fetch_wallet_bundle(data, x, max_positions, max_trades), workers, deadline), 1):
        if exc is not None or res is None:
            if not isinstance(exc, ApiError):
                raise exc  # type: ignore[misc]
            store.con.execute("UPDATE sample_wallets SET status = 'error', error = ? WHERE wallet = ?",
                              [str(exc)[:300], w])
            continue
        store.upsert_wallet_pnl(res.pnl)
        store.upsert_positions(_own(res.closed, w) + _own(res.open, w))
        store.upsert_trades(_own(res.trades, w))
        store.con.execute(
            """UPDATE sample_wallets SET status = 'done', pnl_points = ?, closed_n = ?, closed_truncated = ?,
               oldest_closed = ?, open_n = ?, trades_n = ?, trades_oldest = ?, taker_n = ?, taker_oldest = ?,
               collected_at = ?, error = NULL WHERE wallet = ?""",
            [len(res.pnl), len(res.closed), res.closed_truncated,
             min((p.last_event for p in res.closed if p.last_event), default=None), len(res.open),
             len(res.trades), min((t.ts for t in res.trades), default=None), len(res.taker),
             min((t.ts for t in res.taker), default=None), datetime.now(UTC), w])
        done += 1
        progress.update(i, f"{len(res.closed)} posiciones cerradas en el último", rows=done)
    return done


# ------------------------------------------------------------------ reading it (for lenses)

_FRAME_STRATUM = ("coalesce(category, 'other') || '|' || strftime(coalesce(closed_time, end_time), '%Y-%m')")


def load_sample(main: ExplorerStore, sample_db: Path | None = None, end_month: str = "2026-11") -> dict[str, Any]:
    """The collected sample as DataFrames, with market metadata and inclusion weights.

    weights = 1 / pi, pi = (1 - prod_s (1 - f_s) ** k_s) * drawn / pool, where k_s counts the
    frame markets of stratum s the wallet traded (positions, trades and pool rows). When a
    wallet's closed positions were cut at the fetch cap, the months of the window it could not
    see get the average of the months it could (so very active wallets are not over-weighted)."""
    import pandas as pd

    sample = open_sample_for_reading(sample_db or SAMPLE_DB)
    try:
        meta = dict(sample.query("SELECT key, value FROM sample_meta"))
        sw = sample.con.execute("SELECT * FROM sample_wallets WHERE status = 'done'").df()
        pos = sample.con.execute(
            """SELECT p.wallet, p.token_id, p.condition_id, p.event_id, p.status, p.avg_price,
                      p.total_shares AS shares, coalesce(p.total_pnl, p.realized_pnl) AS pnl, p.first_entry,
                      p.last_event, p.title
               FROM wallet_positions p JOIN sample_wallets w USING (wallet) WHERE w.status = 'done'""").df()
        trades = sample.con.execute(
            "SELECT t.* FROM trades t JOIN sample_wallets w USING (wallet) WHERE w.status = 'done'").df()
        pool = sample.con.execute("SELECT wallet, condition_id FROM sample_pool").df()
        frame = sample.con.execute("SELECT * FROM sample_frame").df()
        pnl = sample.con.execute(
            "SELECT p.* FROM wallet_pnl p JOIN sample_wallets w USING (wallet) WHERE w.status = 'done'").df()
        sample_time = sample.snapshot_time
    finally:
        sample.close()
    cids = pd.DataFrame({"condition_id": pd.unique(pd.concat([pos["condition_id"], trades["condition_id"],
                                                               pool["condition_id"]]))})
    main.con.register("_sample_ids", cids)
    try:
        mk = main.con.execute(
            f"""SELECT m.condition_id, m.category, m.taker_fee_rate AS fee_rate, m.fee_exponent AS fee_exp,
                       m.closed_time, m.end_time, m.game_start_time, m.start_time AS market_start, m.event_id AS m_event,
                       m.recurring_kind, m.neg_risk, m.volume_usd,
                       CASE WHEN m.resolved AND m.recurring_kind IS NULL
                            AND coalesce(m.closed_time, m.end_time) >= ? AND coalesce(m.closed_time, m.end_time) < ?
                            THEN {_FRAME_STRATUM} END AS stratum
                FROM markets m JOIN _sample_ids USING (condition_id)""",
            [_utc(date.fromisoformat(meta.get("since", "2026-07-01"))),
             _utc(date.fromisoformat(meta.get("until", "2026-12-01")))]).df()
    finally:
        main.con.unregister("_sample_ids")
    resolved = pos[pos["status"].isin(["CLOSED", "REDEEMABLE"])].merge(mk, on="condition_id", how="left")
    resolved["resolved_at"] = pd.to_datetime(resolved["closed_time"].fillna(resolved["last_event"]), utc=True)
    # A zero timestamp (1970) means "unknown": such positions get no month and drop out.
    resolved.loc[resolved["resolved_at"] < pd.Timestamp("2020-01-01", tz="UTC"), "resolved_at"] = pd.NaT
    resolved["month"] = resolved["resolved_at"].dt.strftime("%Y-%m")
    resolved["event_id"] = resolved["event_id"].fillna(resolved["m_event"]).fillna(resolved["condition_id"])
    # Covered months: a truncated history only starts the month after its oldest fetched
    # position. Two lists can be cut: CLOSED (at max_positions) and OPEN (one page of OPEN_CAP).
    # The OPEN list holds the resolved positions nobody redeemed, nearly all losers: when it is
    # cut, older months would keep their winners and lose their losers, so they are dropped.
    first = resolved.dropna(subset=["month"]).groupby("wallet")["month"].min()
    cuts = []
    trunc_c = sw[sw["closed_truncated"].fillna(False).astype(bool) & sw["oldest_closed"].notna()]
    cuts.append(pd.Series(pd.to_datetime(trunc_c["oldest_closed"], utc=True).to_numpy(), index=trunc_c["wallet"]))
    capped = set(sw.loc[sw["open_n"].fillna(0) >= OPEN_CAP, "wallet"])
    if capped:
        op = pos[pos["wallet"].isin(capped) & (pos["status"] != "CLOSED")]
        oldest = pd.concat([pd.to_datetime(op["first_entry"], utc=True).groupby(op["wallet"]).min(),
                            pd.to_datetime(op["last_event"], utc=True).groupby(op["wallet"]).min()], axis=1).max(axis=1)
        cuts.append(oldest.dropna())
    cut_ts = pd.concat(cuts).groupby(level=0).max() if any(len(c) for c in cuts) else pd.Series(dtype="datetime64[ns, UTC]")
    trunc = pd.DataFrame({"wallet": cut_ts.index, "cut": (pd.to_datetime(cut_ts, utc=True) + pd.offsets.MonthBegin(1)).to_numpy()})
    cut = pd.to_datetime(trunc["cut"], utc=True)
    start_month = first.to_dict()
    for w, m in zip(trunc["wallet"], cut.dt.strftime("%Y-%m")):
        start_month[w] = max(m, start_month.get(w, m))
    # Inclusion probabilities.
    traded = pd.concat([pos[["wallet", "condition_id"]], trades[["wallet", "condition_id"]],
                        pool[pool["wallet"].isin(sw["wallet"])]]).drop_duplicates()
    k = traded.merge(mk[["condition_id", "stratum"]], on="condition_id").dropna(subset=["stratum"])
    k = k.groupby(["wallet", "stratum"]).size().rename("k").reset_index()
    f = dict(zip(frame["stratum"], frame["f"]))
    k["month"] = k["stratum"].str.split("|").str[1]
    f = dict(zip(frame["stratum"], frame["f"]))
    window = sorted(frame["month"].unique())
    unseen = {}
    for w, cm in zip(trunc["wallet"], cut.dt.strftime("%Y-%m")):
        seen = [m for m in window if m >= cm]
        if seen and len(seen) < len(window):
            unseen[w] = (seen, len(window) - len(seen))
    pi_pool = inclusion_probability(k, f, unseen).reindex(sw["wallet"]).fillna(1e-9)
    second = len(sw) / max(1, int(meta.get("pool_size", len(sw)) or len(sw)))
    weights = 1.0 / (pi_pool * second)
    period = (min(start_month.values(), default=end_month), end_month)
    return {"positions": resolved, "start_month": start_month, "end_month": end_month, "weights": weights,
            "wallets": sw, "trades": trades.merge(mk, on="condition_id", how="left"), "pnl": pnl, "meta": meta,
            "frame": frame, "all_positions": pos, "main_time": main.snapshot_time, "sample_time": sample_time,
            "period": period}
