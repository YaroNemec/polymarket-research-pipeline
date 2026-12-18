"""Point-in-time prices: every test here would fail if a look-ahead trap slipped back in.

The synthetic-store builders at the top are reused by the lens and report tests.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from pmidas.explorer import evaluation as E
from pmidas.explorer import history as H
from pmidas.explorer.store import ExplorerStore
from pmidas.models import FeeSchedule

D0 = datetime(2026, 3, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)


# ------------------------------------------------------------------------------ builders


def make_store(tmp_path, name: str = "explorer.duckdb") -> ExplorerStore:
    return ExplorerStore(tmp_path / name)


def add_market(store: ExplorerStore, cid: str, *, end: datetime, closed: datetime | None = None,
               start: datetime | None = None, payout_yes: float = 1.0, event_id: str | None = None,
               neg_risk_id: str | None = None, category: str = "politics", volume: float = 50_000.0,
               fee_type: str | None = None, taker_rate: float = 0.0, exponent: float | None = 1.0,
               question: str | None = None, recurring_kind: str | None = None) -> str:
    """A resolved binary market with tokens `<cid>-y` (outcome 0) and `<cid>-n`. Returns the Yes token."""
    closed = closed or end
    start = start or end - timedelta(days=60)
    store.con.execute(
        "INSERT INTO markets (condition_id, question, event_id, category, neg_risk, neg_risk_id, resolved, "
        "start_time, end_time, closed_time, volume_usd, taker_fee_rate, maker_fee_rate, fee_type, fee_rate, "
        "fee_exponent, n_outcomes, recurring_kind, closed) VALUES (?, ?, ?, ?, ?, ?, TRUE, ?, ?, ?, ?, ?, 0, ?, ?, ?, 2, ?, TRUE)",
        [cid, question or f"¿{cid}?", event_id or f"ev-{cid}", category, neg_risk_id is not None, neg_risk_id,
         start, end, closed, volume, taker_rate, fee_type, taker_rate, exponent, recurring_kind],
    )
    win = payout_yes == 1.0
    store.con.execute("INSERT INTO outcomes VALUES (?, ?, 0, 'Yes', NULL, ?, ?), (?, ?, 1, 'No', NULL, ?, ?)",
                      [f"{cid}-y", cid, win, payout_yes, f"{cid}-n", cid, payout_yes == 0.0, 1.0 - payout_yes])
    return f"{cid}-y"


def add_prices(store: ExplorerStore, token: str, points) -> None:
    """points: iterable of (ts, price) or (ts, price, bucket_seconds); bucket defaults to 10800."""
    rows = [(token, p[0], p[1], p[2] if len(p) > 2 else 10800) for p in points]
    if not rows:
        return
    df = pd.DataFrame(rows, columns=["token_id", "ts", "price", "bucket_seconds"])
    store.con.register("_new_prices", df)
    try:
        store.con.execute("INSERT INTO prices SELECT token_id, ts, price, bucket_seconds FROM _new_prices")
    finally:
        store.con.unregister("_new_prices")


def flat_history(start: datetime, end: datetime, price: float, every: timedelta = timedelta(hours=12)):
    out, t = [], start
    while t < end:
        out.append((t, price))
        t += every
    return out


@pytest.fixture
def store(tmp_path):
    s = make_store(tmp_path)
    yield s
    s.close()


# ----------------------------------------------------------------------------- the rule


def test_12h_points_labelled_3h_do_not_leak_the_next_nine_hours(store):
    """The FOMC case: the last bucket starts at 12:00 (labelled 10800), the news comes at 17:00
    and the market closes at 21:00. That point reflects trading until 24:00, so at 15:00 or
    20:00 the only price known is the 00:00 one."""
    day = D0 + timedelta(days=10)
    tok = add_market(store, "fomc", end=day + timedelta(hours=21), closed=day + timedelta(hours=21))
    pts = [(D0 + timedelta(hours=12 * i), 0.60) for i in range(20)]  # 12 h apart up to day 00:00
    pts.append((day + timedelta(hours=12), 0.99))  # moved by the 17:00 news
    add_prices(store, tok, pts)
    hist = H.StoreHistory(store)
    for hour in (15, 17, 20):  # old rule (+3 h) would have said 0.99 from 15:00
        assert hist.price_at(tok, day + timedelta(hours=hour)) == pytest.approx(0.60)
    # vectorized helper agrees
    got = H.prices_at(store, pd.DataFrame({"token_id": [tok] * 3, "t": [day + timedelta(hours=h) for h in (15, 17, 20)]}))
    assert np.allclose(got["price"], 0.60)
    # the 12:00 point is known at 24:00, which is after the close: never tradable
    assert all(p == pytest.approx(0.60) for _, p in hist.prices(tok, D0, day + timedelta(days=2)))


def test_prices_at_reports_the_start_of_the_point_it_used(store):
    """price_ts is the bucket start of the point a price came from: the time at which outside
    data must be read to compare with that price."""
    tok = add_market(store, "pts", end=D0 + timedelta(days=5))
    add_prices(store, tok, [(D0, 0.3), (D0 + 3 * HOUR, 0.4), (D0 + 6 * HOUR, 0.5)])
    got = H.prices_at(store, pd.DataFrame({"token_id": [tok] * 3, "t": [D0 + 2 * HOUR, D0 + 7 * HOUR, D0 + 9 * HOUR]}))
    assert np.isnan(got["price"].iloc[0]) and pd.isna(got["price_ts"].iloc[0])  # nothing known yet
    assert np.allclose(got["price"].iloc[1:], [0.4, 0.5])
    assert list(got["price_ts"].iloc[1:]) == [pd.Timestamp(D0 + 3 * HOUR), pd.Timestamp(D0 + 6 * HOUR)]
    assert list(got["available_at"].iloc[1:]) == [pd.Timestamp(D0 + 6 * HOUR), pd.Timestamp(D0 + 9 * HOUR)]
    empty = H.prices_at(store, pd.DataFrame({"token_id": pd.Series(dtype=str), "t": pd.Series(dtype="datetime64[ns, UTC]")}))
    assert {"price", "available_at", "age_hours", "price_ts"} <= set(empty.columns)


def test_first_point_uses_the_gap_to_the_next_one(store):
    tok = add_market(store, "m1", end=D0 + timedelta(days=5))
    add_prices(store, tok, [(D0, 0.3), (D0 + 12 * HOUR, 0.4)])
    pts = H.StoreHistory(store).prices(tok, D0, D0 + timedelta(days=3))
    assert pts == [(D0 + 12 * HOUR, 0.3), (D0 + 24 * HOUR, 0.4)]
    assert H.StoreHistory(store).price_at(tok, D0 + 11 * HOUR) is None


def test_true_3h_buckets_keep_their_width(store):
    tok = add_market(store, "m3", end=D0 + timedelta(days=5))
    add_prices(store, tok, [(D0 + 3 * i * HOUR, 0.1 * i) for i in range(1, 5)])
    pts = H.StoreHistory(store).prices(tok, D0, D0 + timedelta(days=3))
    assert [a for a, _ in pts] == [D0 + 3 * (i + 1) * HOUR for i in range(1, 5)]


def test_settlement_and_post_close_points_are_never_tradable(store):
    closed = D0 + timedelta(days=3)
    tok = add_market(store, "m2", end=D0 + timedelta(days=9), closed=closed, payout_yes=1.0)
    add_prices(store, tok, flat_history(D0, closed, 0.7, timedelta(hours=3)))
    add_prices(store, tok, [(closed + 3 * HOUR * i, 0.0005) for i in range(8)])  # history keeps going
    add_prices(store, tok, [(closed + timedelta(hours=1), 1.0, 0)])  # settlement point
    hist = H.StoreHistory(store)
    pts = hist.prices(tok, D0, D0 + timedelta(days=30))
    assert pts and all(p == pytest.approx(0.7) for _, p in pts)
    assert hist.price_at(tok, closed + timedelta(hours=6)) == pytest.approx(0.7)  # last pre-close price
    assert hist.price_at(tok, closed + timedelta(days=5)) is None  # stale beyond max_age


def test_no_token_is_one_minus_yes_and_max_age(store):
    tok = add_market(store, "m4", end=D0 + timedelta(days=9))
    add_prices(store, tok, flat_history(D0, D0 + timedelta(days=2), 0.8, timedelta(hours=3)))
    hist = H.StoreHistory(store)
    t = D0 + timedelta(days=1)
    assert hist.price_at("m4-n", t) == pytest.approx(0.2)
    assert hist.price_at("m4-n", t + timedelta(days=4)) is None  # last price known at D0 + 2d
    assert hist.price_at("m4-n", t + timedelta(days=4), max_age=timedelta(days=5)) == pytest.approx(0.2)
    assert hist.price_at("unknown", t) is None
    with pytest.raises(ValueError):
        hist.price_at(tok, datetime(2026, 3, 2))


def test_bulk_points_match_the_single_token_view(store):
    a = add_market(store, "a", end=D0 + timedelta(days=9))
    b = add_market(store, "b", end=D0 + timedelta(days=9))
    add_prices(store, a, [(D0 + 12 * HOUR * i, 0.5 + 0.01 * i) for i in range(6)])
    add_prices(store, b, [(D0 + 3 * HOUR * i, 0.2) for i in range(6)])
    df = H.tradable_points(store, [a, b])
    hist = H.StoreHistory(store)
    for tok in (a, b):
        sub = df[df.token_id == tok]
        assert list(zip(sub.available_at.dt.to_pydatetime(), sub.price)) == hist.prices(tok, D0, D0 + timedelta(days=9))


# ----------------------------------------------------------------------------- the grid


def test_horizon_grid_anchors_on_end_time_and_drops_markets_already_closed(store):
    """Early close: "Will X happen by Dec 31?" closed on Dec 10 because X happened. At 1 and 7
    days before the scheduled end it was already closed (not a candidate); at 30 days it was
    open and its price is the one known then, not the 0.99 of the close."""
    end = datetime(2026, 12, 31, tzinfo=UTC)
    closed = datetime(2026, 12, 10, tzinfo=UTC)
    tok = add_market(store, "early", end=end, closed=closed, start=datetime(2026, 10, 1, tzinfo=UTC))
    add_prices(store, tok, flat_history(datetime(2026, 10, 1, tzinfo=UTC), closed - timedelta(days=1), 0.10,
                                        timedelta(hours=3)))
    add_prices(store, tok, flat_history(closed - timedelta(days=1), closed, 0.99, timedelta(hours=3)))
    hz = {"1d": timedelta(days=1), "7d": timedelta(days=7), "30d": timedelta(days=30)}
    df = H.horizon_prices(store, hz)
    assert list(df.horizon) == ["30d"]
    assert df.price.iloc[0] == pytest.approx(0.10)
    assert df.t.iloc[0] == end - timedelta(days=30)


def test_horizon_grid_marks_stale_prices_and_filters_the_universe(store):
    end = D0 + timedelta(days=20)
    a = add_market(store, "fresh", end=end)
    b = add_market(store, "stale", end=end)
    add_market(store, "recurring", end=end, recurring_kind="updown_5m")
    add_market(store, "small", end=end, volume=100.0)
    add_prices(store, a, flat_history(D0, end, 0.4, timedelta(hours=3)))
    add_prices(store, b, flat_history(D0, D0 + timedelta(days=2), 0.4, timedelta(hours=3)))
    for cid in ("recurring", "small"):
        add_prices(store, f"{cid}-y", flat_history(D0, end, 0.4, timedelta(hours=3)))
    df = H.horizon_prices(store, {"1d": timedelta(days=1)}, max_age=timedelta(days=1))
    assert set(df.condition_id) == {"fresh", "stale"}
    assert df.set_index("condition_id").price.isna().to_dict() == {"fresh": False, "stale": True}


def test_clusters_join_events_and_neg_risk_sets():
    ev = ["e1", "e1", "e2", "e3", None, None]
    nr = [None, None, "n1", "n1", None, "n9"]
    cid = ["a", "b", "c", "d", "e", "f"]
    got = H.cluster_ids(ev, nr, cid)
    assert got[0] == got[1] and got[2] == got[3]
    assert len({got[0], got[2], got[4], got[5]}) == 4


# ----------------------------------------------------------------------------- costs


def test_buy_cost_rounds_up_to_the_tick_caps_and_adds_the_core_fee():
    ask, cost = E.buy_cost(np.array([0.50, 0.953, 0.995, 0.02]), 0.01, rate=0.05, exponent=1.0)
    assert np.allclose(ask, [0.51, 0.963, 0.999, 0.03])
    fees = [FeeSchedule(taker_rate=0.05).taker_fee(1.0, a) for a in ask]
    assert np.allclose(cost - ask, fees)
    assert E.check_fee_matches_core(0.25, 2.0, 0.93)
    _, free = E.buy_cost(0.9, 0.005)
    assert float(free) == pytest.approx(0.91)


def test_preload_fills_the_cache_with_the_same_answers(store):
    a = add_market(store, "pa", end=D0 + timedelta(days=9))
    add_prices(store, a, [(D0 + 12 * HOUR * i, 0.5 + 0.01 * i) for i in range(6)])
    b = add_market(store, "pb", end=D0 + timedelta(days=9))
    add_prices(store, b, [(D0 + 3 * HOUR * i, 0.2) for i in range(6)])
    single = H.StoreHistory(store)
    bulk = H.StoreHistory(store)
    bulk.preload([a, "pa-n", b, "pb-n", "nada"])
    assert set(bulk._cache) == {a, "pa-n", b, "pb-n", "nada"}
    for tok in (a, "pa-n", b, "pb-n", "nada"):
        assert bulk.prices(tok, D0, D0 + timedelta(days=9)) == single.prices(tok, D0, D0 + timedelta(days=9))


def test_horizons_need_a_unit():
    assert E.parse_horizons("6h, 1d,2w") == {"6h": 6 * HOUR, "1d": timedelta(days=1), "2w": timedelta(weeks=2)}
    assert E.parse_horizons(["30m"]) == {"30m": timedelta(minutes=30)}
    with pytest.raises(ValueError):
        E.parse_horizons("7")  # a bare number would silently mean minutes
