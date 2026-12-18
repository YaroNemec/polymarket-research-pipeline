"""Calibration lens on synthetic stores: finds a planted edge, finds nothing in calibrated
data, and is not fooled by the look-ahead traps (early close, 12 h buckets labelled 3 h)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from pmidas.explorer.lenses import discover
from pmidas.explorer.lenses.calibration import LENS, bucket_labels, resolve_params, DEFAULTS
from test_explorer_history import add_market, add_prices, flat_history, make_store

FAST = {"n_boot": 200, "min_events": 20, "horizons": "1d,7d"}
DISC_END = datetime(2026, 2, 1, tzinfo=UTC)  # discovery markets end Feb-May 2026
OOS_END = datetime(2026, 8, 1, tzinfo=UTC)  # confirmation markets end Aug-Nov 2026


def plant(store, prefix: str, n: int, first_end: datetime, price: float, win_every: int, **kw) -> None:
    """n independent markets whose Yes trades flat at `price` and wins one time in `win_every`."""
    for i in range(n):
        end = first_end + timedelta(hours=13 * i)
        tok = add_market(store, f"{prefix}{i}", end=end, start=end - timedelta(days=12),
                         payout_yes=1.0 if i % win_every == 0 else 0.0, **kw)
        add_prices(store, tok, flat_history(end - timedelta(days=12), end, price, timedelta(hours=12)))


def test_lens_is_discovered_and_validates_params():
    assert discover(strict=True)["calibracion"] is LENS
    with pytest.raises(ValueError, match="desconocidos"):
        resolve_params({"horizonte": "1d"}, DEFAULTS)
    assert resolve_params({"q": "0.05", "half_spreads": "0.01,0.02"}, DEFAULTS)["half_spreads"] == (0.01, 0.02)
    assert list(bucket_labels(np.array([0.0, 0.019, 0.02, 0.5, 0.97, 1.0]))) == [
        "00-02", "00-02", "02-05", "50-60", "95-98", "98-100"]


def test_finds_a_planted_longshot_underpricing(tmp_path):
    """Yes at 3c that wins one time in three: buying Yes is worth ~+900%: a card, confirmed."""
    with make_store(tmp_path) as s:
        plant(s, "d", 60, DISC_END, 0.03, 3)
        plant(s, "o", 60, OOS_END, 0.03, 3)
        res = LENS.run(s, **FAST)
    cards = {c.name: c for c in res.cards}
    assert "calibracion.h7d.p02_05.todas.si" in cards
    card = cards["calibracion.h7d.p02_05.todas.si"]
    assert card.verdict == "prometedora" and card.edge_per_dollar.ci_low > 1.0
    assert card.events == 60 and card.speed_dependence == "ninguna"
    assert card.details["descubrimiento"]["sobrevive_bh"]
    assert set(card.details["sensibilidad_medio_spread"]) == {"0.5c", "1c", "2c"}
    assert "SÍ" in card.title and "3" not in card.name.split(".")[0]
    calib = res.tables["calibracion"]
    row = calib[(calib.horizonte == "7d") & (calib.tramo_centavos == "02-05") & (calib.categoria == "todas")].iloc[0]
    assert row.frecuencia == pytest.approx(40 / 120) and row.precio_medio == pytest.approx(0.03)
    assert "prometedoras" in res.answer


def test_calibrated_prices_give_no_card(tmp_path):
    """Prices equal to the true win rate: spread and fees leave nothing."""
    rng = np.random.default_rng(7)
    with make_store(tmp_path) as s:
        for prefix, first in (("d", DISC_END), ("o", OOS_END)):
            for i in range(150):
                p = float(rng.choice([0.03, 0.2, 0.5, 0.8, 0.97]))
                end = first + timedelta(hours=7 * i)
                tok = add_market(s, f"{prefix}{i}", end=end, start=end - timedelta(days=10),
                                 payout_yes=float(rng.random() < p))
                add_prices(s, tok, flat_history(end - timedelta(days=10), end, p, timedelta(hours=12)))
        res = LENS.run(s, **FAST)
    assert not [c for c in res.cards if c.verdict == "prometedora"]
    assert len(res.tables["celdas_probadas"]) > 0


def test_early_closed_markets_do_not_create_a_fake_edge(tmp_path):
    """"Will X happen by <date>?" closing early because X happened: until the news the Yes
    trades at 3c, then 97c for a few hours, then it closes. Anchored on closed_time - h these
    look like 3c tickets that always win (a fake +3000%). Anchored on the scheduled end they
    were already closed: no rows."""
    with make_store(tmp_path) as s:
        for prefix, first in (("d", DISC_END), ("o", OOS_END)):
            for i in range(40):
                end = first + timedelta(days=30) + timedelta(hours=13 * i)
                closed = end - timedelta(days=20)
                tok = add_market(s, f"{prefix}{i}", end=end, closed=closed, start=closed - timedelta(days=9),
                                 payout_yes=1.0)
                add_prices(s, tok, flat_history(closed - timedelta(days=9), closed - timedelta(hours=6), 0.03,
                                                timedelta(hours=3)))
                add_prices(s, tok, flat_history(closed - timedelta(hours=6), closed, 0.97, timedelta(hours=3)))
                add_prices(s, tok, [(closed + timedelta(hours=3 * k), 0.9995) for k in range(8)])
                add_prices(s, tok, [(closed + timedelta(hours=1), 1.0, 0)])
        res = LENS.run(s, **FAST)
    assert res.cards == ()
    assert "Todavía no hay precios" in res.answer  # every decision time falls after the close


def test_12h_buckets_labelled_3h_do_not_leak_the_outcome(tmp_path):
    """Coin flips priced 50c. The bucket starting 4 h before the decision already shows the
    outcome (97c / 3c) because the news came 2 h after the decision. With a 3 h width it would
    look known at t - 1 h and make 95-98c and 2-5c cells that never miss (fake cards); with the
    true 12 h width the lens sees 50c."""
    with make_store(tmp_path) as s:
        for prefix, first in (("d", DISC_END), ("o", OOS_END)):
            for i in range(60):
                end = first + timedelta(days=i, hours=16)  # t(1d) = 16:00; buckets at 00:00 / 12:00
                win = i % 2 == 0
                tok = add_market(s, f"{prefix}{i}", end=end, start=end - timedelta(days=12),
                                 payout_yes=1.0 if win else 0.0)
                t = end - timedelta(days=1)
                add_prices(s, tok, flat_history(end - timedelta(days=12, hours=16), t - timedelta(hours=4), 0.5,
                                                timedelta(hours=12)))
                add_prices(s, tok, flat_history(t - timedelta(hours=4), end, 0.97 if win else 0.03,
                                                timedelta(hours=12)))
        res = LENS.run(s, **{**FAST, "horizons": "1d"})
    calib = res.tables["calibracion"]
    assert set(calib.tramo_centavos) == {"50-60"}
    assert res.cards == ()
