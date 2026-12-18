"""Oracle contract, fetched prices and scoring: point in time and honest about costs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from pmidas import oracles
from pmidas.oracles import scoring as S
from pmidas.oracles.base import FRAME_COLUMNS, check_frame
from pmidas.oracles.prices import FetchedHistory, PriceCache

T0 = datetime(2026, 3, 1, tzinfo=UTC)
CUT = datetime(2026, 7, 1, tzinfo=UTC)


def frame(n: int, *, informative: bool, seed: int = 0, market: float = 0.5, start: datetime = T0,
          days: int = 240) -> pd.DataFrame:
    """n markets in n events; the oracle knows the outcome with 90% accuracy if informative."""
    rng = np.random.default_rng(seed)
    y = (rng.random(n) < market).astype(float)
    if informative:
        p_or = np.where(rng.random(n) < 0.9, np.where(y == 1, 0.9, 0.1), np.where(y == 1, 0.1, 0.9))
    else:
        p_or = rng.uniform(0.05, 0.95, n)
    t = [start + timedelta(days=float(d)) for d in np.linspace(0, days, n)]
    return pd.DataFrame({
        "oracle": "prueba", "condition_id": [f"c{i}" for i in range(n)], "token_id": [f"y{i}" for i in range(n)],
        "cluster": [f"e{i}" for i in range(n)], "question": [f"¿Pasa {i}?" for i in range(n)],
        "as_of": t, "t": t, "p_oracle": p_or, "p_market": market, "payout": y, "fee_rate": 0.0,
        "fee_exponent": 1.0, "start_time": [x - timedelta(days=5) for x in t],
        "closed_time": [x + timedelta(days=2) for x in t], "volume_usd": 20_000.0,
    })


def test_check_frame_rejects_what_would_look_ahead():
    good = frame(4, informative=True)
    assert list(check_frame(good).columns[: len(FRAME_COLUMNS)]) == list(FRAME_COLUMNS)
    with pytest.raises(ValueError, match="faltan columnas"):
        check_frame(good.drop(columns="cluster"))
    late = good.copy()
    late.loc[0, "as_of"] = late.loc[0, "t"] + timedelta(hours=1)
    with pytest.raises(ValueError, match="mirarían el futuro"):
        check_frame(late)
    closed = good.copy()
    closed.loc[1, "t"] = closed.loc[1, "closed_time"]
    with pytest.raises(ValueError, match="cerrado"):
        check_frame(closed)
    bad = good.copy()
    bad.loc[2, "p_oracle"] = 1.2
    with pytest.raises(ValueError, match=r"\[0, 1\]"):
        check_frame(bad)


def test_fetched_history_uses_the_explorers_availability_rule():
    pts = pd.DataFrame({
        "token_id": "A", "ts": [T0, T0 + timedelta(hours=3), T0 + timedelta(hours=6)],
        "price": [0.40, 0.50, 0.60], "bucket_seconds": 10_800,
    })
    mk = pd.DataFrame({"condition_id": ["c"], "token_id": ["A"], "closed_time": [T0 + timedelta(hours=12)]})
    with FetchedHistory(pts, mk) as h:
        dec = pd.DataFrame({"token_id": "A", "t": [T0 + timedelta(hours=x) for x in (2.99, 3, 6.5, 9)]})
        got = h.prices_at(dec)["price"].to_numpy()
    assert np.isnan(got[0])  # the first bucket is known only at its end
    assert got[1:].tolist() == [0.40, 0.50, 0.60]


def test_price_cache_refuses_the_explorer_store(tmp_path):
    with pytest.raises(ValueError, match="explorador"):
        PriceCache(tmp_path / "explorer.duckdb")
    with PriceCache(tmp_path / "o.duckdb") as cache:
        assert cache.missing(["a", "b"]) == ["a", "b"]


def test_cached_points_reads_a_cache_file_read_only(tmp_path):
    from pmidas.oracles.prices import cached_points

    assert cached_points(tmp_path / "none.duckdb", ["A"]).empty
    with PriceCache(tmp_path / "o.duckdb") as cache:
        cache.con.execute("INSERT INTO prices VALUES ('A', ?, 0.4, 10800), ('B', ?, 0.7, 10800)", [T0, T0])
    got = cached_points(tmp_path / "o.duckdb", pd.Series(["A", "A", "C"]))
    assert got["token_id"].tolist() == ["A"] and got["price"].tolist() == [0.4]
    assert str(got["ts"].dt.tz) == "UTC"


def test_trades_pay_the_ask_and_price_no_as_one_minus_yes():
    df = frame(2, informative=True)
    df["p_market"] = [0.30, 0.70]
    df["p_oracle"] = [0.60, 0.30]
    df["payout"] = [1.0, 0.0]
    tr = S.trades(check_frame(df), half_spread=0.01, min_edge=0.05)
    assert tr["side"].tolist() == ["SI", "NO"]
    assert tr["price_side"].round(6).tolist() == [0.30, 0.30]
    assert tr["ret"].round(6).tolist() == [round(1 / 0.31 - 1, 6)] * 2  # ask 0.31, both win


def test_trust_weight_finds_an_informative_oracle_and_ignores_noise():
    w_good = S.trust_weight(frame(600, informative=True))
    w_noise = S.trust_weight(frame(600, informative=False, seed=3))
    assert 0.6 < w_good.value < 1.2 and w_good.ci_low > 0.4
    assert abs(w_noise.value) < 0.15


def test_evaluate_promotes_only_an_oracle_that_beats_the_market_out_of_sample():
    good = S.evaluate(frame(600, informative=True), cutoff=CUT, n_boot=300)
    assert good.survived_discovery and good.card is not None
    assert good.card.verdict == "prometedora"
    assert good.brier_all["ganancia"].value > 0
    noise = S.evaluate(frame(600, informative=False, seed=5), cutoff=CUT, n_boot=300)
    assert noise.card is None or noise.card.verdict != "prometedora"


def test_calibration_table_counts_events():
    tab = S.calibration_table(check_frame(frame(50, informative=True)))
    assert tab["filas"].sum() == 50 and set(tab.columns) == {"tramo", "filas", "eventos", "oraculo", "mercado", "real"}


def test_discover_loads_every_oracle_module():
    found = oracles.discover(strict=True)
    for name, oracle in found.items():
        assert oracle.name == name and oracle.description and oracle.version
