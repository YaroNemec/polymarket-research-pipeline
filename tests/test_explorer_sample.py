"""Random control sample: design (pure), collection against a fake API, and loading with weights."""

from __future__ import annotations

import copy
import io
import math
from datetime import UTC, date, datetime

import httpx
import pandas as pd
import pytest

from pmidas.explorer import sample as S
from pmidas.explorer.jobs import Deadline
from pmidas.explorer.progress import Progress
from pmidas.explorer.store import ExplorerStore
from pmidas.venue.data_api import DataApiClient
from pmidas.venue.parse import parse_market
from polymarket_fakes import HAWKS, FakeApi, load, make_http, market_raw

WALLETS = [f"0x{i:040x}" for i in range(1, 13)]


def quiet() -> Progress:
    return Progress(out=io.StringIO(), status_file=None)


def test_allocate_is_sqrt_proportional_with_floor_and_cap():
    alloc = S.allocate({"sports|07": 10_000, "weather|07": 100, "tiny|07": 1}, total=111, min_per=2)
    assert alloc["sports|07"] == 100 and alloc["weather|07"] == 10
    assert alloc["tiny|07"] == 1  # never more than the stratum holds


def test_pick_markets_and_draw_order_are_reproducible():
    frame = [(f"c{i}", "a|2026-07" if i % 3 else "b|2026-08", None, 1000.0) for i in range(60)]
    s1, p1 = S.pick_markets(frame, 10, seed=4)
    s2, p2 = S.pick_markets(list(reversed(frame)), 10, seed=4)
    assert p1 == p2 and s1 == s2
    assert sum(n for _, n in s1.values()) == len(p1)
    order = S.draw_order(["x", "y", "z", "x"], seed=1)
    assert sorted(order) == ["x", "y", "z"] and order == S.draw_order(["z", "y", "x"], seed=1)


def test_inclusion_probability_matches_the_formula():
    k = pd.DataFrame({"wallet": ["a", "a", "b"], "stratum": ["s1|2026-07", "s2|2026-08", "s1|2026-07"],
                      "k": [2, 1, 1], "month": ["2026-07", "2026-08", "2026-07"]})
    pi = S.inclusion_probability(k, {"s1|2026-07": 0.1, "s2|2026-08": 0.5})
    assert pi["a"] == pytest.approx(1 - 0.9**2 * 0.5)
    assert pi["b"] == pytest.approx(0.1)
    # b only saw July; with August missing it gets July's rate once more.
    pi = S.inclusion_probability(k, {"s1|2026-07": 0.1, "s2|2026-08": 0.5}, {"b": (["2026-07"], 1)})
    assert pi["b"] == pytest.approx(1 - 0.9**2)


# ------------------------------------------------------------------------- fake world


def _markets() -> list:
    out = []
    for i in range(6):
        raw = market_raw(HAWKS)
        raw["conditionId"] = f"0x{i:064x}"
        raw["slug"] = f"m{i}"
        raw["closedTime"] = f"2026-0{7 + i % 2}-1{i}T10:00:00Z"
        raw["feesEnabled"] = True
        raw["feeSchedule"] = {"rate": 0.05, "exponent": 1, "takerOnly": True}
        out.append(parse_market(raw))
    return out


def _position(wallet: str, cid: str, status: str, pnl: float, ts: int) -> dict:
    row = copy.deepcopy(load("data_positions_closed.json")["data"][0])
    row.update(proxy_wallet=wallet, condition_id=cid, token_id=f"{cid}-{wallet[-4:]}", status=status,
               realized_pnl=pnl, total_pnl=pnl, avg_price=0.5, total_size=20.0, first_entry_at=ts - 86400,
               last_event_at=ts)
    return row


def _trade(wallet: str, cid: str, ts: int) -> dict:
    row = copy.deepcopy(load("data_trades.json")["data"][0])
    row.update(proxy_wallet=wallet, condition_id=cid, timestamp=ts, transaction_hash=f"0x{ts:x}{wallet[-3:]}")
    return row


def _api(markets: list) -> FakeApi:
    cids = [m.condition_id for m in markets]
    july = int(datetime(2026, 7, 15, tzinfo=UTC).timestamp())

    def positions(req: httpx.Request):
        user, cond, status = (req.url.params.get(k) for k in ("user", "condition", "status"))
        if cond and not user:  # holders of one market: wallets i and i+1
            i = cids.index(cond)
            rows = [_position(WALLETS[j], cond, status or "CLOSED", 1.0, july) for j in (2 * i, 2 * i + 1)]
            return {"data": rows if status == "CLOSED" else [], "pagination": {"next_cursor": None}}
        if status == "OPEN":
            return {"data": [], "pagination": {"next_cursor": None}}
        j = WALLETS.index(user)
        rows = [_position(user, cids[(j // 2 + d) % len(cids)], "CLOSED", 2.0 - d, july + d * 40 * 86400)
                for d in range(3)]
        return {"data": rows, "pagination": {"next_cursor": None}}

    def trades(req: httpx.Request):
        user, cond = req.url.params.get("user"), req.url.params.get("condition")
        if cond:
            i = cids.index(cond)
            return {"data": [_trade(WALLETS[(2 * i + 2) % len(WALLETS)], cond, july)],
                    "pagination": {"next_cursor": None}}
        return {"data": [_trade(user, cids[0], july + 7)], "pagination": {"next_cursor": None}}

    return FakeApi({("GET", "/v2/positions"): positions, ("GET", "/v2/trades"): trades,
                    ("GET", "/v2/user-pnl"): load("data_user_pnl.json")})


@pytest.fixture
def world(tmp_path):
    main_path = tmp_path / "explorer.duckdb"
    markets = _markets()
    with ExplorerStore(main_path) as main:
        main.upsert_markets(markets)
    sample = S.open_sample(tmp_path / "explorer_sample.duckdb")
    yield main_path, sample, markets, tmp_path
    sample.close()


def test_collect_pool_draw_and_wallets_end_to_end(world):
    main_path, sample, markets, tmp_path = world
    data = DataApiClient(make_http(_api(markets)))
    n = S.build_frame(sample, main_path, date(2026, 7, 1), date(2026, 9, 1), n_markets=4, seed=1, min_per=2,
                      progress=quiet())
    assert n == 4
    frame = dict(sample.query("SELECT stratum, f FROM sample_frame"))
    assert set(frame) == {"sports|2026-07", "sports|2026-08"} and all(0 < f <= 1 for f in frame.values())
    assert S.build_frame(sample, main_path, date(2026, 7, 1), date(2026, 9, 1), 99, 1, 2, quiet()) == 4  # kept
    assert S.collect_pool(sample, data, quiet(), workers=2, max_trade_pages=2, deadline=Deadline(None))
    pool = S.ensure_draw(sample, seed=1, progress=quiet())
    assert pool == sample.query("SELECT count(DISTINCT wallet) FROM sample_pool")[0][0] and pool >= 8
    order_before = sample.query("SELECT wallet, draw_order FROM sample_wallets ORDER BY draw_order")
    assert S.ensure_draw(sample, seed=99, progress=quiet()) == pool  # the draw is fixed once
    assert sample.query("SELECT wallet, draw_order FROM sample_wallets ORDER BY draw_order") == order_before
    done = S.collect_wallets(sample, data, quiet(), target=5, workers=2, max_positions=100, max_trades=50,
                             deadline=Deadline(None))
    assert done == 5
    first5 = {w for w, o in order_before if o < 5}
    assert {r[0] for r in sample.query("SELECT wallet FROM sample_wallets WHERE status = 'done'")} == first5
    assert sample.query("SELECT count(DISTINCT wallet) FROM wallet_positions")[0][0] == 5
    assert S.publish_copy(sample)
    sample.close()

    with ExplorerStore(main_path, read_only=True) as main:
        loaded = S.load_sample(main, tmp_path / "explorer_sample.duckdb", end_month="2026-11")
    pos = loaded["positions"]
    assert set(pos["wallet"]) == first5
    assert set(pos["month"]) <= {"2026-07", "2026-08"}  # market closing month, not the position's last event
    assert (pos["fee_rate"] == 0.05).all()
    w = loaded["weights"]
    assert set(w.index) == first5 and (w > 1).all()
    # A wallet that traded more frame markets is more likely to be drawn: smaller weight.
    assert math.isfinite(w.sum()) and w.sum() >= pool


def test_a_cut_open_list_shortens_the_covered_window(world, monkeypatch):
    """The OPEN list holds unredeemed resolved positions (mostly losers). When it hits its cap,
    months older than its oldest row would keep winners and miss losers: they leave the window."""
    main_path, sample, markets, tmp_path = world
    api = _api(markets)
    base = api.routes[("GET", "/v2/positions")]
    late = int(datetime(2026, 8, 24, tzinfo=UTC).timestamp())

    def positions(req: httpx.Request):
        if req.url.params.get("user") and req.url.params.get("status") == "OPEN":
            row = _position(req.url.params["user"], markets[0].condition_id, "REDEEMABLE", -10.0, late)
            return {"data": [row], "pagination": {"next_cursor": None}}
        return base(req)

    api.routes[("GET", "/v2/positions")] = positions
    monkeypatch.setattr(S, "OPEN_CAP", 1)
    data = DataApiClient(make_http(api))
    S.build_frame(sample, main_path, date(2026, 7, 1), date(2026, 9, 1), n_markets=4, seed=1, min_per=2,
                  progress=quiet())
    S.collect_pool(sample, data, quiet(), workers=2, max_trade_pages=2, deadline=Deadline(None))
    S.ensure_draw(sample, seed=1, progress=quiet())
    S.collect_wallets(sample, data, quiet(), target=3, workers=1, max_positions=100, max_trades=50,
                      deadline=Deadline(None))
    S.publish_copy(sample)
    sample.close()
    with ExplorerStore(main_path, read_only=True) as main:
        loaded = S.load_sample(main, tmp_path / "explorer_sample.duckdb", end_month="2026-11")
    assert set(loaded["start_month"].values()) == {"2026-09"}
