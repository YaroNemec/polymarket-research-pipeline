"""Lens "recompensas": scoring arithmetic and cards from a saved snapshot (no network)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from pmidas.explorer.lenses import discover
from pmidas.explorer.lenses import rewards as R
from pmidas.venue.fake import make_book

NOW = datetime(2026, 12, 11, tzinfo=UTC)


def _market(rate: float = 100.0, spread_c: float = 3.0, min_size: float = 100.0) -> R.RewardMarket:
    return R.RewardMarket("c1", "¿Pasa X?", "y1", rate, spread_c, min_size, 10_000.0, None)


def test_parse_reward_market_sums_active_configs_only():
    row = {"condition_id": "c", "question": "q", "rewards_max_spread": 3, "rewards_min_size": 50, "volume_24hr": 10,
           "tokens": [{"token_id": "n", "outcome": "No"}, {"token_id": "y", "outcome": "Yes"}],
           "rewards_config": [{"rate_per_day": 10, "start_date": "2026-12-01", "end_date": "2026-12-31"},
                              {"rate_per_day": 99, "start_date": "2027-01-01", "end_date": "2027-01-31"}]}
    m = R.parse_reward_market(row, "2026-12-11")
    assert m is not None and m.rate_per_day == 10 and m.yes_token == "y"
    row["rewards_config"] = []
    assert R.parse_reward_market(row, "2026-12-11") is None


def test_side_scores_follow_the_quadratic_rule():
    book = make_book("y1", bids=[(0.49, 100), (0.47, 100), (0.40, 1000), (0.485, 10)], asks=[(0.51, 200)], ts=NOW)
    bid, ask = R.side_scores(book, 0.50, 0.03, 50)
    assert bid == pytest.approx(((0.03 - 0.01) / 0.03) ** 2 * 100 + 0.0)  # 0.47 sits at the edge: 0 points
    assert ask == pytest.approx(((0.03 - 0.01) / 0.03) ** 2 * 200)


def test_evaluate_shares_the_pool_with_the_book():
    book = make_book("y1", bids=[(0.49, 300)], asks=[(0.51, 300)], ts=NOW)
    e = R.evaluate(_market(), book)
    mine = ((0.03 - 0.02) / 0.03) ** 2 * 100
    comp = ((0.03 - 0.01) / 0.03) ** 2 * 300
    assert e["share"] == pytest.approx(mine / (mine + comp))
    assert e["reward_day_usd"] == pytest.approx(100 * e["share"])
    assert e["capital_usd"] == pytest.approx(100 * (1 - 2 * 0.02))
    assert e["breakeven_cents_per_fill"] > 0


def test_analyze_keeps_empty_books_apart(tmp_path):
    full = R.evaluate(_market(), make_book("y1", bids=[(0.49, 300)], asks=[(0.51, 300)], ts=NOW))
    empty = R.evaluate(_market(rate=500), make_book("y1", bids=[(0.10, 5)], asks=[(0.90, 5)], ts=NOW))
    snap = {"generated_at": NOW.isoformat(), "with_rate": 2, "evaluated": [full, empty],
            "holding_sample": {"markets": 100, "eligible": 20}}
    res = R.analyze(snap)
    liq = next(c for c in res.cards if c.name == "recompensas.liquidez_poca_competencia")
    assert liq.speed_dependence == "alta" and liq.details["empty_markets"] == 1
    assert liq.edge_per_dollar.value == pytest.approx(full["reward_per_dollar_day"])
    assert liq.trades == 0 and liq.edge_per_dollar.n == 0  # an estimate, not a measured edge
    assert [c.name for c in res.cards] == ["recompensas.liquidez_poca_competencia"]  # the program yield is no card
    assert res.tables["tenencia"][0]["mercados_elegibles"] == 20 and not res.tables["tenencia"][0]["medido"]
    path = tmp_path / "rewards_20261211T0000Z.json"
    path.write_text(json.dumps(snap), encoding="utf-8")
    assert R.LENS.run(None, rewards_json=str(path)).lens == "recompensas"


def test_lens_is_discovered():
    assert "recompensas" in discover(strict=True)
