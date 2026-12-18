from __future__ import annotations

import json

from conftest import order

from pmidas.core.executor import CancelResult, Execution
from pmidas.core.journal import Journal, new_run_id, write_last_run
from pmidas.core.reconciler import reconcile, tag_open_orders
from pmidas.models import OrderResult, PlannedOrder, Portfolio, Position, RiskVerdict, Signal, Target
from pmidas.venue.fake import FAKE_NOW


def test_journal_records_a_run(tmp_path):
    po = PlannedOrder("t1", "c1", "BUY", 0.5, 10, strategy="demo")
    with Journal(tmp_path / "j.sqlite") as j:
        rid = new_run_id("paper", FAKE_NOW)
        j.start_run(rid, "paper", FAKE_NOW)
        j.record_signals(rid, [Signal("demo", "t1", "c1", 0.6)])
        j.record_targets(rid, [Target("t1", "c1", 10, 0.55, strategy="demo")])
        j.record_verdict(rid, RiskVerdict(allowed=(po,), blocked=((po, "tope"),)))
        j.record_execution(rid, Execution(cancels=(CancelResult("old", True),),
                                          orders=(OrderResult(po, True, "paper-1", "live"),), sent=True))
        j.record_portfolio(rid, "before", Portfolio(100, {}, (), FAKE_NOW), 100)
        j.finish_run(rid, FAKE_NOW, True, 0, {"mode": "paper"})
        assert j.count("signals", rid) == 1 and j.count("orders", rid) == 2 and j.count("results", rid) == 2
        assert j.known_orders() == {"paper-1": "demo"}
        assert j.known_orders(("live",)) == {}
        assert j.traded_tokens(("paper",)) == {"t1"}
        (last,) = j.last_runs(1)
        assert last["run_id"] == rid and last["ok"] == 1


def test_last_run_is_atomic_json(tmp_path):
    p = tmp_path / "logs" / "last_run.json"
    write_last_run(p, {"ok": True, "texto": "señal"})
    assert json.loads(p.read_text(encoding="utf-8")) == {"ok": True, "texto": "señal"}
    write_last_run(p, {"ok": False})
    assert json.loads(p.read_text(encoding="utf-8")) == {"ok": False}
    assert not list(p.parent.glob("*.tmp*"))


def test_reconciler_orphans_and_unexpected_positions():
    pf = Portfolio(100, {"t1": Position("t1", "c1", 5, 0.5), "t9": Position("t9", "c9", 3, 0.2)},
                   (order("paper-1", "t1", "BUY", 0.5, 10, strategy=""), order("manual", "t1", "BUY", 0.4, 10, strategy="")),
                   FAKE_NOW)
    known = {"paper-1": "demo"}
    rep = reconcile(pf, known, {"t1"})
    assert [o.order_id for o in rep.orphan_orders] == ["manual"]
    assert [p.token_id for p in rep.unexpected_positions] == ["t9"]
    assert not rep.clean and len(rep.lines()) == 2
    tagged = tag_open_orders(pf, known)
    assert {o.order_id: o.strategy for o in tagged.open_orders} == {"paper-1": "demo", "manual": ""}
