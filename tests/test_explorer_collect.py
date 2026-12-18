"""Collectors and CLI, offline: fake APIs through httpx.MockTransport, a temporary store."""

from __future__ import annotations

import io
import json
from datetime import UTC, date, datetime

import httpx
import pytest

from pmidas.explorer import cli
from pmidas.explorer import collect as C
from pmidas.explorer.progress import Progress
from pmidas.explorer.store import ExplorerStore
from pmidas.venue.data_api import DataApiClient
from pmidas.venue.gamma import GammaClient
from pmidas.venue.parse import parse_market
from polymarket_fakes import ETH_1H, HAWKS, ZEC_5M, FakeApi, load, make_http, market_raw


@pytest.fixture
def store(tmp_path):
    s = ExplorerStore(tmp_path / "explorer.duckdb")
    yield s
    s.close()


def quiet() -> Progress:
    return Progress(out=io.StringIO(), status_file=None)


def this_month() -> date:
    return datetime.now(UTC).date().replace(day=1)


def test_month_windows_cover_since_to_today_plus_open_window():
    w = C.month_windows(date(2025, 1, 15), date(2025, 3, 2))
    assert [x[0] for x in w] == ["2025-01", "2025-02", "2025-03", "futuro"]
    assert w[0][1] == datetime(2025, 1, 15, tzinfo=UTC) and w[0][2] == datetime(2025, 2, 1, tzinfo=UTC)
    assert w[2][2] == datetime(2025, 4, 1, tzinfo=UTC)
    assert w[3][1] == datetime(2025, 4, 1, tzinfo=UTC) and w[3][2] is None
    dec = C.month_windows(date(2025, 12, 1), date(2025, 12, 31))
    assert dec[0][2] == datetime(2026, 1, 1, tzinfo=UTC)


def test_run_parallel_reports_errors_per_item():
    def fn(x: int) -> int:
        if x == 3:
            raise ValueError("boom")
        return x * 2

    out = {item: (res, exc) for item, res, exc in C.run_parallel(range(6), fn, workers=2)}
    assert out[2] == (4, None) and isinstance(out[3][1], ValueError) and len(out) == 6


# ---------------------------------------------------------------------------------- markets


def _gamma_two_pages(stale: bool = False) -> FakeApi:
    page1 = {"markets": [market_raw(HAWKS), market_raw(ZEC_5M)], "next_cursor": "c2"}
    page2 = {"markets": [market_raw(ETH_1H)], "next_cursor": None}

    def keyset(req: httpx.Request):
        cur = req.url.params.get("after_cursor")
        if cur == "c2" and stale:
            return httpx.Response(422, json={"error": "invalid cursor"})
        return page2 if cur == "c2" else page1

    return FakeApi({("GET", "/markets/keyset"): keyset})


def test_collect_markets_resumes_from_saved_cursor(store):
    api = _gamma_two_pages()
    gamma = GammaClient(make_http(api))
    since = this_month()  # windows: this month + "futuro"
    n = C.collect_markets(store, gamma, quiet(), since=since, max_pages=1, workers=2)
    assert n == 4  # first page of each window
    states = {s.unit.split("|")[0]: s for s in store.runs("markets")}
    assert {s.status for s in states.values()} == {"running"} and {s.cursor for s in states.values()} == {"c2"}
    first = api.requests[0].url.params
    assert first["closed"] == "true" and first["volume_num_min"] == "1000" and "after_cursor" not in first

    api.requests.clear()
    C.collect_markets(store, gamma, quiet(), since=since, workers=2)
    assert all(r.url.params.get("after_cursor") == "c2" for r in api.requests)  # resumed, not restarted
    assert {s.status for s in store.runs("markets")} == {"done"}
    assert {s.rows for s in store.runs("markets")} == {3}
    api.requests.clear()
    C.collect_markets(store, gamma, quiet(), since=since, workers=2)
    assert api.requests == []  # finished minutes ago: not read again until REREAD_AFTER
    C.collect_markets(store, gamma, quiet(), since=since, workers=2, refresh=True)
    assert len(api.requests) == 4
    kinds = dict(store.query("SELECT slug, recurring_kind FROM markets"))
    assert kinds == {HAWKS: None, ZEC_5M: "updown_5m", ETH_1H: "updown_1h"}
    assert store.count("events") >= 1


def test_collect_markets_drops_a_stale_cursor(store):
    gamma = GammaClient(make_http(_gamma_two_pages(stale=True)))
    since = this_month()
    C.collect_markets(store, gamma, quiet(), since=since, max_pages=1, workers=1)
    C.collect_markets(store, gamma, quiet(), since=since, workers=1)
    for s in store.runs("markets"):
        assert s.status == "error" and s.cursor is None and s.rows == 0  # next run starts the month over


# ----------------------------------------------------------------------------------- prices


def test_collect_prices_fetches_each_token_once(store):
    hawks = parse_market(market_raw(HAWKS))
    store.upsert_markets([hawks, parse_market(market_raw(ZEC_5M))], {parse_market(market_raw(ZEC_5M)).condition_id: "updown_5m"})
    api = FakeApi({("GET", "/v2/prices-history"): load("data_prices_history.json")})
    data = DataApiClient(make_http(api))
    pts = C.collect_prices(store, data, quiet(), min_volume=5000, since=date(2025, 1, 1))
    assert pts == 6 and store.count("prices") == 6
    assert [r.url.params["token_id"] for r in api.requests] == [hawks.token_ids[0]]  # not the up/down market
    assert store.query("SELECT status, n_points FROM price_fetches") == [("ok", 6)]
    assert store.query("SELECT count(*) FROM prices WHERE bucket_seconds = 0") == [(1,)]
    api.requests.clear()
    assert C.collect_prices(store, data, quiet(), min_volume=5000, since=date(2025, 1, 1)) == 0
    assert api.requests == []


def test_collect_prices_records_api_errors_and_goes_on(store):
    store.upsert_markets([parse_market(market_raw(HAWKS))])
    api = FakeApi({("GET", "/v2/prices-history"): httpx.Response(400, json={"error": "bad token"})})
    C.collect_prices(store, DataApiClient(make_http(api)), quiet(), since=date(2025, 1, 1))
    assert store.query("SELECT status FROM price_fetches") == [("error",)]


# ---------------------------------------------------------------------------- boards, wallets


def _data_fake() -> FakeApi:
    def positions(req: httpx.Request):
        if req.url.params.get("cursor"):
            return {"data": [], "pagination": {"has_more": False, "next_cursor": None}}
        return load("data_positions_closed.json")

    def trades(req: httpx.Request):
        if req.url.params.get("cursor"):
            return {"data": [], "pagination": {"has_more": False, "next_cursor": None}}
        return load("data_trades.json")

    return FakeApi({
        ("GET", "/v2/leaderboard"): load("data_leaderboard.json"),
        ("GET", "/v2/user-pnl"): load("data_user_pnl.json"),
        ("GET", "/v2/positions"): positions,
        ("GET", "/v2/trades"): trades,
    })


def test_collect_leaderboard_is_done_once_per_day(store):
    api = _data_fake()
    data = DataApiClient(make_http(api))
    n = C.collect_leaderboard(store, data, quiet(), periods=("all", "week"), categories=("overall", "combos"),
                              sorts=("PNL", "VOLUME"), depth=3, deep_depth=3)
    assert n == 3 * 6  # 2 periods x 2 categories x 2 sorts, minus combos/VOLUME (no such board)
    assert len(api.requests) == 6
    api.requests.clear()
    C.collect_leaderboard(store, data, quiet(), periods=("all", "week"), categories=("overall", "combos"),
                          sorts=("PNL", "VOLUME"), depth=3, deep_depth=3)
    assert api.requests == []


def test_collect_wallets_and_trades_for_top_wallets(store):
    api = _data_fake()
    data = DataApiClient(make_http(api))
    n = C.collect_wallets(store, data, quiet(), top=2, workers=2)  # fetches the board itself first
    wallets = store.top_wallets(2)
    assert len(wallets) == 2 and n == 2 * 2
    assert store.count("wallet_pnl") >= 3
    rows = store.query("SELECT DISTINCT wallet FROM wallet_positions ORDER BY 1")
    assert [r[0] for r in rows] == sorted(wallets)  # stored under the ranked wallet
    assert {s.status for s in store.runs("wallet")} == {"done"}
    before = len(api.requests)
    C.collect_wallets(store, data, quiet(), top=2)
    assert len(api.requests) == before  # nothing left to do
    assert C.collect_trades(store, data, quiet(), top=2, max_trades=10) == 4  # 2 fills under each ranked wallet
    assert api.calls("/v2/trades")[0].url.params["taker_only"] == "false"


def test_summary_counts_tables(store):
    store.upsert_markets([parse_market(market_raw(HAWKS))])
    s = C.summary(store)
    assert s["tablas"]["markets"] == 1 and s["tablas"]["outcomes"] == 2


# --------------------------------------------------------------------------------------- cli


def test_cli_status_on_an_empty_store(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_setup_logging", lambda verbose: None)  # keep logs/explorer.log clean
    db = tmp_path / "s.duckdb"
    ExplorerStore(db).close()
    assert cli.main(["--db", str(db), "status"]) == 0
    out = capsys.readouterr().out
    assert "markets" in out or "mercados" in out


def test_cli_parser_defaults():
    args = cli.build_parser().parse_args(["collect", "all"])
    assert args.what == "all" and args.market_min_volume == 1000 and args.price_min_volume == 5000
    assert args.bucket == 10800 and args.top == 400
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["collect", "everything"])


def test_status_file_is_per_store(tmp_path):
    from pmidas.explorer.progress import STATUS_FILE, status_file_for
    from pmidas.explorer.store import DEFAULT_DB

    assert status_file_for(DEFAULT_DB) == STATUS_FILE
    other = status_file_for(tmp_path / "x.duckdb")
    assert other != STATUS_FILE and other.parent == tmp_path
    p = Progress(out=io.StringIO(), status_file=other)
    p.stage("prueba", total=2, unit="cosas")
    p.update(2, "listo")
    assert json.loads(other.read_text(encoding="utf-8"))["hechos"] == 2
