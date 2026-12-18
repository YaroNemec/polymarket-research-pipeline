"""Read-only snapshots: lenses read the explorer store while a collector writes it."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from pmidas.explorer import snapshot as S
from pmidas.explorer.store import ExplorerStore
from pmidas.models import PricePoint


def _markets(store: ExplorerStore, first: int, n: int) -> None:
    store.con.execute("INSERT INTO markets (condition_id, question) SELECT 'c' || range, 'q' FROM range(?, ?)",
                      [first, first + n])


@contextmanager
def _collector_holding(db):
    """Another process with the store open for writing, like a running collection."""
    code = textwrap.dedent(f"""
        import sys, duckdb
        con = duckdb.connect({str(db)!r})
        print("ready", flush=True)
        sys.stdin.readline()
    """)
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        yield
    finally:
        proc.communicate("\n", timeout=60)


def test_snapshot_copies_every_table_and_later_writes_wait_for_the_next(tmp_path):
    db = tmp_path / "explorer.duckdb"
    with ExplorerStore(db) as s:
        _markets(s, 0, 3)
        assert S.write_snapshot(s)
        _markets(s, 3, 2)
    snap = S.snapshot_path(db)
    assert snap.name == "explorer_snapshot.duckdb"
    with ExplorerStore(snap, read_only=True) as r:
        assert r.count("markets") == 3 and r.count("prices") == 0
        assert r.query("SELECT value FROM schema_info WHERE key = 'schema_version'")
    with ExplorerStore(db) as s:  # a second snapshot replaces the first
        assert S.write_snapshot(s)
    with ExplorerStore(snap, read_only=True) as r:
        assert r.count("markets") == 5
    assert not snap.with_name(snap.name + ".tmp").exists()


def test_every_upsert_calls_the_collector_hook(tmp_path):
    calls = []
    with ExplorerStore(tmp_path / "explorer.duckdb") as s:
        s.after_write = lambda: calls.append(1)
        s.upsert_prices([PricePoint("t1", datetime(2026, 1, 1, tzinfo=UTC), 0.5, 10800)])
        s.upsert_prices([])  # nothing written, no call
    assert calls == [1]


def test_timer_writes_once_per_period_and_retries_sooner_when_the_copy_is_busy(tmp_path, monkeypatch):
    now = [1000.0]
    written: list[float] = []
    outcomes = iter([True, False, True])
    monkeypatch.setattr(S, "write_snapshot", lambda store: written.append(now[0]) or next(outcomes))
    with ExplorerStore(tmp_path / "explorer.duckdb") as s:
        timer = S.SnapshotTimer(s, 30, clock=lambda: now[0])
        timer.maybe()                     # no snapshot yet: due at once
        timer.maybe()
        now[0] += 30 * 60 - 1
        timer.maybe()                     # not yet
        now[0] += 1
        timer.maybe()                     # due, but a reader holds the copy
        now[0] += S.RETRY_SECONDS
        timer.maybe()                     # retried after minutes, not after the full period
        S.SnapshotTimer(s, 0, clock=lambda: now[0]).maybe()  # 0 = never
    assert written == [1000.0, 2800.0, 3100.0]


def test_a_restarted_collector_waits_only_for_what_is_left_of_the_period(tmp_path):
    db = tmp_path / "explorer.duckdb"
    with ExplorerStore(db) as s:
        S.write_snapshot(s)
        timer = S.SnapshotTimer(s, 30, clock=lambda: 0.0)
    assert 29 * 60 < timer.next_at <= 30 * 60


def test_readers_get_the_snapshot_while_a_collector_writes(tmp_path):
    db = tmp_path / "explorer.duckdb"
    with ExplorerStore(db) as s:
        _markets(s, 0, 2)
    with _collector_holding(db):
        with pytest.raises(S.StoreBusy):
            S.open_for_reading(db)        # held, and no snapshot yet
    with ExplorerStore(db) as s:
        S.write_snapshot(s)
        _markets(s, 2, 1)
    with _collector_holding(db):
        with S.open_for_reading(db) as r:
            assert r.snapshot_time is not None and r.count("markets") == 2
    with S.open_for_reading(db) as r:     # free again: the store itself, up to date
        assert r.snapshot_time is None and r.count("markets") == 3
    with pytest.raises(FileNotFoundError):
        S.open_for_reading(tmp_path / "missing.duckdb")
