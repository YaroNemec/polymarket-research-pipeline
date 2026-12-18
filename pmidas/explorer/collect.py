"""Resumable collectors: Polymarket public APIs -> explorer store (data/explorer.duckdb).

Every collector splits its work into units (a month of markets, one board, one wallet, one
token history) and records each unit in the store as it goes. Re-running the same command skips
finished units and continues unfinished ones from their last cursor, so a run can be cut at any
moment (Ctrl+C, reboot, network loss) and resumed.

Network calls run in worker threads (the HttpClient paces them per endpoint); all writes happen
in the calling thread, because a DuckDB connection is not shared across threads.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from pmidas.explorer.jobs import (
    DEFAULT_SINCE, FROZEN_AFTER, REREAD_AFTER, Deadline, _utc, month_windows, run_parallel,
)
from pmidas.explorer.labels import recurring_kind
from pmidas.explorer.progress import Progress
from pmidas.explorer.store import ExplorerStore, PriceTask
from pmidas.explorer.wallets import collect_leaderboard, collect_trades, collect_wallets
from pmidas.models import PricePoint
from pmidas.venue.data_api import BUCKET_3H, DataApiClient
from pmidas.venue.gamma import GammaClient, MarketFilter
from pmidas.venue.http import ApiError

__all__ = [
    "DEFAULT_SINCE", "Deadline", "collect_leaderboard", "collect_markets", "collect_prices", "collect_trades",
    "collect_wallets", "month_windows", "run_parallel", "summary",
]
log = logging.getLogger(__name__)

# ------------------------------------------------------------------------------------ markets


@dataclass
class _MonthUnit:
    label: str
    unit: str
    flt: MarketFilter
    cursor: str | None
    rows: int
    pages: int
    params: dict[str, Any]


def collect_markets(
    store: ExplorerStore,
    gamma: GammaClient,
    progress: Progress,
    *,
    since: date = DEFAULT_SINCE,
    min_volume: float = 1000.0,
    include_tags: bool = True,
    refresh: bool = False,
    max_pages: int | None = None,
    workers: int = 4,
    deadline: Deadline | None = None,
) -> int:
    """Closed markets whose scheduled end is on or after `since`, one unit per month.

    Several months are walked at once (one cursor each, `workers` pages in flight); every page
    is written and its cursor saved before the next page of that month is asked for. Months
    that ended more than FROZEN_AFTER ago and are done are skipped; recent ones are re-read
    once they are REREAD_AFTER old (late resolutions land there).
    """
    now = datetime.now(UTC)
    windows = month_windows(since, now.date())
    todo: list[_MonthUnit] = []
    finished = 0
    for label, start, end in windows:
        unit = f"{label}|vol>={min_volume:g}"
        state = store.run_state("markets", unit)
        frozen = end is not None and now - end > FROZEN_AFTER
        fresh = state is not None and state.finished_at is not None and now - state.finished_at < REREAD_AFTER
        if state and state.status == "done" and (frozen or fresh) and not refresh:
            finished += 1
            continue
        resume = state is not None and state.status != "done" and bool(state.cursor)
        todo.append(_MonthUnit(
            label, unit,
            MarketFilter(closed=True, end_date_min=start, end_date_max=end, volume_min=min_volume,
                         include_tag=include_tags),
            state.cursor if resume and state else None,
            state.rows if resume and state else 0,
            state.pages if resume and state else 0,
            {"since": since, "min_volume": min_volume, "window": label},
        ))
    # No ETA here: months differ by 50x in size and are walked in parallel.
    progress.stage(f"mercados cerrados ({len(windows)} meses, {len(todo)} por leer)")
    if finished:
        progress.update(finished, f"{finished} meses ya estaban completos", force=True)
    total = failures = 0
    queue = list(reversed(todo))  # newest months first: they are the largest
    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="markets") as pool:
        inflight: dict[Future[Any], _MonthUnit] = {}

        def submit(u: _MonthUnit) -> None:
            inflight[pool.submit(gamma.markets_page, u.flt, u.cursor)] = u

        while queue and len(inflight) < workers:
            submit(queue.pop(0))
        while inflight:
            done, _ = wait(inflight, return_when=FIRST_COMPLETED)
            for fut in done:
                u = inflight.pop(fut)
                exc = fut.exception()
                if isinstance(exc, ApiError):
                    failures += 1
                    stale = u.cursor is not None and exc.status in (400, 422)
                    store.save_run("markets", u.unit, "error", cursor=None if stale else u.cursor,
                                   rows=0 if stale else u.rows, pages=0 if stale else u.pages, params=u.params,
                                   error=str(exc)[:300])
                    progress.note(f"{u.label}: error de la API ({exc.status}); se reintenta en la próxima corrida")
                    continue
                if exc is not None:
                    raise exc
                page = fut.result()
                labels = {m.condition_id: recurring_kind(m) for m in page.markets}
                store.upsert_markets(page.markets, labels)
                store.upsert_events(page.events)
                u.cursor, u.rows, u.pages = page.next_cursor, u.rows + len(page.markets), u.pages + 1
                total += len(page.markets)
                if not page.next_cursor:
                    store.save_run("markets", u.unit, "done", rows=u.rows, pages=u.pages, params=u.params)
                    finished += 1
                    progress.update(finished, f"{finished}/{len(windows)} meses completos; {u.label} listo "
                                              f"({u.rows:,} mercados); {total:,} en esta corrida", rows=total, force=True)
                    continue
                store.save_run("markets", u.unit, "running", cursor=u.cursor, rows=u.rows, pages=u.pages,
                               params=u.params)
                progress.update(finished, f"{finished}/{len(windows)} meses completos; {u.label}: {u.rows:,} "
                                          f"mercados; {total:,} en esta corrida", rows=total)
                if (max_pages and u.pages >= max_pages) or (deadline and deadline.reached):
                    continue  # stays "running" with its cursor: the next run resumes it
                submit(u)
            while queue and len(inflight) < workers and not (deadline and deadline.reached):
                submit(queue.pop(0))
    if failures:
        progress.note(f"{failures} meses con error de la API: vuelve a correr el comando para completarlos.")
    return total


# ------------------------------------------------------------------------------------- prices


def collect_prices(
    store: ExplorerStore,
    data: DataApiClient,
    progress: Progress,
    *,
    bucket: int = BUCKET_3H,
    min_volume: float = 5000.0,
    since: date = DEFAULT_SINCE,
    max_tokens: int | None = None,
    workers: int = 6,
    include_recurring: bool = False,
    deadline: Deadline | None = None,
    order: str = "random",
) -> int:
    """Full price history (one token per resolved binary market), categories interleaved;
    random order inside each category, so a half-done collection is a fair sample."""
    tasks = store.price_tasks(bucket=bucket, min_volume=min_volume, closed_since=_utc(since),
                              include_recurring=include_recurring, limit=max_tokens, order=order)
    progress.stage(f"precios ({bucket // 3600} h)", total=len(tasks), unit="tokens")
    if not tasks:
        progress.note("No hay tokens pendientes con esos filtros (¿faltan mercados? corre antes 'collect markets').")
        return 0

    def fetch(task: PriceTask) -> list[PricePoint]:
        return data.price_history(task.token_id, bucket_seconds=bucket)

    done = points_total = errors = 0
    pending: list[tuple[PriceTask, list[PricePoint], str]] = []
    last_flush = time.monotonic()

    def flush() -> None:
        nonlocal pending, last_flush
        store.upsert_prices([p for _, pts, _ in pending for p in pts])
        for task, pts, err in pending:
            store.mark_price_fetch(task.token_id, task.condition_id, bucket, pts, err)
        pending, last_flush = [], time.monotonic()

    for task, pts, exc in run_parallel(tasks, fetch, workers, deadline):
        if exc is not None and not isinstance(exc, ApiError):
            flush()
            raise exc
        err = str(exc)[:300] if exc else ""
        errors += bool(err)
        pending.append((task, pts or [], err))
        done += 1
        points_total += len(pts or [])
        if len(pending) >= 25 or time.monotonic() - last_flush > 5:
            flush()
        progress.update(done, f"{points_total:,} puntos, {errors} errores, último: {task.category}",
                        rows=points_total)
    flush()
    if deadline and deadline.reached and done < len(tasks):
        progress.note(f"Corte por tiempo tras {done:,} de {len(tasks):,} tokens; vuelve a correrlo para seguir.")
    return points_total


def summary(store: ExplorerStore) -> dict[str, Any]:
    """Row counts, date ranges and categories: what `status` prints."""
    out: dict[str, Any] = {"tablas": {t: store.count(t) for t in
                                     ("markets", "outcomes", "events", "prices", "price_fetches", "trades",
                                      "leaderboard", "wallet_pnl", "wallet_positions", "collect_runs")}}
    r = store.query("""SELECT min(closed_time), max(closed_time), count(*) FILTER (WHERE resolved),
                              count(*) FILTER (WHERE recurring_kind IS NOT NULL) FROM markets""")[0]
    out["mercados"] = {"cierre_min": r[0], "cierre_max": r[1], "resueltos": r[2], "recurrentes": r[3]}
    out["categorias"] = store.query(
        """SELECT coalesce(category, '?') AS cat,
                  count(*) FILTER (WHERE recurring_kind IS NULL) AS principales,
                  count(*) FILTER (WHERE recurring_kind IS NOT NULL) AS recurrentes,
                  count(DISTINCT event_id) FILTER (WHERE recurring_kind IS NULL) AS eventos
           FROM markets GROUP BY 1 ORDER BY 2 DESC""")
    out["precios"] = store.query(
        """SELECT count(DISTINCT token_id), min(ts), max(ts) FROM prices""")[0]
    out["precios_por_categoria"] = store.query(
        """SELECT coalesce(m.category, '?'), count(*) FROM price_fetches f
           JOIN markets m USING (condition_id) WHERE f.status = 'ok' GROUP BY 1 ORDER BY 2 DESC""")
    out["rankings"] = store.query(
        """SELECT max(snapshot_date), count(DISTINCT (time_period, category, sort_by)), count(DISTINCT wallet)
           FROM leaderboard""")[0]
    out["wallets"] = store.query(
        """SELECT count(DISTINCT wallet), min(ts), max(ts) FROM wallet_pnl""")[0]
    out["recurrentes"] = store.query(
        """SELECT recurring_kind, count(*) FROM markets WHERE recurring_kind IS NOT NULL GROUP BY 1 ORDER BY 2 DESC""")
    out["versiones"] = store.query("SELECT protocol_version, count(*) FROM markets GROUP BY 1 ORDER BY 1")
    out["unidades"] = store.query(
        """SELECT kind, count(*) FILTER (WHERE status = 'done'), count(*) FILTER (WHERE status = 'running'),
                  count(*) FILTER (WHERE status = 'error') FROM collect_runs GROUP BY 1 ORDER BY 1""")
    return out
