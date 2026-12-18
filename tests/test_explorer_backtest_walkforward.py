"""favorite_hold leaf, walk-forward (train/test, premium measured only from what was public at
the cut) and the backtest CLI."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from pmidas.explorer import backtest_cli
from pmidas.explorer.backtest import BacktestParams, load_data
from pmidas.explorer.backtest.walkforward import expand_grid, measure_premium, walk_forward
from pmidas.models import Portfolio, Snapshot
from pmidas.stratia.leaves import favorite_hold as fh
from pmidas.venue.fake import binary_market, make_book
from test_explorer_backtest import D0, DAY, H, add_market, add_prices, flat, make_store


@pytest.fixture
def store(tmp_path):
    s = make_store(tmp_path)
    yield s
    s.close()


# ------------------------------------------------------------------------------------ leaf


def test_leaf_validates_its_params_and_is_not_validated():
    assert fh.VALIDATED is False and fh.build({}).name == "favorite_hold"
    with pytest.raises(ValueError):
        fh.build({"nope": 1})
    with pytest.raises(ValueError):
        fh.build({"min_price": 0.3})  # not a favourite
    assert fh.build({"exclude_categories": ["sports"]}).p.exclude_categories == ("sports",)


def test_leaf_selects_by_time_to_the_scheduled_end():
    leaf = fh.build({"min_hours_to_end": 2, "max_hours_to_end": 24, "exclude_categories": ["sports"]})
    ms = [binary_market("soon", end=D0 + H), binary_market("ok", end=D0 + 10 * H, category="politics"),
          binary_market("far", end=D0 + 3 * DAY), binary_market("sport", end=D0 + 5 * H, category="sports"),
          binary_market("nr", end=D0 + 5 * H, neg_risk=True)]
    assert [m.condition_id for m in leaf.select(ms, D0)] == ["ok"]
    assert [m.condition_id for m in fh.build({"include_neg_risk": True}).select(ms, D0)] == ["nr", "sport", "ok"]


def test_leaf_fair_is_mid_plus_the_measured_premium():
    m = binary_market("c", end=D0 + 10 * H)
    books = {"c-Y": make_book("c-Y", [(0.92, 100)], [(0.94, 100)], ts=D0),
             "c-N": make_book("c-N", [(0.06, 100)], [(0.08, 100)], ts=D0)}
    snap = Snapshot(D0, {"c": m}, books, Portfolio(1000.0, {}, (), D0))
    sig = fh.build({"premium": 0.025}).signals(snap)
    assert [(s.token_id, round(s.fair_price, 3)) for s in sig] == [("c-Y", 0.955)]
    assert fh.build({}).signals(snap)[0].fair_price == pytest.approx(0.93)  # no premium, no edge
    assert fh.build({"premium": 0.2}).signals(snap)[0].fair_price == pytest.approx(0.995)
    assert fh.build({"min_price": 0.95}).signals(snap) == []


# ------------------------------------------------------------------------------ walk-forward


def _favourites(store, n: int, first, *, win: bool, prefix: str, price: float = 0.93):
    for i in range(n):
        start = first + 6 * H * i
        end = start + 2 * DAY
        tok = add_market(store, f"{prefix}{i:03d}", start=start, end=end, payout_yes=1.0 if win else 0.0)
        add_prices(store, tok, flat(start, end, price))
    return first + 6 * H * n + 2 * DAY


def test_premium_uses_only_results_public_before_the_cut(store):
    cut = _favourites(store, 30, D0, win=True, prefix="a") + DAY
    end = _favourites(store, 30, cut + DAY, win=False, prefix="b")
    data = load_data(store, D0, end)
    got = measure_premium(data, D0, cut, {"min_price": 0.90, "max_price": 0.98})
    assert got["prima"].value == pytest.approx(1 - 0.93) and got["tasa_de_acierto"] == 1.0
    assert got["eventos"] == 30
    # moving the cut past the losers lets them in: the measurement is sensitive to the cut, not leaky
    later = measure_premium(data, D0, end + DAY, {"min_price": 0.90, "max_price": 0.98})
    assert later["prima"].value < 0.0 and later["eventos"] == 60


def test_premium_excludes_markets_resolving_after_the_cut_even_if_decided_before(store):
    end_t = D0 + 5 * DAY
    tok = add_market(store, "x", start=D0, end=end_t, closed=end_t, payout_yes=1.0)
    add_prices(store, tok, flat(D0, end_t, 0.93))
    data = load_data(store, D0, end_t + DAY)
    assert measure_premium(data, D0, end_t - DAY, {"max_hours_to_end": 72})["filas"] == 0


def test_walk_forward_chooses_on_train_and_reports_test_apart(store):
    cut = _favourites(store, 40, D0, win=True, prefix="a") + DAY
    end = _favourites(store, 40, cut + DAY, win=False, prefix="b")
    data = load_data(store, D0, end)
    base = BacktestParams(leaf="favorite_hold", start=D0, end=end, execution="taker",
                          leaf_params={"min_hours_to_end": 2, "max_hours_to_end": 40, "min_edge": 0.01})
    wf = walk_forward(data, base, {"min_price": [0.90, 0.95]}, cut, measure=True, min_events=5)
    assert len(wf["entrenamiento"]) == 2
    assert wf["elegidos"]["min_price"] == 0.90  # 0.95 sees no favourite at 0.93: nothing traded
    assert wf["elegidos"]["premium"] == pytest.approx(0.07)
    train_card, test_card = wf["cards"]
    assert train_card.verdict == "dudosa"  # in-sample results never read as promising
    assert "EN MUESTRA" in " ".join(train_card.caveats)
    assert wf["metricas_entrenamiento"]["pnl_usd"] > 0 and wf["metricas_prueba"]["pnl_usd"] < 0
    test_res = wf["resultados"][1]
    assert test_res.params.start == cut and all(f.t >= cut for f in test_res.fills)
    assert test_card.verdict != "prometedora"


def test_expand_grid():
    assert expand_grid({}) == [{}]
    assert expand_grid({"b": [1, 2], "a": ["x"]}) == [{"a": "x", "b": 1}, {"a": "x", "b": 2}]


# ------------------------------------------------------------------------------------- CLI


def test_cli_runs_saves_and_says_where_the_data_came_from(tmp_path):
    s = make_store(tmp_path)
    _favourites(s, 12, D0, win=True, prefix="a")
    s.close()
    lines: list[str] = []
    out = tmp_path / "res"
    code = backtest_cli.main(["favorite_hold", "--desde", "2026-08-03", "--hasta", "2026-08-10", "--db",
                              str(tmp_path / "bt.duckdb"), "--salida", str(out), "--sin-config", "--ejecucion", "taker",
                              "--param", "premium=0.05", "--param", "max_hours_to_end=40"], out=lines.append)
    text = "\n".join(lines)
    assert code == 0, text
    assert "almacén directo" in text and "ventaja por dólar" in text and "no está validada" in text
    files = list(out.glob("favorite_hold_*.json"))
    assert len(files) == 1
    doc = json.loads(files[0].read_text(encoding="utf-8"))
    assert doc["source"] == "backtest" and doc["params"]["leaf_params"]["premium"] == 0.05
    assert doc["metrics"]["posiciones"] > 0


def test_cli_rejects_bad_combinations(tmp_path):
    lines: list[str] = []
    assert backtest_cli.main(["favorite_hold", "--medir-prima", "--db", str(tmp_path / "x.duckdb")],
                             out=lines.append) == 2
    assert backtest_cli.main(["favorite_hold", "--db", str(tmp_path / "missing.duckdb")], out=lines.append) == 2
    assert backtest_cli.main(["favorite_hold", "--param", "sin_igual", "--db", str(tmp_path / "x.duckdb")],
                             out=lines.append) == 2
    assert any("no existe el almacén" in x for x in lines)


def test_cli_reads_leaf_params_from_the_config(tmp_path):
    cfg = tmp_path / "pmidas.toml"
    cfg.write_text('[trunk]\nname = "kelly"\nkelly_fraction = 0.5\n[leaves.favorite_hold]\nenabled = true\n'
                   'budget_usd = 50\npremium = 0.03\n', encoding="utf-8")
    a = backtest_cli.build_parser().parse_args(["favorite_hold", "--config", str(cfg), "--param", "min_edge=0.015",
                                                "--hasta", "2026-09-01"])
    p = backtest_cli.make_params(a)
    assert p.leaf_params == {"premium": 0.03, "min_edge": 0.015}  # enabled/budget_usd are not leaf params
    assert p.trunk["kelly_fraction"] == 0.5 and p.step == timedelta(hours=3)
