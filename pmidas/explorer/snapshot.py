"""Read-only snapshots of the explorer store, so lenses can run while a collector writes.

DuckDB lets one process write a database file and, on Windows, nobody else can even read it
meanwhile. A full collection takes many hours, so the collector publishes a copy every
`--snapshot-minutes` (30 by default) and when it ends: data/explorer_snapshot.duckdb next to
data/explorer.duckdb. Readers call `open_for_reading`, which opens the store itself when it
is free and the latest snapshot when a collector holds it.

DuckDB itself makes the copy (`CREATE TABLE ... AS SELECT`) inside the writer process,
between two writes, so it is always consistent. It keeps the data, not the keys or indexes:
open it read-only. On Windows a snapshot cannot be replaced while someone reads it; the
collector then tries again a few minutes later.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

import duckdb

from pmidas.explorer.store import DEFAULT_DB, TABLES, ExplorerStore

__all__ = ["RETRY_SECONDS", "SnapshotTimer", "StoreBusy", "open_for_reading", "snapshot_path", "write_snapshot"]

log = logging.getLogger(__name__)

RETRY_SECONDS = 300.0  # after a failed replace (a reader holds the old snapshot)

# The copy has no indexes. Storing the big tables sorted lets DuckDB skip row groups by their
# min/max (zone maps), so "the history of one token" reads a few blocks instead of the table.
SORT_KEYS = {"prices": "token_id, ts", "wallet_pnl": "wallet, ts", "trades": "wallet, ts"}


class StoreBusy(RuntimeError):
    """A collector holds the store and there is no snapshot yet."""


def snapshot_path(db: Path | str = DEFAULT_DB) -> Path:
    db = Path(db)
    return db.with_name(f"{db.stem}_snapshot{db.suffix}")


def write_snapshot(store: ExplorerStore) -> bool:
    """Copy every table of `store` to its snapshot file. False if the old one is in use."""
    if not isinstance(store.path, Path):
        raise ValueError("an in-memory store has no snapshot file")
    final = snapshot_path(store.path)
    tmp = final.with_name(final.name + ".tmp")
    for leftover in (tmp, Path(f"{tmp}.wal")):
        leftover.unlink(missing_ok=True)
    started = time.monotonic()
    quoted = tmp.resolve().as_posix().replace("'", "''")
    store.con.execute(f"ATTACH '{quoted}' AS snapshot_copy")
    try:
        for table in ("schema_info", *TABLES):
            order = f" ORDER BY {SORT_KEYS[table]}" if table in SORT_KEYS else ""
            store.con.execute(f"CREATE TABLE snapshot_copy.{table} AS SELECT * FROM {table}{order}")
        store.con.execute("CHECKPOINT snapshot_copy")
    finally:
        store.con.execute("DETACH snapshot_copy")
    try:
        Path(f"{final}.wal").unlink(missing_ok=True)  # a stale log would be replayed over the new copy
        os.replace(tmp, final)
    except PermissionError:
        tmp.unlink(missing_ok=True)
        log.warning("No pude renovar %s porque alguien la está leyendo; reintento en %d min.",
                    final.name, RETRY_SECONDS // 60)
        return False
    log.info("Copia de lectura renovada: %s (%.0f s).", final, time.monotonic() - started)
    return True


class SnapshotTimer:
    """Writes a snapshot at most every `minutes` (None or 0: never). Call `maybe()` often.

    The first one is due at once when there is no snapshot or it is older than the period,
    so a restarted collector refreshes a stale copy right away.
    """

    def __init__(self, store: ExplorerStore, minutes: float | None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.store, self.every, self.clock = store, (minutes or 0.0) * 60.0, clock
        self.next_at = clock()
        if self.every > 0 and isinstance(store.path, Path):
            snap = snapshot_path(store.path)
            if snap.exists():
                age = time.time() - snap.stat().st_mtime
                self.next_at += max(0.0, self.every - age)

    def maybe(self) -> None:
        if self.every <= 0 or self.clock() < self.next_at:
            return
        ok = write_snapshot(self.store)
        self.next_at = self.clock() + (self.every if ok else RETRY_SECONDS)


def open_for_reading(db: Path | str = DEFAULT_DB) -> ExplorerStore:
    """The store, read-only; while a collector holds it, its latest snapshot instead.

    `store.snapshot_time` says which one you got: None for the store itself, the snapshot's
    time (UTC) otherwise. Raises StoreBusy when the store is held and no snapshot exists yet,
    FileNotFoundError when there is no store at all.
    """
    db = Path(db)
    if not db.exists():
        raise FileNotFoundError(db)
    try:
        return ExplorerStore(db, read_only=True)
    except duckdb.IOException as exc:  # a collector holds the file
        snap = snapshot_path(db)
        if not snap.exists():
            raise StoreBusy(f"{db} está en uso por una recolección y todavía no hay copia de lectura") from exc
    store = ExplorerStore(snap, read_only=True)
    store.snapshot_time = datetime.fromtimestamp(snap.stat().st_mtime, UTC)
    return store
