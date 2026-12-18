from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import near_market, order

from pmidas.core.risk import RiskLimits, RiskState, evaluate, load_state, read_switch, save_state
from pmidas.models import PlannedOrder, Portfolio, Position, Snapshot
from pmidas.venue.fake import FAKE_NOW, make_book

LIM = RiskLimits(max_order_usd=10, max_market_usd=25, max_event_usd=50, max_total_usd=200,
                 max_daily_loss_usd=20, max_drawdown_pct=20, max_orders_per_run=20, min_edge=0.02)
FAIR = {"c1-Y": 0.70, "c2-Y": 0.70, "c3-Y": 0.70}


def world(*, cash=1000.0, positions=None, orders=(), hours=10.0, book_age_s=0.0):
    ts = FAKE_NOW - timedelta(seconds=book_age_s)
    markets = {c: near_market(c, hours=hours, event_id="e1" if c != "c3" else "e2") for c in ("c1", "c2", "c3")}
    books = {f"{c}-Y": make_book(f"{c}-Y", bids=[(0.49, 100)], asks=[(0.52, 100)], ts=ts) for c in markets}
    return Snapshot(FAKE_NOW, markets, books, Portfolio(cash, positions or {}, tuple(orders), FAKE_NOW))


def buy(cid="c1", shares=10.0, price=0.50):
    return PlannedOrder(f"{cid}-Y", cid, "BUY", price, shares, strategy="s")


def sell(cid="c1", shares=10.0, price=0.53):
    return PlannedOrder(f"{cid}-Y", cid, "SELL", price, shares, strategy="s")


def test_clean_order_passes():
    r = evaluate([buy()], world(), limits=LIM, state=RiskState(), fair=FAIR)
    assert not r.verdict.halt and len(r.verdict.allowed) == 1


def test_kill_and_halt_stop_everything():
    r = evaluate([buy()], world(), limits=LIM, state=RiskState(), fair=FAIR, kill="prueba")
    assert r.verdict.halt and not r.verdict.allowed and "KILL" in r.verdict.reason
    r = evaluate([buy()], world(), limits=LIM, state=RiskState(), fair=FAIR, halt="manual")
    assert r.verdict.halt and "HALT" in r.verdict.reason and r.write_halt is None


def test_drawdown_from_peak_writes_halt():
    state = RiskState(peak_equity=1500.0, day=FAKE_NOW.date().isoformat(), day_start_equity=1000.0)
    r = evaluate([buy()], world(cash=1000.0), limits=LIM, state=state, fair=FAIR)
    assert r.verdict.halt and r.write_halt and "drawdown" in r.verdict.reason
    assert r.drawdown_pct == pytest.approx(33.33, abs=0.01)


def test_daily_loss_halts_without_file():
    state = RiskState(peak_equity=1030.0, day=FAKE_NOW.date().isoformat(), day_start_equity=1025.0)
    r = evaluate([buy()], world(cash=1000.0), limits=LIM, state=state, fair=FAIR)
    assert r.verdict.halt and "pérdida del día" in r.verdict.reason and r.write_halt is None


def test_new_day_resets_daily_start():
    state = RiskState(peak_equity=1000.0, day="2026-12-10", day_start_equity=1100.0)
    r = evaluate([buy()], world(cash=1000.0), limits=LIM, state=state, fair=FAIR)
    assert not r.verdict.halt and r.state.day_start_equity == 1000.0


def test_corrupt_state_fails_closed(tmp_path):
    p = tmp_path / "risk.json"
    p.write_text("{no es json", encoding="utf-8")
    st = load_state(p)
    assert st.corrupt
    r = evaluate([buy()], world(), limits=LIM, state=st, fair=FAIR)
    assert r.verdict.halt
    save_state(p, r.state, now=FAKE_NOW)
    assert p.read_text(encoding="utf-8") == "{no es json"  # never overwritten


def test_state_roundtrip(tmp_path):
    p = tmp_path / "risk.json"
    assert load_state(p) == RiskState()
    save_state(p, RiskState(1200.0, "2026-12-11", 1100.0), now=FAKE_NOW)
    assert load_state(p) == RiskState(1200.0, "2026-12-11", 1100.0)


def test_market_cap_trims_then_blocks():
    pos = {"c1-Y": Position("c1-Y", "c1", 40, 0.5)}  # 40 * mid 0.505 = 20.20 already in c1
    w = world(positions=pos)
    r = evaluate([buy(shares=19.0)], w, limits=LIM, state=RiskState(), fair=FAIR)
    (o,) = r.verdict.allowed
    assert o.notional_usd <= 25 - 20.20 + 1e-6 and o.shares == 9.6
    assert any("recortada" in n for n in r.notes)
    r = evaluate([buy(shares=19.0), buy(shares=19.0)], w, limits=LIM, state=RiskState(), fair=FAIR)
    assert len(r.verdict.allowed) == 1 and "tope por mercado" in r.verdict.blocked[0][1]


def test_event_and_total_caps():
    from dataclasses import replace

    lim = replace(LIM, max_event_usd=20)
    orders = [buy("c1", 19.0), buy("c2", 19.0), buy("c2", 19.0)]  # c1 and c2 share event e1
    r = evaluate(orders, world(), limits=lim, state=RiskState(), fair=FAIR)
    assert sum(o.notional_usd for o in r.verdict.allowed) <= 20 + 1e-6 and len(r.verdict.allowed) == 2
    assert any("evento" in why for _, why in r.verdict.blocked) or any("evento" in n for n in r.notes)
    lim = replace(LIM, max_total_usd=11, max_event_usd=11, max_market_usd=11, max_daily_loss_usd=5)
    r = evaluate([buy("c1", 19.0), buy("c3", 19.0)], world(), limits=lim, state=RiskState(), fair=FAIR)
    assert sum(o.notional_usd for o in r.verdict.allowed) <= 11 + 1e-6
    assert any("tope total" in why for _, why in r.verdict.blocked)


def test_free_cash_respected_and_cancels_release():
    mine = order("o1", "c1-Y", "BUY", 0.20, 50)  # reserves $10
    w = world(cash=12.0, orders=[mine])
    r = evaluate([buy(shares=19.0)], w, limits=LIM, state=RiskState(), fair=FAIR)
    assert not r.verdict.allowed and "efectivo libre" in r.verdict.blocked[0][1]  # $2 free: under 5 shares
    r = evaluate([buy(shares=19.0)], w, limits=LIM, state=RiskState(), fair=FAIR, cancels=["o1"])
    assert r.verdict.allowed and r.verdict.allowed[0].shares == 19.0


def test_stale_book_and_closing_market_blocked():
    r = evaluate([buy()], world(book_age_s=600), limits=LIM, state=RiskState(), fair=FAIR)
    assert not r.verdict.allowed and "viejo" in r.verdict.blocked[0][1]
    r = evaluate([buy()], world(hours=0.2), limits=LIM, state=RiskState(), fair=FAIR)
    assert not r.verdict.allowed


def test_edge_and_fair_required():
    r = evaluate([buy(price=0.69)], world(), limits=LIM, state=RiskState(), fair=FAIR)
    assert not r.verdict.allowed  # 0.70 - 0.69 < 0.02
    r = evaluate([buy()], world(), limits=LIM, state=RiskState(), fair={})
    assert not r.verdict.allowed


def test_post_only_crossing_and_order_cap():
    r = evaluate([buy(price=0.52)], world(), limits=LIM, state=RiskState(), fair=FAIR)
    assert not r.verdict.allowed
    r = evaluate([buy(shares=30.0)], world(), limits=LIM, state=RiskState(), fair=FAIR)
    assert not r.verdict.allowed  # $15 > $10 per order


def test_sells_need_free_shares():
    pos = {"c1-Y": Position("c1-Y", "c1", 10, 0.4)}
    resting = order("o9", "c1-Y", "SELL", 0.60, 6)
    r = evaluate([sell(shares=10)], world(positions=pos, orders=[resting]), limits=LIM, state=RiskState(), fair=FAIR)
    assert not r.verdict.allowed
    r = evaluate([sell(shares=10)], world(positions=pos, orders=[resting]), limits=LIM, state=RiskState(),
                 fair=FAIR, cancels=["o9"])
    assert r.verdict.allowed


def test_max_orders_per_run():
    from dataclasses import replace

    lim = replace(LIM, max_orders_per_run=2)
    r = evaluate([buy("c1", 6), buy("c2", 6), buy("c3", 6)], world(), limits=lim, state=RiskState(), fair=FAIR)
    assert len(r.verdict.allowed) == 2 and "por corrida" in r.verdict.blocked[0][1]


def test_switch_files(tmp_path):
    p = tmp_path / "KILL"
    assert read_switch(p) is None
    p.write_text("", encoding="utf-8")
    assert read_switch(p) == "(sin motivo)"
    p.write_text("pánico\n", encoding="utf-8")
    assert read_switch(p) == "pánico"
