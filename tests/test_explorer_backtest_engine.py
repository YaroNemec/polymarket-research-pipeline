"""Backtest engine: fills, settlement, a known edge recovered, a zero edge losing the costs,
metrics, the StrategyCard and the JSON shared with the report."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from pmidas.explorer.backtest import BacktestParams, card, load_data, metrics, run_backtest, save
from pmidas.explorer.backtest.broker import BacktestBroker
from pmidas.explorer.backtest.market_data import HistoricalMarketData
from pmidas.models import PlannedOrder
from test_explorer_backtest import (D0, DAY, OLD, H, SEEN, add_market, add_prices, flat, make_store,  # noqa: F401
                                    spy_params)


@pytest.fixture
def store(tmp_path):
    s = make_store(tmp_path)
    yield s
    s.close()


def staggered(store, n: int, losers: set[int], *, price: float = 0.90, fee_type="sports_fees_v3", rate=0.05):
    """n markets, one every 4 h, each open 2 days at a flat price; `losers` resolve No."""
    for i in range(n):
        start = D0 + 4 * H * i
        tok = add_market(store, f"m{i:03d}", start=start, end=start + 2 * DAY, payout_yes=0.0 if i in losers else 1.0,
                         fee_type=fee_type, taker_rate=rate, category="weather")
        add_prices(store, tok, flat(start, start + 2 * DAY, price))
    return D0, D0 + 4 * H * n + 3 * DAY


# ------------------------------------------------------------------------- edge recovery


def _taker_run(store, wins: int, n: int = 120):
    start, end = staggered(store, n, set(range(n - wins)))
    data = load_data(store, start, end)
    res = run_backtest(data, spy_params(start, end, execution="taker", capital=2_000.0,
                                        leaf_params={"fair": 0.97, "min_edge": 0.02}))
    return data, res


def test_a_known_edge_is_recovered(store):
    """Favorites at 0.90 that win 116/120 (96.7%): buying at the 0.91 ask plus the 5% sports fee
    must earn (0.967 / 0.9141 - 1) per dollar."""
    data, res = _taker_run(store, wins=116)
    m = metrics(res, data)
    allin = 0.91 + 0.05 * 0.91 * 0.09
    assert m["posiciones"] == 120 and m["eventos"] == 120
    assert all(f.kind == "taker" and f.price == pytest.approx(0.91) for f in res.fills)
    assert m["comisiones_usd"] > 0
    assert m["ventaja_por_dolar"]["value"] == pytest.approx(116 / 120 / allin - 1, abs=0.002)
    assert m["pnl_usd"] > 0 and m["posiciones_abiertas_al_final"] == 0


def test_a_zero_edge_market_loses_the_spread_and_the_fees(store):
    """Price 0.90 and 90% wins: the only result is the half-spread plus the taker fee."""
    data, res = _taker_run(store, wins=108)
    m = metrics(res, data)
    allin = 0.91 + 0.05 * 0.91 * 0.09
    assert m["ventaja_por_dolar"]["value"] == pytest.approx(0.90 / allin - 1, abs=0.002)  # about -1.5%
    shares = sum(f.shares for f in res.fills)
    assert m["pnl_usd"] == pytest.approx(-shares * (allin - 0.90), rel=0.02)
    assert m["ventaja_por_dolar"]["ci_high"] < 0.05  # nothing to see


def test_negrisk_and_event_siblings_count_as_one_event(store):
    for cid, ev, nr in (("a", "e1", None), ("b", "e1", None), ("c", "e2", "nr1"), ("d", "e3", "nr1")):
        tok = add_market(store, cid, start=D0, end=D0 + 2 * DAY, event_id=ev, neg_risk_id=nr, payout_yes=0.0)
        add_prices(store, tok, flat(D0, D0 + 2 * DAY, 0.9))
    data = load_data(store, D0, D0 + 4 * DAY)
    res = run_backtest(data, spy_params(D0, D0 + 4 * DAY, execution="taker", max_event_usd=200, max_total_usd=1000,
                                        leaf_params={"fair": 0.97}))
    m = metrics(res, data)
    assert m["posiciones"] == 4 and m["eventos"] == 2


# ------------------------------------------------------------------------------ maker fills


def test_maker_bid_fills_only_when_a_later_price_goes_through_it(store):
    tok = add_market(store, "mk", start=D0 - DAY, end=D0 + 5 * DAY, payout_yes=1.0)
    path = flat(D0 - DAY, D0 + DAY, 0.93) + [(D0 + DAY, 0.925), (D0 + DAY + 3 * H, 0.93), (D0 + DAY + 6 * H, 0.92)]
    path += flat(D0 + DAY + 9 * H, D0 + 5 * DAY, 0.95)
    add_prices(store, tok, path)
    data = load_data(store, D0, D0 + 6 * DAY)
    res = run_backtest(data, spy_params(D0, D0 + 6 * DAY, leaf_params={"fair": 0.97}))
    assert res.fills, "the dip to 0.92 goes through a 0.93 bid by one tick"
    first = res.fills[0]
    assert first.kind == "maker" and first.price == pytest.approx(0.93) and first.fee == 0.0
    assert first.t == D0 + DAY + 9 * H  # the 0.92 bucket (06:00-09:00) is known at 09:00, not before
    m = metrics(res, data)
    assert m["pnl_usd"] == pytest.approx(sum(f.shares for f in res.fills) * 0.07, abs=1e-6)


def test_no_fill_in_the_placing_step_nor_from_a_bucket_that_started_before_the_order(store):
    """Old 12 h data: the 12:00 bucket (known at 24:00) covers trading before an order placed at 18:00."""
    tok = add_market(store, "q", start=OLD - DAY, end=OLD + 5 * DAY)
    add_prices(store, tok, [(OLD - 12 * H, 0.93), (OLD, 0.93), (OLD + 12 * H, 0.80), (OLD + 24 * H, 0.80)])
    md = HistoricalMarketData(load_data(store, OLD - DAY, OLD + 5 * DAY))
    broker = BacktestBroker(md, cash=100.0)
    md.set_now(OLD + 18 * H)
    broker.portfolio()
    r = broker.place(PlannedOrder(tok, "q", "BUY", 0.92, 10.0, strategy="t"))
    assert r.ok and r.status == "live"
    broker.advance(OLD + 18 * H)
    md.set_now(OLD + 24 * H)
    broker.portfolio()
    assert broker.fills == []  # 0.80 at 12:00 was traded before the order existed
    md.set_now(OLD + 36 * H)
    broker.portfolio()
    assert len(broker.fills) == 1 and broker.fills[0].price == pytest.approx(0.92)


def test_capital_stays_locked_until_the_resolution_delay(store):
    closed = D0 + 2 * DAY
    tok = add_market(store, "lk", start=D0 - DAY, end=closed, payout_yes=1.0)
    add_prices(store, tok, flat(D0 - DAY, closed, 0.5))
    md = HistoricalMarketData(load_data(store, D0, D0 + 5 * DAY), resolution_delay=6 * H)
    broker = BacktestBroker(md, cash=100.0)
    md.set_now(D0)
    broker.place(PlannedOrder(tok, "lk", "BUY", 0.52, 10.0, post_only=False, time_in_force="FAK"))
    assert broker.ledger.cash == pytest.approx(100 - 10 * 0.51)
    md.set_now(closed + 5 * H)
    broker.portfolio()
    assert broker.ledger.cash == pytest.approx(100 - 10 * 0.51) and not broker.settlements
    md.set_now(closed + 6 * H)
    broker.portfolio()
    assert broker.ledger.cash == pytest.approx(100 - 5.1 + 10.0) and broker.settlements[0].payout == 1.0


def test_split_resolution_pays_half(store):
    tok = add_market(store, "half", start=D0 - DAY, end=D0 + DAY, payout_yes=0.5)
    add_prices(store, tok, flat(D0 - DAY, D0 + DAY, 0.5))
    md = HistoricalMarketData(load_data(store, D0, D0 + 3 * DAY), resolution_delay=H)
    broker = BacktestBroker(md, cash=100.0)
    md.set_now(D0)
    broker.place(PlannedOrder("half-n", "half", "BUY", 0.52, 10.0, post_only=False, time_in_force="FAK"))
    md.set_now(D0 + 2 * DAY)
    broker.portfolio()
    assert broker.settlements[0].payout == 0.5 and broker.ledger.cash == pytest.approx(100 - 5.1 + 5.0)


# --------------------------------------------------------------------- live path, demo leaf


def test_the_demo_leaf_runs_unchanged_through_the_live_path(store):
    """The real demo leaf, the real Kelly trunk, planner, risk and executor: post-only bids."""
    tok = add_market(store, "dm", start=D0 - DAY, end=D0 + 2 * DAY, payout_yes=1.0, category="politics")
    add_prices(store, tok, flat(D0 - DAY, D0 + DAY, 0.93) + flat(D0 + DAY, D0 + 2 * DAY, 0.91))
    data = load_data(store, D0, D0 + 3 * DAY)
    res = run_backtest(data, BacktestParams(leaf="demo_near_certainty", start=D0, end=D0 + 3 * DAY))
    assert not res.validated and res.counters["señales"] > 0 and res.counters["órdenes_enviadas"] > 0
    assert res.fills and all(f.kind == "maker" for f in res.fills)
    assert res.final_equity > 1000.0


def test_drawdown_guard_can_be_turned_on(store):
    start, end = staggered(store, 30, set(range(30)))  # every favorite loses
    data = load_data(store, start, end)
    off = run_backtest(data, spy_params(start, end, execution="taker", leaf_params={"fair": 0.97}))
    on = run_backtest(data, spy_params(start, end, execution="taker", max_drawdown_pct=5.0, leaf_params={"fair": 0.97}))
    assert on.counters["halt"] == 1
    assert len(on.fills) < len(off.fills)


# ------------------------------------------------------------------------- card and JSON


def test_card_and_json_follow_the_shared_format(store, tmp_path):
    start, end = staggered(store, 40, {0, 1})
    data = load_data(store, start, end)
    res = run_backtest(data, spy_params(start, end, execution="taker", leaf_params={"fair": 0.97}))
    m = metrics(res, data)
    c = card(res, data, m, in_sample=False)
    assert c.lens == "backtest" and c.events == 40 and c.trades == len(res.fills)
    assert c.verdict in ("prometedora", "dudosa", "descartada")
    assert any("VALIDATED" in x for x in c.caveats)
    path = save("spy", params=res.params.describe(), cards=[c], metrics_=m, snapshot_time=None, out_dir=tmp_path)
    assert path.parent == tmp_path and path.name.startswith("spy_") and path.suffix == ".json"

    def no_nan(x):
        raise ValueError(f"constante no válida en JSON: {x}")

    doc = json.loads(path.read_text(encoding="utf-8"), parse_constant=no_nan)
    assert set(doc) == {"snapshot_time", "generated_at", "source", "params", "cards", "metrics"}
    assert doc["source"] == "backtest" and doc["snapshot_time"] is None
    assert doc["cards"][0]["edge_per_dollar"]["n"] == 40
    assert doc["metrics"]["eventos"] == 40 and isinstance(doc["metrics"]["ventaja_por_dolar"]["value"], float)


def test_verdict_is_conservative():
    from pmidas.explorer.backtest.metrics import verdict
    from pmidas.explorer.stats import Estimate

    good = Estimate(0.03, 0.01, 0.05, 100)
    assert verdict(good, 100, in_sample=False) == "prometedora"
    assert verdict(good, 100, in_sample=True) == "dudosa"
    assert verdict(good, 10, in_sample=False) == "dudosa"
    assert verdict(Estimate(-0.03, -0.05, -0.01, 100), 100, in_sample=True) == "descartada"
