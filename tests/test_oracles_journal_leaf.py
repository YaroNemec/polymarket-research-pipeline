"""Forecast journal, the oracle_edge leaf, the runner hand-off and the juicio command."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import demo_world

from pmidas.config import load_settings
from pmidas.core.journal import Journal
from pmidas.core.runner import EXIT_OK, RunDeps, make_broker, run_once
from pmidas.models import Forecast, Outcome, Portfolio, Snapshot
from pmidas.oracles import cli as ocli
from pmidas.oracles.base_rates import classify
from pmidas.oracles.journal import MarketContext, OracleJournal
from pmidas.stratia.leaves.oracle_edge import OracleEdge, OracleEdgeParams, build
from pmidas.stratia.registry import build_strategies
from pmidas.venue.fake import FAKE_NOW, binary_market, make_book

NOW = FAKE_NOW


def fc(p: float, *, token: str = "c1-Y", oracle: str = "prueba", age_h: float = 1.0, until_h: float | None = 24.0,
       cid: str = "c1") -> Forecast:
    return Forecast(oracle=oracle, condition_id=cid, token_id=token, p=p, as_of=NOW - timedelta(hours=age_h),
                    valid_until=None if until_h is None else NOW + timedelta(hours=until_h), version="1", note="nota")


def market(cid: str = "c1", **kw):
    return binary_market(cid, end=NOW + timedelta(days=3), event_id="e1", **kw)


# ------------------------------------------------------------------------------------ journal


def test_journal_keeps_the_latest_valid_opinion_and_scores_resolved_ones(tmp_path):
    m = market()
    ctx = {"c1-Y": MarketContext(m, 0.40, "libro")}
    with OracleJournal(tmp_path / "j.sqlite") as j:
        assert j.record([fc(0.6, age_h=3), fc(0.7, age_h=1)], ctx, mode="vivo", recorded_at=NOW) == 2
        assert j.record([fc(0.7, age_h=1)], ctx, mode="vivo", recorded_at=NOW) == 0  # same opinion once
        assert j.record([fc(0.9, oracle="viejo", until_h=-1)], ctx, mode="vivo", recorded_at=NOW) == 1
        got = j.fresh(NOW, ["prueba", "viejo"])
        assert [(f.oracle, f.p) for f in got] == [("prueba", 0.7)]  # the expired one is gone
        j.record([fc(0.2, oracle="humano")], ctx, mode="humano", recorded_at=NOW)
        assert [f.p for f in j.fresh(NOW, ["humano"])] == [0.2]
        assert j.unresolved_conditions(NOW + timedelta(days=4)) == ["c1"]
        resolved = replace(m, outcomes=(Outcome("c1-Y", "Yes", winner=True), Outcome("c1-N", "No", winner=False)),
                           closed_time=NOW + timedelta(days=3))
        assert j.record_resolutions([resolved]) == 2
        frame = j.scored_frame()
    assert len(frame) == 4 and set(frame["payout"]) == {1.0}
    assert set(frame["p_market"]) == {0.40}
    with pytest.raises(ValueError, match="modo"):
        OracleJournal(tmp_path / "k.sqlite").record([fc(0.5)], ctx, mode="otro")


# --------------------------------------------------------------------------------------- leaf


def snap(forecasts, *, bid: float = 0.49, ask: float = 0.51, **kw) -> Snapshot:
    m = market(**kw)
    books = {"c1-Y": make_book("c1-Y", bids=[(bid, 100)], asks=[(ask, 100)]),
             "c1-N": make_book("c1-N", bids=[(round(1 - ask, 2), 100)], asks=[(round(1 - bid, 2), 100)])}
    return Snapshot(now=NOW, markets={"c1": m}, books=books, portfolio=Portfolio(100.0, {}, (), NOW),
                    forecasts=tuple(forecasts))


def test_leaf_trusts_nothing_by_default():
    assert OracleEdge().signals(snap([fc(0.9)])) == []


def test_leaf_blends_oracle_and_price_and_prices_both_sides():
    leaf = OracleEdge(OracleEdgeParams(oracles=("prueba",), weight=0.5))
    sig = {s.token_id: s for s in leaf.signals(snap([fc(0.70)]))}
    assert sig["c1-Y"].fair_price == pytest.approx(0.60) and sig["c1-N"].fair_price == pytest.approx(0.40)
    assert "NO VALIDADA" in sig["c1-Y"].reason
    flipped = {s.token_id: s for s in leaf.signals(snap([fc(0.30, token="c1-N")]))}  # 30% for No = 70% for Yes
    assert flipped["c1-Y"].fair_price == pytest.approx(0.60)


@pytest.mark.parametrize("case", ["stale", "future", "huge_gap", "neg_risk", "other_oracle"])
def test_leaf_skips_what_it_should_not_trust(case):
    leaf = OracleEdge(OracleEdgeParams(oracles=("prueba",), max_age_hours=6))
    f = {"stale": fc(0.7, age_h=7), "future": fc(0.7, age_h=-1), "huge_gap": fc(0.95),
         "neg_risk": fc(0.7), "other_oracle": fc(0.7, oracle="otro")}[case]
    s = snap([f], neg_risk=(case == "neg_risk"))
    assert leaf.signals(s) == []


def test_leaf_options_are_checked():
    with pytest.raises(ValueError, match="desconocidas"):
        build({"oraculos": ["x"]})
    with pytest.raises(ValueError, match="weight"):
        build({"weight": 1.5})
    assert build({"oracles": ["a", "b"]}).forecast_oracles == ("a", "b")


# ------------------------------------------------------------------------------------- runner


def test_runner_hands_fresh_forecasts_to_the_leaf(home):
    cfg = home / "config" / "pmidas.toml"
    head, tail = cfg.read_text(encoding="utf-8").split("[leaves.oracle_edge]")
    tail = tail.replace("enabled = false", "enabled = true", 1).replace("oracles = []", 'oracles = ["prueba"]', 1)
    cfg.write_text(head + "[leaves.oracle_edge]" + tail, encoding="utf-8")
    md = demo_world(ask=0.60, bid=0.58)  # the demo leaf ignores a 60c market
    m = md.market("c1")
    with OracleJournal(home / "state" / "oracle_journal.sqlite") as j:
        j.record([fc(0.80)], {"c1-Y": MarketContext(m, 0.59, "libro")}, mode="vivo", recorded_at=NOW)
    settings = load_settings(home, environ={})
    lines: list[str] = []
    strategies = build_strategies(settings, mode="virtual")
    with Journal(settings.paths.journal) as jr:
        outcome = run_once(RunDeps(settings, md, make_broker(settings, md, account="virtual", dry=True), strategies,
                                   jr, "virtual", True, lines.append, clock=lambda: md.now()))
    text = "\n".join(lines)
    assert outcome.exit_code == EXIT_OK, text
    assert "señales: 2" in text and "objetivos: 2" in text  # YES and NO bids below their fair values


# --------------------------------------------------------------------------------------- juicio


def test_juicio_records_the_users_probability(tmp_path, monkeypatch, capsys):
    m = market()
    books = {"c1-Y": make_book("c1-Y", bids=[(0.29, 100)], asks=[(0.31, 100)]),
             "c1-N": make_book("c1-N", bids=[(0.69, 100)], asks=[(0.71, 100)])}
    ctx = {t: MarketContext(m, books[t].mid, "libro") for t in m.token_ids}
    import pmidas.oracles.live as live
    monkeypatch.setattr(live, "find_markets", lambda http, ref: [m])
    monkeypatch.setattr(live, "contexts", lambda http, markets: (ctx, books))
    monkeypatch.setattr(ocli, "_outside", lambda *a, **k: None)
    db = tmp_path / "diario.sqlite"
    assert ocli.main(["--diario", str(db), "juicio", "c1", "5", "--nota", "no pasa"]) == 0
    out = capsys.readouterr().out
    assert "Tu probabilidad de Yes: 0.050" in out and "Registrado" in out
    with OracleJournal(db) as j:
        df = j.forecasts(mode="humano")
    assert df["p"].tolist() == [0.05] and df["market_price"].tolist() == [0.30] and df["note"].tolist() == ["no pasa"]
    assert ocli.main(["--diario", str(db), "juicio", "c1", "90", "--resultado", "No", "--no-registrar"]) == 0
    assert "Tu probabilidad de Yes: 0.100" in capsys.readouterr().out


def test_classes_of_the_outside_view():
    assert classify("Xi Jinping out before 2027?") == "líder o cargo fuera"
    assert classify("Rodrigo Paz out as President of Bolivia by October 31, 2026?") == "líder o cargo fuera"
    assert classify("Fed decreases interest rates by 25 bps after December 2026 meeting?") == "Fed y tasas"
    assert classify("Will it rain in Lima?") is None


def test_oracle_output_also_goes_to_the_log_file(tmp_path, capsys):
    from pmidas.cli import main as pmidas_main

    log = tmp_path / "logs" / "oraculos.log"
    assert pmidas_main(["--log-file", str(log), "oracle", "--diario", str(tmp_path / "d.sqlite"), "diario"]) == 0
    shown = capsys.readouterr().out
    assert shown.strip() and shown.strip() in log.read_text(encoding="utf-8")
