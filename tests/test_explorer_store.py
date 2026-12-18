"""Explorer store (DuckDB): schema, idempotent upserts, price work queue, resume state."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from pmidas.explorer.store import TABLES, ExplorerStore
from pmidas.models import LeaderboardEntry, Market, Outcome, PricePoint, TradeRecord
from pmidas.venue.parse import parse_market
from polymarket_fakes import HAWKS, ZEC_5M, market_raw

T0 = datetime(2025, 6, 1, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    s = ExplorerStore(tmp_path / "explorer.duckdb")
    yield s
    s.close()


def binary(cid: str, *, category: str = "politics", volume: float = 10_000.0, resolved: bool = True,
           closed: datetime = T0, n: int = 2) -> Market:
    """A resolved market built from the Hawks fixture, with its own ids."""
    base = parse_market(market_raw(HAWKS))
    outcomes = tuple(
        Outcome(token_id=f"{cid}-t{i}", label=f"o{i}", winner=(i == 0) if resolved else None) for i in range(n)
    )
    return replace(base, condition_id=cid, slug=cid, outcomes=outcomes, category=category, volume_usd=volume,
                   closed_time=closed, closed=True)


def test_schema_is_created_once_and_reopens(tmp_path):
    path = tmp_path / "x.duckdb"
    with ExplorerStore(path) as s:
        for t in TABLES:
            assert s.count(t) == 0
        cols = {r[0] for r in s.query("SELECT column_name FROM information_schema.columns WHERE table_name='markets'")}
        assert {"fee_type", "fee_rate", "fee_exponent", "recurring_kind", "tags"} <= cols
        s.upsert_markets([binary("0xa")])
    with ExplorerStore(path) as s:  # DDL and migrations are idempotent
        assert s.count("markets") == 1
    with ExplorerStore(path, read_only=True) as s:
        assert s.query("SELECT value FROM schema_info WHERE key = 'schema_version'") == [("1",)]


def test_upsert_markets_is_idempotent_and_replaces(store):
    hawks = parse_market(market_raw(HAWKS))
    zec = parse_market(market_raw(ZEC_5M))
    store.upsert_markets([hawks, zec], {zec.condition_id: "updown_5m"})
    store.upsert_markets([hawks, zec], {zec.condition_id: "updown_5m"})
    assert store.count("markets") == 2 and store.count("outcomes") == 4
    row = store.query("SELECT category, protocol_version, resolved, winner_index, neg_risk, tags, closed_time "
                      "FROM markets WHERE condition_id = ?", [hawks.condition_id])[0]
    assert row[:5] == ("sports", 1, True, 1, True)
    assert "nba" in row[5] and row[6] == hawks.closed_time
    assert store.query("SELECT recurring_kind, protocol_version, fee_type FROM markets WHERE condition_id = ?",
                       [zec.condition_id])[0][:2] == ("updown_5m", 2)
    payouts = store.query("SELECT outcome_index, winner, payout FROM outcomes WHERE condition_id = ? ORDER BY 1",
                          [hawks.condition_id])
    assert payouts == [(0, False, 0.0), (1, True, 1.0)]
    store.upsert_markets([replace(hawks, volume_usd=1.0)])
    assert store.query("SELECT volume_usd FROM markets WHERE condition_id = ?", [hawks.condition_id]) == [(1.0,)]


def test_split_resolution_keeps_fractional_payout(store):
    m = binary("0xsplit")
    m = replace(m, outcomes=tuple(replace(o, winner=False, payout=0.5) for o in m.outcomes))
    store.upsert_markets([m])
    assert store.query("SELECT winner_index FROM markets") == [(None,)]
    assert store.query("SELECT payout FROM outcomes ORDER BY outcome_index") == [(0.5,), (0.5,)]


def test_price_tasks_interleave_categories_and_skip_done(store):
    store.upsert_markets([
        binary("0xpol_big", category="politics", volume=50_000),
        binary("0xpol_small", category="politics", volume=9_000),
        binary("0xsport", category="sports", volume=6_000),
        binary("0xupdown", category="crypto", volume=99_000),
        binary("0xopen", category="crypto", volume=99_000, resolved=False),
        binary("0xtiny", category="crypto", volume=100),
        binary("0xold", category="crypto", volume=99_000, closed=T0 - timedelta(days=400)),
        binary("0xthree", category="crypto", volume=99_000, n=3),
    ], {"0xupdown": "updown_15m"})
    kw = dict(bucket=10800, min_volume=5_000, closed_since=T0 - timedelta(days=30), order="volume")
    tasks = store.price_tasks(**kw)
    assert [t.condition_id for t in tasks] == ["0xpol_big", "0xsport", "0xpol_small"]
    shuffled = store.price_tasks(**{**kw, "order": "random"})
    assert sorted(t.condition_id for t in shuffled) == sorted(t.condition_id for t in tasks)
    assert [t.category for t in shuffled] == ["politics", "sports", "politics"]  # still round-robin
    assert shuffled == store.price_tasks(**{**kw, "order": "random"})  # fixed order: resumable
    with pytest.raises(ValueError):
        store.price_tasks(**{**kw, "order": "alphabetical"})
    assert tasks[0].token_id == "0xpol_big-t0" and tasks[0].category == "politics"
    assert "0xupdown" in [t.condition_id for t in store.price_tasks(**kw, include_recurring=True)]
    assert len(store.price_tasks(**kw, limit=1)) == 1

    store.mark_price_fetch("0xpol_big-t0", "0xpol_big", 10800,
                           [PricePoint("0xpol_big-t0", T0, 0.4, 10800)])
    store.mark_price_fetch("0xsport-t0", "0xsport", 10800, [], error="HTTP 500")
    left = [t.condition_id for t in store.price_tasks(**kw)]
    assert left == ["0xpol_small", "0xsport"]  # errors are retried by default
    assert [t.condition_id for t in store.price_tasks(**kw, retry_errors=False)] == ["0xpol_small"]
    assert [t.condition_id for t in store.price_tasks(**{**kw, "bucket": 43200})][0] == "0xpol_big"


def test_prices_dedupe_inside_a_batch_and_across_runs(store):
    pts = [PricePoint("tok", T0, 0.40, 10800), PricePoint("tok", T0, 0.41, 10800),
           PricePoint("tok", T0, 1.0, 0), PricePoint("tok", T0 + timedelta(hours=3), 0.5, 10800)]
    assert store.upsert_prices(pts) == 3
    store.upsert_prices(pts)
    assert store.count("prices") == 3
    assert store.query("SELECT price FROM prices WHERE ts = ? AND bucket_seconds = 10800", [T0]) == [(0.41,)]


def test_leaderboard_snapshots_and_top_wallets(store):
    def entry(w: str, rank: int, pnl: float) -> LeaderboardEntry:
        return LeaderboardEntry(wallet=w, rank=rank, pnl_usd=pnl, volume_shares=1.0, time_period="all",
                                category="overall", sort_by="PNL")

    store.upsert_leaderboard([entry("0xold1", 1, 9.0)], date(2026, 12, 1))
    store.upsert_leaderboard([entry("0xb", 2, 5.0), entry("0xa", 1, 7.0), entry("0xc", 3, 1.0)], date(2026, 12, 11))
    assert store.top_wallets(2) == ["0xa", "0xb"]  # latest snapshot only, by rank
    assert store.top_wallets(5, time_period="week") == []
    assert store.count("leaderboard") == 4


def test_trades_have_a_stable_key(store):
    t = TradeRecord(wallet="0xw", token_id="tok", condition_id="0xc", side="BUY", price=0.5, shares=10.0, ts=T0,
                    tx_hash="0xhash")
    store.upsert_trades([t, t])
    store.upsert_trades([t, replace(t, shares=11.0)])
    assert store.count("trades") == 2


def test_run_state_round_trip_keeps_start_time(store):
    assert store.run_state("markets", "2025-01|vol>=1000") is None
    store.save_run("markets", "2025-01|vol>=1000", "running", cursor="c1", rows=100, pages=1, params={"a": 1})
    started = store.query("SELECT started_at, finished_at FROM collect_runs")[0]
    assert started[1] is None
    store.save_run("markets", "2025-01|vol>=1000", "done", rows=250, pages=3)
    st = store.run_state("markets", "2025-01|vol>=1000")
    assert (st.status, st.cursor, st.rows, st.pages) == ("done", None, 250, 3)
    again = store.query("SELECT started_at, finished_at FROM collect_runs")[0]
    assert again[0] == started[0] and again[1] is not None
    assert [r.unit for r in store.runs("markets")] == ["2025-01|vol>=1000"]


def test_reopening_restores_published_rate_for_exponent_two_fees(tmp_path):
    # Rows written before FeeSchedule had an exponent kept the linear rate matched at p = 0.5.
    path = tmp_path / "explorer.duckdb"
    s = ExplorerStore(path)
    s.con.execute(
        "INSERT INTO markets (condition_id, taker_fee_rate, fee_rate, fee_exponent) VALUES "
        "('old-crypto', 0.0625, 0.25, 2), ('sports', 0.03, 0.03, 1), ('no-fees', 0.0, NULL, NULL)"
    )
    s.close()
    with ExplorerStore(path) as again:
        rates = dict(again.query("SELECT condition_id, taker_fee_rate FROM markets"))
    assert rates == {"old-crypto": 0.25, "sports": 0.03, "no-fees": 0.0}
