"""Lens "ganadores": features, archetype rules and cards on synthetic wallets."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd

from pmidas.explorer.lenses import discover
from pmidas.explorer.lenses import winners as W

T0 = datetime(2026, 8, 1, tzinfo=UTC)


def _positions(wallet: str, price: float, n: int, win_rate: float, category: str = "sports", seed: int = 0):
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        win = rng.random() < win_rate
        start = T0 + timedelta(days=i % 60)
        rows.append({"wallet": wallet, "condition_id": f"{wallet}-c{i}", "event_id": f"{wallet}-e{i}",
                     "avg_price": price, "shares": 100.0, "pnl": 100 * ((1.0 if win else 0.0) - price),
                     "month": start.strftime("%Y-%m"), "category": category, "first_entry": start,
                     "last_event": start + timedelta(days=2), "resolved_at": start + timedelta(days=2)})
    return rows


def _trades(wallet: str, *, live: bool = False, fast: bool = False, n: int = 10):
    rows = []
    for i in range(n):
        ts = T0 + timedelta(days=i)
        rows.append({"wallet": wallet, "side": "BUY", "price": 0.5, "shares": 10.0, "ts": ts,
                     "game_start_time": ts - timedelta(minutes=30) if live else ts + timedelta(hours=5),
                     "closed_time": ts + timedelta(hours=3), "end_time": ts + timedelta(hours=3),
                     "market_start": ts - timedelta(minutes=10) if fast else ts - timedelta(days=5)})
    return rows


def test_features_and_archetypes():
    pos = pd.DataFrame(_positions("fav", 0.9, 40, 0.93) + _positions("long", 0.15, 40, 0.2, "politics")
                       + _positions("live", 0.5, 40, 0.55) + _positions("mk", 0.5, 40, 0.5))
    trades = pd.DataFrame(_trades("live", live=True) + _trades("fav") + _trades("mk"))
    sw = pd.DataFrame({"wallet": ["mk", "fav"], "trades_n": [1000, 10], "taker_n": [100, 10],
                       "trades_oldest": [T0, T0], "taker_oldest": [T0, T0]})
    f = W.features(pos, trades, sw)
    assert f.loc["fav", "avg_entry"] == 0.9 and f.loc["fav", "fav_share"] == 1.0
    assert f.loc["long", "long_share"] == 1.0 and f.loc["long", "top_category"] == "politics"
    assert f.loc["live", "live_share"] == 1.0 and f.loc["fav", "live_share"] == 0.0
    assert f.loc["mk", "maker_share"] == 0.9 and f.loc["fav", "maker_share"] == 0.0
    assert f.loc["fav", "hold_days"] == 2.0 and f.loc["fav", "positions_per_month"] == 20.0
    arch = f.apply(W.archetype, axis=1).to_dict()
    assert arch == {"fav": "favoritos", "live": "en_vivo", "long": "longshots", "mk": "maker"}


def test_maker_share_uses_the_common_window():
    # Full feed reaches back to T0; taker feed only to T0 + 5 days: count full fills after that.
    trades = pd.DataFrame({"wallet": ["w"] * 10, "ts": [T0 + timedelta(days=i) for i in range(10)]})
    sw = pd.DataFrame({"wallet": ["w"], "trades_n": [10], "taker_n": [1], "trades_oldest": [T0],
                       "taker_oldest": [T0 + timedelta(days=5)]})
    assert W._maker_share(sw, trades)["w"] == 1 - 1 / 5


def test_cards_report_the_fair_edge_of_everyone_with_the_behavior():
    rows = []
    for i in range(30):  # 30 favorite buyers without edge; a few look like winners by luck
        rows += _positions(f"f{i}", 0.9, 30, 0.9, seed=i)
    pos = pd.DataFrame(rows)
    f = W.features(pos, pd.DataFrame())
    f["arch"] = f.apply(W.archetype, axis=1)
    winners = set(f["roi"].nlargest(5).index)
    weights = pd.Series(1.0, index=f.index)
    cards, table = W.make_cards(f, pos, winners, weights, ("2026-08", "2026-09"))
    fav = next(c for c in cards if c.name == "ganadores.favoritos")
    assert fav.speed_dependence == "baja" and "0.90" in fav.description
    assert fav.details["roi_ganadores"] > fav.edge_per_dollar.value  # selection inflates the winners' edge
    assert fav.edge_per_dollar.ci_low < 0 < fav.edge_per_dollar.ci_high or fav.edge_per_dollar.value < 0.03
    ann = fav.annualized_return
    assert ann.n == 30 and ann.ci_low <= ann.value <= ann.ci_high and np.isfinite(ann.value)  # on peak capital
    row = next(r for r in table if r["arquetipo"] == "favoritos")
    assert row["wallets"] == 30 and row["peso_wallet_mayor"] < 0.2 and 0 < row["pct_wallets_rentables"] < 100


def test_a_single_whale_cannot_make_an_archetype_promising():
    rows = _positions("whale", 0.9, 40, 1.0, seed=1)
    for r in rows:
        r["shares"] *= 1000  # one huge winner
        r["pnl"] *= 1000
    for i in range(25):
        rows += _positions(f"s{i}", 0.9, 40, 0.85, seed=10 + i)  # small losers
    pos = pd.DataFrame(rows)
    f = W.features(pos, pd.DataFrame())
    f["arch"] = f.apply(W.archetype, axis=1)
    cards, table = W.make_cards(f, pos, {"whale"}, pd.Series(1.0, index=f.index), ("2026-08", "2026-09"))
    fav = next(c for c in cards if c.name == "ganadores.favoritos")
    assert fav.edge_per_dollar.value > 0 and fav.details["peso_wallet_mayor"] > 0.9
    assert fav.verdict != "prometedora" and fav.details["roi_wallet_mediano"] < 0


def test_analyze_builds_comparison_and_answer():
    rows = []
    for i in range(10):
        rows += _positions(f"a{i}", 0.85, 20, 0.95, seed=i)
        rows += _positions(f"b{i}", 0.4, 20, 0.3, "politics", seed=100 + i)
    pos = pd.DataFrame(rows)
    flags = pd.DataFrame({"wallet": [f"a{i}" for i in range(10)] + [f"b{i}" for i in range(10)],
                          "consistente": [True] * 10 + [False] * 10, "habilidad_bh": [False] * 20})
    data = {"positions": pos, "trades": pd.DataFrame(), "wallets": None,
            "weights": pd.Series(1.0, index=flags["wallet"]), "period": ("2026-08", "2026-09")}
    res = W.analyze(data, flags)
    assert res.lens == "ganadores" and "10 ganadores" in res.answer
    comp = {r["rasgo"]: r for r in res.tables["comparacion"]}
    assert comp["avg_entry"]["ganadores_mediana"] == 0.85
    assert any(c.name == "ganadores.favoritos" for c in res.cards)


def test_lens_is_discovered():
    assert "ganadores" in discover(strict=True)


def test_lenses_without_a_sample_say_so_cleanly(tmp_path):
    """The sample is looked up next to the store being read: a store without one gets a clean
    "sin datos" result from both sample lenses, never the real data/ folder."""
    from pmidas.explorer.lenses import consistency as C
    from pmidas.explorer.store import ExplorerStore

    with ExplorerStore(tmp_path / "explorer.duckdb") as store:
        assert C.sample_path_for(store, {}) == tmp_path / "explorer_sample.duckdb"
        for lens in (C.LENS, W.LENS):
            res = lens.run(store)
            assert res.answer.startswith("Sin datos") and not res.cards


def test_unknown_categories_are_named():
    rows = _positions("a", 0.5, 10, 0.5)
    for r in rows:
        r["category"] = None
    f = W.features(pd.DataFrame(rows), pd.DataFrame())
    assert f.loc["a", "top_category"] == W.NO_CATEGORY
