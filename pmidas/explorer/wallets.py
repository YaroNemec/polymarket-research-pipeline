"""Resumable collectors for people: leaderboards, and PnL, closed positions and fills of the
best wallets. Same rules as pmidas.explorer.collect (units recorded in collect_runs, network in
worker threads, writes in the calling thread)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Sequence

from pmidas.explorer.jobs import Deadline, run_parallel
from pmidas.explorer.progress import Progress
from pmidas.explorer.store import ExplorerStore
from pmidas.models import LeaderboardEntry, PnlPoint, TradeRecord, WalletPosition
from pmidas.venue.data_api import BOARD_CATEGORIES, BOARD_PERIODS, BOARD_SORTS, DataApiClient
from pmidas.venue.http import ApiError


# ---------------------------------------------------------------------------------- leaderboard


def collect_leaderboard(
    store: ExplorerStore,
    data: DataApiClient,
    progress: Progress,
    *,
    periods: Sequence[str] = BOARD_PERIODS,
    categories: Sequence[str] = BOARD_CATEGORIES,
    sorts: Sequence[str] = BOARD_SORTS,
    depth: int = 1000,
    deep_depth: int = 5000,
    refresh: bool = False,
) -> int:
    """Every board (window x category x sort) to `depth` rows; the lifetime overall PnL board
    to `deep_depth`. One snapshot per UTC day."""
    snap = datetime.now(UTC).date()
    boards = [(p, c, s) for p in periods for c in categories for s in sorts if not (c == "combos" and s == "VOLUME")]
    progress.stage("rankings", total=len(boards), unit="tablas")
    total = 0
    for i, (period, cat, sort) in enumerate(boards):
        unit = f"{snap}/{period}/{cat}/{sort}"
        state = store.run_state("leaderboard", unit)
        if state and state.status == "done" and not refresh:
            progress.update(i + 1, f"{period}/{cat}/{sort}: ya estaba")
            continue
        want = deep_depth if (period, cat, sort) == ("all", "overall", "PNL") else depth
        rows: list[LeaderboardEntry] = []
        cursor = None
        try:
            while len(rows) < want:
                page = data.leaderboard_page(time_period=period, category=cat, sort_by=sort,
                                             limit=min(1000, want - len(rows)), cursor=cursor)
                rows.extend(page.items)
                cursor = page.next_cursor
                if not cursor or not page.items:
                    break
        except ApiError as exc:  # one bad board must not stop the others
            store.upsert_leaderboard(rows[:want], snap)
            store.save_run("leaderboard", unit, "error", rows=len(rows), params={"depth": want}, error=str(exc)[:300])
            progress.update(i + 1, f"{period}/{cat}/{sort}: error {exc.status} tras {len(rows)} filas")
            continue
        n = store.upsert_leaderboard(rows[:want], snap)
        total += n
        store.save_run("leaderboard", unit, "done", rows=n, params={"depth": want})
        progress.update(i + 1, f"{period}/{cat}/{sort}: {n} filas", rows=total)
    return total


# --------------------------------------------------------------------------------------- wallets


@dataclass(frozen=True, slots=True)
class _WalletData:
    pnl: list[PnlPoint]
    positions: list[WalletPosition]
    truncated: bool


def _wallets_to_do(store: ExplorerStore, data: DataApiClient, progress: Progress, kind: str, top: int,
                   refresh: bool) -> list[str]:
    wallets = store.top_wallets(top)
    if len(wallets) < top:
        progress.note("Faltan rankings de hoy: se baja primero el ranking histórico general.")
        collect_leaderboard(store, data, progress, periods=("all",), categories=("overall",), sorts=("PNL",),
                            deep_depth=max(top, 1000))
        wallets = store.top_wallets(top)
    return [w for w in wallets if refresh or not ((s := store.run_state(kind, w)) and s.status == "done")]


def collect_wallets(
    store: ExplorerStore,
    data: DataApiClient,
    progress: Progress,
    *,
    top: int = 400,
    max_positions: int = 2000,
    workers: int = 4,
    refresh: bool = False,
    deadline: Deadline | None = None,
) -> int:
    """For the `top` wallets of the lifetime PnL board: daily PnL series and the most recent
    `max_positions` closed positions. Rows are stored under the ranked wallet."""
    todo = _wallets_to_do(store, data, progress, "wallet", top, refresh)
    progress.stage("wallets (PnL y posiciones cerradas)", total=len(todo), unit="wallets")

    def fetch(wallet: str) -> _WalletData:
        pnl = data.user_pnl(wallet, interval="all", fidelity="1d")
        positions: list[WalletPosition] = []
        cursor = None
        while len(positions) < max_positions:
            page = data.positions_page(user=wallet, status="CLOSED", sort_by="TIMESTAMP", sort_direction="DESC",
                                       limit=min(1000, max_positions - len(positions)), cursor=cursor)
            positions.extend(page.items)
            cursor = page.next_cursor
            if not cursor or not page.items:
                break
        return _WalletData(pnl, positions[:max_positions], bool(cursor))

    done = total = 0
    for wallet, res, exc in run_parallel(todo, fetch, workers, deadline):
        done += 1
        if exc is not None or res is None:
            if not isinstance(exc, ApiError):
                raise exc  # type: ignore[misc]
            store.save_run("wallet", wallet, "error", error=str(exc)[:300])
            progress.update(done, f"{wallet[:10]}…: error {exc.status}")
            continue
        positions = [p if p.wallet == wallet else replace(p, wallet=wallet) for p in res.positions]
        store.upsert_wallet_pnl(res.pnl)
        n = store.upsert_positions(positions)
        total += n
        store.save_run("wallet", wallet, "done", rows=n,
                       params={"pnl_points": len(res.pnl), "max_positions": max_positions, "truncated": res.truncated})
        progress.update(done, f"{wallet[:10]}…: {len(res.pnl)} días de PnL, {n} posiciones", rows=total)
    return total


def collect_trades(
    store: ExplorerStore,
    data: DataApiClient,
    progress: Progress,
    *,
    top: int = 50,
    max_trades: int = 5000,
    workers: int = 4,
    refresh: bool = False,
    deadline: Deadline | None = None,
) -> int:
    """Most recent `max_trades` fills (maker and taker) of the `top` lifetime-PnL wallets."""
    todo = _wallets_to_do(store, data, progress, "trades", top, refresh)
    progress.stage("trades de los mejores wallets", total=len(todo), unit="wallets")

    def fetch(wallet: str) -> list[TradeRecord]:
        out: list[TradeRecord] = []
        cursor = None
        while len(out) < max_trades:
            page = data.trades_page(user=wallet, taker_only=False, limit=min(1000, max_trades - len(out)),
                                    cursor=cursor)
            out.extend(page.items)
            cursor = page.next_cursor
            if not cursor or not page.items:
                break
        return [t if t.wallet == wallet else replace(t, wallet=wallet) for t in out[:max_trades]]

    done = total = 0
    for wallet, res, exc in run_parallel(todo, fetch, workers, deadline):
        done += 1
        if exc is not None or res is None:
            if not isinstance(exc, ApiError):
                raise exc  # type: ignore[misc]
            store.save_run("trades", wallet, "error", error=str(exc)[:300])
            continue
        n = store.upsert_trades(res)
        total += n
        store.save_run("trades", wallet, "done", rows=n, params={"max_trades": max_trades})
        progress.update(done, f"{wallet[:10]}…: {n} trades", rows=total)
    return total
