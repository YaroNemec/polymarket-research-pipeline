"""US sports and politics: classification from what a market says about itself, and the eeuu
lens on synthetic stores (planted edge found, calibrated prices give nothing, main lines are
picked by the price at t and never by final volume)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from pmidas.explorer.lenses import discover
from pmidas.explorer.lenses.calibration import resolve_params
from pmidas.explorer.lenses.eeuu import DEFAULTS, LENS, decision_rows, load_markets, volume_map
from pmidas.explorer.us_markets import SPREAD, TOTAL, WINNER, game_key, politics_kind, sport_kind
from test_explorer_history import add_market, add_prices, flat_history, make_store

FAST = {"n_boot": 200, "min_events": 20}
DISC = datetime(2026, 1, 10, tzinfo=UTC)
OOS = datetime(2026, 8, 1, tzinfo=UTC)


def add_game(s, cid: str, slug: str, start: datetime, price: float, payout_yes: float,
             volume: float = 50_000.0, tags=("nba",)) -> str:
    """A game market that opens 4 days before `start`, trades flat at `price` and ends 3 h after."""
    end = start + timedelta(hours=3)
    tok = add_market(s, cid, end=end, start=start - timedelta(days=4), payout_yes=payout_yes, category="sports",
                     volume=volume, event_id=game_key(slug))
    s.con.execute("UPDATE markets SET slug = ?, tags = ?, game_start_time = ? WHERE condition_id = ?",
                  [slug, list(tags), start, cid])
    add_prices(s, tok, flat_history(start - timedelta(days=4), end, price, timedelta(hours=3)))
    return tok


def test_sport_kinds_from_the_slug():
    assert sport_kind("nba-den-nop-2026-11-14", []) == ("nba", WINNER)
    assert sport_kind("nba-den-nop-2026-11-14-spread-home-1pt5", []) == ("nba", SPREAD)
    assert sport_kind("nfl-kc-buf-2026-10-01-total-47pt5", []) == ("nfl", TOTAL)
    assert sport_kind("nba-den-nop-2026-11-14-1h-spread-home-1pt5", []) == ("nba", "spread (1T/2T)")
    assert sport_kind("mlb-nyy-bos-2026-05-01-nrfi", []) == ("mlb", "carrera 1.er inning")
    assert sport_kind("nba-champion-2026", ["nba", "basketball"]) == ("nba", "futuros y premios")
    assert sport_kind("epl-ars-che-2026-01-01", ["soccer"]) is None
    assert game_key("nba-den-nop-2026-11-14-total-224pt5") == "nba-den-nop-2026-11-14"
    assert game_key("nba-den-nop-2026-11-14") == "nba-den-nop-2026-11-14"
    assert game_key("will-trump-say-tariff") is None and game_key(None) is None


@pytest.mark.parametrize("question, tags, category, kind", [
    ("Fed decreases interest rates by 25 bps after December 2026 meeting?", ["fed"], "economics", "Fed y tasas"),
    ("Will Elon Musk post 400-419 tweets from Dec 5 to Dec 12?", ["tweets-markets"], "politics", "conteo de posts"),
    ("Will the Democrats win the House in the 2026 midterms?", ["midterms"], "politics", "elecciones"),
    ("Will Trump say \"tariff\" during the press conference?", [], "mentions", "menciones («¿dirá X?»)"),
    ("Government shutdown by January 31?", ["gov-shutdown"], "politics", "Congreso y gobierno"),
    ("Trump approval rating above 45% on Dec 31?", ["trump"], "politics", "aprobación"),
    ("Will Rodrigo Paz be out as President of Bolivia by October 31?", ["world-elections"], "politics", None),
    ("Will Macron say \"Europe\" in his speech?", [], "mentions", None),
    ("Lakers vs. Celtics", ["nba"], "sports", None),
])
def test_politics_kinds(question, tags, category, kind):
    assert politics_kind(question, tags, category) == kind


def test_lens_is_discovered_and_maps_the_volume(tmp_path):
    assert discover(strict=True)["eeuu"] is LENS
    with make_store(tmp_path) as s:
        add_game(s, "g1", "nba-den-nop-2026-03-10", DISC + timedelta(days=60), 0.6, 1.0, volume=2_000_000)
        add_game(s, "g2", "nba-den-nop-2026-03-10-spread-home-1pt5", DISC + timedelta(days=60), 0.5, 0.0, volume=10)
        tok = add_market(s, "f1", end=DISC + timedelta(days=30), category="economics", volume=3_000_000,
                         question="Fed decreases interest rates by 25 bps after March 2026 meeting?")
        s.con.execute("UPDATE markets SET tags = ['fed'] WHERE condition_id = 'f1'")
        us = load_markets(s, "2025-11-01")
        vmap = volume_map(us)
    assert set(us["condition_id"]) == {"g1", "g2", "f1"}  # a 10 USD market is not dropped: no volume filter
    assert not us.set_index("condition_id").loc["f1", "has_prices"] and tok == "f1-y"
    top = vmap.iloc[0]
    assert (top.subgrupo, top.tipo, top.mercados) == ("Fed y tasas", "Fed y tasas", 1)
    assert vmap.loc[vmap["tipo"] == WINNER, "volumen_musd"].item() == pytest.approx(2.0)


def test_main_line_is_chosen_by_the_price_at_t_never_by_volume(tmp_path):
    """One game, three spread lines. The one priced closest to 50c is the main line at every
    horizon; giving the cheap alternate line all the volume (as in-game trading does when the
    cheap side wins) changes nothing."""
    start = DISC + timedelta(days=30)
    with make_store(tmp_path) as s:
        add_game(s, "main", "nba-den-nop-2026-02-09-spread-home-1pt5", start, 0.48, 1.0)
        add_game(s, "alt", "nba-den-nop-2026-02-09-spread-home-8pt5", start, 0.20, 1.0)
        add_game(s, "fav", "nba-den-nop-2026-02-09-spread-away-6pt5", start, 0.85, 0.0)
        add_game(s, "far", "nba-lal-bos-2026-02-09-total-250pt5", start, 0.10, 1.0)  # no line near 50c
        P = resolve_params(dict(FAST), DEFAULTS)
        before = decision_rows(s, load_markets(s, "2025-11-01"), P)
        s.con.execute("UPDATE markets SET volume_usd = CASE condition_id WHEN 'alt' THEN 9e6 ELSE 1 END")
        after = decision_rows(s, load_markets(s, "2025-11-01"), P)
    for df in (before, after):
        assert sorted(df["condition_id"]) == ["main"] * 3
        assert set(df["horizon"]) == {"24h", "6h", "2h"}
        assert set(df["category"]) == {"NBA · spread principal"}


def test_finds_a_planted_edge_and_words_it_for_games(tmp_path):
    """The first team trades at 40c and wins 7 games in 10: buying it is a confirmed card."""
    with make_store(tmp_path) as s:
        for prefix, first in (("d", DISC), ("o", OOS)):
            for i in range(60):
                add_game(s, f"{prefix}{i}", f"nba-a{i}-b{i}-2026-01-01", first + timedelta(hours=13 * i), 0.40,
                         1.0 if i % 10 < 7 else 0.0)
        res = LENS.run(s, **FAST)
    cards = {c.name: c for c in res.cards}
    name = "eeuu.h24h.p40_50.NBA · ganador del partido.si"
    assert name in cards, sorted(cards)
    card = cards[name]
    assert card.verdict == "prometedora" and card.lens == "eeuu" and card.edge_per_dollar.ci_low > 0.3
    assert card.title.startswith("Comprar al primer equipo cuando el primer equipo cotiza 40–50¢ a 24 horas "
                                 "del inicio del partido")
    assert "Sí" not in card.title and "inicio programado del partido" in card.description
    assert "prometedoras" in res.answer and "Deportes EE. UU." in res.answer


def test_calibrated_games_give_no_card(tmp_path):
    rng = np.random.default_rng(11)
    with make_store(tmp_path) as s:
        for prefix, first in (("d", DISC), ("o", OOS)):
            for i in range(120):
                p = float(rng.choice([0.3, 0.5, 0.7]))
                add_game(s, f"{prefix}{i}", f"nhl-a{i}-b{i}-2026-01-01", first + timedelta(hours=7 * i), p,
                         float(rng.random() < p), tags=("nhl",))
        res = LENS.run(s, **FAST)
    assert not [c for c in res.cards if c.verdict == "prometedora"]
    calib = res.tables["calibracion"]
    assert set(calib["horizonte"]) == {"24h", "6h", "2h"} and (calib["brier"] > 0.15).all()
    assert isinstance(res.tables["celdas_probadas"], pd.DataFrame) and len(res.tables["celdas_probadas"]) > 0
