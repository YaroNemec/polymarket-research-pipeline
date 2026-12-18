"""End-to-end runs with fakes: dry (virtual account), paper, and the guards around them."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from conftest import demo_world, order

from pmidas.config import load_settings
from pmidas.core.journal import Journal
from pmidas.core.runner import (EXIT_BUSY, EXIT_FAIL, EXIT_OK, RunDeps, data_problems, make_broker, run_locked,
                                run_loop, run_once)
from pmidas.stratia.registry import Strategies, build_strategies
from pmidas.venue.fake import FAKE_NOW, FakeBroker, make_book


def run(home, md, *, account="virtual", dry=True, broker=None, strategies=None):
    settings = load_settings(home, environ={})
    assert settings.ok, settings.problems
    lines: list[str] = []
    strategies = strategies or build_strategies(settings, mode=account)
    broker = broker or make_broker(settings, md, account=account, dry=dry)
    with Journal(settings.paths.journal) as j:
        outcome = run_once(RunDeps(settings, md, broker, strategies, j, account, dry, lines.append,
                                   clock=lambda: md.now()))
    return outcome, "\n".join(lines), settings.paths


def test_dry_run_prints_the_exact_plan_and_sends_nothing(home):
    md = demo_world()
    outcome, text, paths = run(home, md)
    assert outcome.exit_code == EXIT_OK, text
    assert "DRY-RUN, no se opera" in text and "COMPRAR" in text
    assert "BUY 10.52 @ 0.92 ($9.68) post-only GTC" in text
    assert paths.last_dry_run.exists() and not paths.last_run.exists()
    assert not paths.paper_state.exists() and not paths.risk_state("virtual").exists()
    rep = json.loads(paths.last_dry_run.read_text(encoding="utf-8"))
    assert rep["ok"] and rep["mode"] == "dry" and rep["execution"]["sent"] is False
    assert rep["risk"]["allowed"][0]["price"] == 0.92


def test_paper_end_to_end_place_fill_and_hold(home):
    md = demo_world()
    outcome, text, paths = run(home, md, account="paper", dry=False)
    assert outcome.exit_code == EXIT_OK, text
    state = json.loads(paths.paper_state.read_text(encoding="utf-8"))
    assert [o["order_id"] for o in state["ledger"]["orders"]] == ["paper-1"]
    assert json.loads(paths.last_run.read_text(encoding="utf-8"))["ok"] is True
    assert paths.risk_state("paper").exists()

    # The market trades through our bid: the paper order fills; the next run holds and does not re-buy.
    md.set_book(make_book("c1-Y", bids=[(0.90, 500)], asks=[(0.91, 500)]))
    md.advance(minutes=15)
    outcome, text, paths = run(home, md, account="paper", dry=False)
    assert outcome.exit_code == EXIT_OK, text
    assert "llenado BUY 10.52 acc @ 0.92" in text
    state = json.loads(paths.paper_state.read_text(encoding="utf-8"))
    assert state["ledger"]["holdings"]["c1-Y"]["shares"] == pytest.approx(10.52)
    with Journal(paths.journal) as j:
        assert j.known_orders(("paper",)) == {"paper-1": "demo_near_certainty"}


def test_dry_against_paper_reads_but_never_writes(home):
    md = demo_world()
    run(home, md, account="paper", dry=False)
    before = (home / "state" / "paper.json").read_text(encoding="utf-8")
    md.set_book(make_book("c1-Y", bids=[(0.90, 500)], asks=[(0.91, 500)]))
    outcome, text, paths = run(home, md, account="paper", dry=True)
    assert outcome.exit_code == EXIT_OK
    assert paths.paper_state.read_text(encoding="utf-8") == before
    assert json.loads(paths.last_dry_run.read_text(encoding="utf-8"))["mode"] == "dry-paper"


def test_kill_cancels_everything_and_places_nothing(home):
    md = demo_world()
    fb = FakeBroker(market_data=md, open_orders=[order("mine", "c1-Y", "BUY", 0.80, 10),
                                                 order("manual", "c1-N", "BUY", 0.05, 10, strategy="")])
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "KILL").write_text("prueba", encoding="utf-8")
    outcome, text, _ = run(home, md, account="paper", dry=False, broker=fb)
    assert outcome.exit_code == EXIT_OK
    assert sorted(fb.cancelled) == ["manual", "mine"] and fb.placed == []
    assert "KILL activo (prueba)" in text


def test_halt_stops_buys_and_cancels_only_our_buys(home):
    md = demo_world()
    fb = FakeBroker(market_data=md, open_orders=[order("mine", "c1-Y", "BUY", 0.80, 10, strategy="demo_near_certainty"),
                                                 order("manual", "c1-N", "BUY", 0.05, 10, strategy="")])
    with Journal(home / "state" / "journal.sqlite") as j:  # the journal vouches for "mine"
        from pmidas.core.executor import Execution
        from pmidas.models import OrderResult, PlannedOrder

        j.start_run("r0", "paper", FAKE_NOW)
        po = PlannedOrder("c1-Y", "c1", "BUY", 0.80, 10, strategy="demo_near_certainty")
        j.record_execution("r0", Execution(orders=(OrderResult(po, True, "mine", "live"),), sent=True))
    (home / "state" / "HALT").write_text("pausa manual", encoding="utf-8")
    outcome, text, _ = run(home, md, account="paper", dry=False, broker=fb)
    assert outcome.exit_code == EXIT_FAIL
    assert fb.placed == [] and fb.cancelled == ["mine"]
    assert "HALT activo" in text


def test_drawdown_writes_halt_file(home):
    md = demo_world()
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "risk_state.paper.json").write_text(
        json.dumps({"peak_equity": 2000.0, "day": FAKE_NOW.date().isoformat(), "day_start_equity": 1000.0}),
        encoding="utf-8")
    outcome, text, paths = run(home, md, account="paper", dry=False)
    assert outcome.exit_code == EXIT_FAIL
    assert paths.halt_file.exists() and "drawdown" in paths.halt_file.read_text(encoding="utf-8")
    assert not json.loads(paths.paper_state.read_text(encoding="utf-8"))["ledger"]["orders"]


def test_empty_universe_means_no_trading(home):
    md = demo_world()
    from dataclasses import replace

    md.set_market(replace(md.market("c1"), closed=True))  # nothing tradable left
    outcome, text, _ = run(home, md, account="paper", dry=False)
    assert outcome.exit_code == EXIT_FAIL and "NO se opera" in text


def test_data_problems_pure():
    assert data_problems(venue_now=FAKE_NOW, local_now=FAKE_NOW, n_markets=5, n_tokens=4, n_books=4,
                         max_skew_s=300) == []
    assert len(data_problems(venue_now=FAKE_NOW, local_now=FAKE_NOW + timedelta(minutes=10), n_markets=0,
                             n_tokens=4, n_books=0, max_skew_s=300)) == 3


class BrokenLeaf:
    name = "rota"

    def select(self, markets, now):
        raise RuntimeError("bug en la hoja")

    def signals(self, snap):
        return []


def test_broken_leaf_does_not_stop_the_others(home):
    md = demo_world()
    settings = load_settings(home, environ={})
    good = build_strategies(settings, mode="paper")
    strategies = Strategies((BrokenLeaf(), *good.leaves), good.budgets, good.trunk)
    outcome, text, paths = run(home, md, account="paper", dry=False, strategies=strategies)
    assert outcome.exit_code == EXIT_FAIL
    rep = json.loads(paths.last_run.read_text(encoding="utf-8"))
    assert any("rota" in e for e in rep["errors"])
    assert json.loads(paths.paper_state.read_text(encoding="utf-8"))["ledger"]["orders"]  # demo still traded


def test_order_failure_sets_exit_code(home):
    md = demo_world()
    fb = FakeBroker(market_data=md, fail=lambda o: "not_enough_balance: simulado")
    outcome, text, paths = run(home, md, account="paper", dry=False, broker=fb)
    assert outcome.exit_code == EXIT_FAIL
    assert any("not_enough_balance" in e for e in json.loads(paths.last_run.read_text(encoding="utf-8"))["errors"])


def test_lock_allows_one_run_at_a_time(home):
    from filelock import FileLock

    settings = load_settings(home, environ={})
    settings.paths.ensure()
    lines: list[str] = []
    with FileLock(str(settings.paths.lock_file)):
        assert run_locked(settings, lambda: EXIT_OK, lines.append) == EXIT_BUSY
    assert run_locked(settings, lambda: EXIT_OK, lines.append) == EXIT_OK


def test_loop_keeps_going_after_a_failure():
    results = iter([EXIT_FAIL, EXIT_OK, EXIT_OK])
    sleeps: list[float] = []
    ticks = iter(range(100))

    def flaky() -> int:
        code = next(results)
        if code == EXIT_FAIL:
            raise RuntimeError("caída")
        return code

    code = run_loop(timedelta(minutes=15), flaky, out=lambda _: None, max_runs=3, sleep=sleeps.append,
                    clock=lambda: float(next(ticks)))
    assert code == EXIT_OK and len(sleeps) == 2 and all(0 < s <= 900 for s in sleeps)
