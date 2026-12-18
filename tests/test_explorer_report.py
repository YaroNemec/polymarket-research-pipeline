"""Report: card JSON shared with the backtest engine, ranking, Markdown, and the lens/report CLI."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from pmidas.explorer import report as R
from pmidas.explorer.cli import main
from pmidas.explorer.lenses.base import LensResult, StrategyCard
from pmidas.explorer.stats import Estimate
from test_explorer_history import add_market, add_prices, flat_history, make_store

NOW = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)


def card(name: str, verdict: str = "dudosa", edge=(0.02, 0.01, 0.03), annual=None, speed="ninguna") -> StrategyCard:
    return StrategyCard(
        lens="prueba", name=name, title=f"Regla {name}", description="Comprar algo.",
        edge_per_dollar=Estimate(*edge, n=40, p_value=np.float64(0.01)), events=np.int64(40), trades=55,
        hold_days_median=np.float64(2.5), annualized_return=None if annual is None else Estimate(*annual, n=40),
        worst_case="Peor: -100 %.", max_drawdown=0.12, capacity_usd_per_day=None, speed_dependence=speed,
        period=("2026-07-01", "2026-12-01"), verdict=verdict, caveats=("ojo",),
        details={"x": np.float64(1.5), "nan": math.nan, "t": (1, 2)},
    )


def test_card_json_round_trip_is_plain_json():
    c = card("a", annual=(1.0, 0.5, 1.5))
    d = R.card_to_dict(c)
    text = json.dumps(d, allow_nan=False)  # numpy scalars and NaN are converted
    back = R.card_from_dict(json.loads(text))
    assert back.edge_per_dollar.value == pytest.approx(0.02) and back.annualized_return.ci_low == pytest.approx(0.5)
    assert back.period == ("2026-07-01", "2026-12-01") and back.caveats == ("ojo",)
    assert back.details["nan"] is None and back.details["t"] == [1, 2]
    assert math.isnan(R.card_from_dict({**d, "edge_per_dollar": {**d["edge_per_dollar"], "p_value": None}}).edge_per_dollar.p_value)


def test_ranking_verdict_then_lower_bound_and_speed_apart():
    cards = [card("weak", "prometedora", (0.01, 0.001, 0.02)), card("dead", "descartada", (0.5, 0.4, 0.6)),
             card("strong", "prometedora", (0.01, 0.005, 0.02), annual=(3.0, 2.0, 4.0)),
             card("maybe", "dudosa", (0.2, -0.1, 0.5)), card("fast", "prometedora", (0.3, 0.2, 0.4), speed="alta")]
    main_, speed = R.rank_cards(cards)
    assert [c.name for c in main_] == ["strong", "weak", "maybe", "dead"]
    assert [c.name for c in speed] == ["fast"]


def test_backtest_cards_are_loaded_and_bad_files_skipped(tmp_path):
    d = tmp_path / "backtests"
    d.mkdir()
    payload = {"snapshot_time": None, "generated_at": NOW.isoformat(), "source": "backtest demo",
               "cards": [R.card_to_dict(card("bt", "prometedora"))]}
    (d / "demo.json").write_text(json.dumps(payload), encoding="utf-8")
    (d / "roto.json").write_text("{no es json", encoding="utf-8")
    cards, sources = R.load_backtest_cards(d)
    assert [c.name for c in cards] == ["bt"] and sources == ["demo.json"]
    assert R.load_backtest_cards(tmp_path / "no_existe") == ([], [])


def test_write_report_markdown_and_json(tmp_path):
    res = LensResult("prueba", "¿Hay ventaja?", "Poca.", cards=(card("a", "prometedora"), card("b", "descartada")),
                     tables={"chica": [{"x": 1.0, "y": "z"}]}, caveats=("cuidado",))
    meta = {"generated_at": NOW, "snapshot_time": NOW - timedelta(minutes=20), "backtest_sources": ["demo.json"],
            "coverage": {"mercados_con_precio": 1234, "eventos_con_precio": 900, "universo_de_precios": 5000,
                         "fin_desde": "2026-01-01", "fin_hasta": "2026-12-01"}}
    md, js = R.write_report([res], [card("fast", "dudosa", speed="alta")], meta, {"rota": "ValueError: x"}, tmp_path)
    assert md.name == "2026-12-12_explorador.md" and js.name == "2026-12-12_explorador.json"
    text = md.read_text(encoding="utf-8")
    for needle in ("copia de lectura del 2026-12-12 02:40 UTC", "IC 95 %", "## Requieren velocidad", "Regla fast",
                   "La lente rota falló", "¿Hay ventaja?", "Tabla `chica`", "## Descartadas", "1,234 mercados"):
        assert needle in text, needle
    data = json.loads(js.read_text(encoding="utf-8"))
    assert [c["name"] for c in data["cards"]] == ["a", "b"] and data["speed_cards"][0]["name"] == "fast"
    assert data["snapshot_time"].startswith("2026-12-12T02:40")


# ----------------------------------------------------------------------------------- CLI


@pytest.fixture
def db(tmp_path):
    """A small store with favourites at 93c that win 49 times in 50, before and after the cutoff."""
    path = tmp_path / "explorer.duckdb"
    with make_store(tmp_path) as s:
        for prefix, first in (("d", datetime(2026, 1, 5, tzinfo=UTC)), ("o", datetime(2026, 7, 10, tzinfo=UTC))):
            for i in range(120):
                end = first + timedelta(hours=11 * i)
                tok = add_market(s, f"{prefix}{i}", end=end, start=end - timedelta(days=8),
                                 payout_yes=0.0 if i % 50 == 49 else 1.0)
                add_prices(s, tok, flat_history(end - timedelta(days=8), end, 0.93, timedelta(hours=12)))
    return path


def test_cli_lens_prints_answer_cards_and_saves_json(db, tmp_path, capsys):
    out_dir = tmp_path / "reports"
    code = main(["--db", str(db), "lens", "casi_seguros", "--param", "n_boot=100", "--param", "min_events=20",
                 "--param", "horizons=1d", "--reports-dir", str(out_dir)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "Datos: el almacén" in out and "casi_seguros" in out and "por dólar" in out
    saved = list((out_dir / "lentes").glob("casi_seguros_*.json"))
    assert len(saved) == 1 and str(saved[0]) in out
    data = json.loads(saved[0].read_text(encoding="utf-8"))
    assert data["source"] == "lente casi_seguros" and data["cards"] and "tables" in data
    # report from the saved results, without running anything again
    assert main(["--db", str(db), "report", "--guardadas", "--reports-dir", str(out_dir)]) == 0
    assert list(out_dir.glob("*_explorador.md")) and list(out_dir.glob("*_explorador.json"))


def test_cli_rejects_unknown_lens_and_bad_params(db, tmp_path, capsys):
    assert main(["--db", str(db), "lens", "no_existe", "--reports-dir", str(tmp_path)]) == 2
    assert main(["--db", str(db), "lens", "calibracion", "--param", "sinigual", "--reports-dir", str(tmp_path)]) == 2
    assert main(["--db", str(db), "lens", "calibracion", "--param", "inventado=1", "--reports-dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "No existe la lente" in out and "Parámetro inválido" in out and "parámetros desconocidos" in out
    assert main(["--db", str(tmp_path / "nada.duckdb"), "report", "--reports-dir", str(tmp_path)]) == 1


def test_cli_report_runs_every_lens(db, tmp_path, capsys):
    code = main(["--db", str(db), "report", "--param", "calibracion.n_boot=100", "--param", "casi_seguros.n_boot=100",
                 "--reports-dir", str(tmp_path / "r")])
    out = capsys.readouterr().out
    assert code in (0, 1), out  # 1 only if another agent's lens fails on this tiny store
    assert "Informe:" in out and list((tmp_path / "r").glob("*_explorador.md"))
    assert (tmp_path / "r" / "lentes").exists()


def test_cards_without_evidence_stay_out_of_the_ranking(tmp_path):
    from dataclasses import replace
    empty = replace(card("bt.vacia", edge=(math.nan, math.nan, math.nan)), trades=0, events=0)
    good = card("ok", edge=(0.02, -0.01, 0.05))
    meta = {"generated_at": NOW, "snapshot_time": None, "coverage": {}}
    md, _ = R.write_report([], [empty, good], meta, directory=tmp_path)
    text = md.read_text(encoding="utf-8")
    ranking = text.split("## Ranking")[1].split("## Requieren velocidad")[0]
    assert "Regla ok" in ranking and "Regla bt.vacia" not in ranking
    assert "## Sin datos" in text and "Regla bt.vacia" in text.split("## Sin datos")[1]
