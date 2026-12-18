"""Backtest engine: every test here would fail if a look-ahead trap leaked into what a leaf sees,
into the synthetic books, into the fills or into the settlement.

The builders and the spy leaf at the top are reused by the other test_explorer_backtest_* files.
The spy leaf lives in this module and is loaded the way the live registry loads any leaf
(`module = "test_explorer_backtest"`), so the engine runs it through the real path.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from pmidas.explorer.backtest import BacktestParams, load_data, run_backtest
from pmidas.explorer.backtest.data import PathHistory
from pmidas.explorer.backtest.market_data import BookModel, HistoricalMarketData, synthetic_book
from pmidas.explorer.store import ExplorerStore
from pmidas.models import Signal

D0 = datetime(2026, 8, 3, tzinfo=UTC)  # after July 2026: true 3 h buckets
OLD = datetime(2026, 3, 2, tzinfo=UTC)  # before: 12 h buckets labelled 3 h
H = timedelta(hours=1)
DAY = timedelta(days=1)


# ----------------------------------------------------------------------------------- builders


def make_store(tmp_path, name: str = "bt.duckdb") -> ExplorerStore:
    return ExplorerStore(tmp_path / name)


def add_market(store: ExplorerStore, cid: str, *, end: datetime, closed: datetime | None = None,
               start: datetime | None = None, payout_yes: float = 1.0, event_id: str | None = None,
               neg_risk_id: str | None = None, category: str = "politics", volume: float = 50_000.0,
               fee_type: str | None = None, taker_rate: float = 0.0, exponent: float = 1.0) -> str:
    """Resolved binary market with tokens `<cid>-y` (outcome 0) and `<cid>-n`. Returns the Yes token."""
    closed = closed or end
    start = start or end - timedelta(days=20)
    store.con.execute(
        "INSERT INTO markets (condition_id, question, slug, event_id, category, neg_risk, neg_risk_id, resolved, "
        "start_time, end_time, closed_time, volume_usd, liquidity_usd, tick_size, min_order_size, taker_fee_rate, "
        "maker_fee_rate, fee_type, fee_rate, fee_exponent, n_outcomes, closed, resolution_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, TRUE, ?, ?, ?, ?, 123456, 0.001, 5, ?, 0, ?, ?, ?, 2, TRUE, 'resolved')",
        [cid, f"¿{cid}?", cid, event_id or f"ev-{cid}", category, neg_risk_id is not None, neg_risk_id,
         start, end, closed, volume, taker_rate, fee_type, taker_rate, exponent],
    )
    store.con.execute("INSERT INTO outcomes VALUES (?, ?, 0, 'Yes', NULL, ?, ?), (?, ?, 1, 'No', NULL, ?, ?)",
                      [f"{cid}-y", cid, payout_yes == 1.0, payout_yes, f"{cid}-n", cid, payout_yes == 0.0,
                       1.0 - payout_yes])
    return f"{cid}-y"


def add_prices(store: ExplorerStore, token: str, points) -> None:
    """points: (ts, price) or (ts, price, bucket_seconds); bucket 10800 by default."""
    store.con.executemany("INSERT INTO prices VALUES (?, ?, ?, ?)",
                          [(token, p[0], p[1], p[2] if len(p) > 2 else 10800) for p in points])


def flat(start: datetime, end: datetime, price: float, every: timedelta = 3 * H):
    out, t = [], start
    while t < end:
        out.append((t, price))
        t += every
    return out


# ---------------------------------------------------------------------------------- spy leaf

SEEN: list = []  # (kind, now, payload)


class SpyLeaf:
    """Selects everything, records what it sees, and (if `fair` is given) asks to buy one side."""

    name = "spy"

    def __init__(self, params):
        self.p = dict(params)

    def select(self, markets, now):
        SEEN.append(("select", now, list(markets)))
        return list(markets)

    def signals(self, snap):
        SEEN.append(("snap", snap.now, snap))
        for m in snap.markets.values():
            for o in m.outcomes:
                pts = snap.history.prices(o.token_id, snap.now - 400 * DAY, snap.now + 400 * DAY)
                SEEN.append(("history", snap.now, (o.token_id, pts, snap.history.price_at(o.token_id, snap.now + 400 * DAY))))
        fair = self.p.get("fair")
        if fair is None:
            return []
        out = []
        for m in snap.markets.values():
            if m.closed:
                continue
            tok = m.outcomes[1 if self.p.get("side") == "no" else 0].token_id
            if tok in snap.books:
                out.append(Signal("spy", tok, m.condition_id, float(fair), min_edge=self.p.get("min_edge", 0.02),
                                  resolves_by=m.end_time))
        return out


def build(params):
    return SpyLeaf(params)


VALIDATED = False


def spy_params(start, end, **kw) -> BacktestParams:
    lp = {"module": "test_explorer_backtest", **kw.pop("leaf_params", {})}
    return BacktestParams(leaf="spy", start=start, end=end, leaf_params=lp, **kw)


@pytest.fixture(autouse=True)
def _reset_spy():
    SEEN.clear()
    yield
    SEEN.clear()


@pytest.fixture
def store(tmp_path):
    s = make_store(tmp_path)
    yield s
    s.close()


# ------------------------------------------------------------------------- what a leaf sees


def test_early_closed_market_shows_no_future_fields_and_vanishes_at_the_close(store):
    """'Will X happen by <date>?' closed 10 days early because X happened: at no step may the
    leaf see the close, the winner, the final volume or the liquidity, and after the close it
    must not see the market at all."""
    end, closed = D0 + 20 * DAY, D0 + 5 * DAY
    big = add_market(store, "early", start=D0 - DAY, end=end, closed=closed, payout_yes=1.0, volume=9_000_000)
    small = add_market(store, "small", start=D0 - DAY, end=end, volume=6_000)
    add_prices(store, big, flat(D0 - DAY, closed, 0.40))
    add_prices(store, small, flat(D0 - DAY, end, 0.50))
    data = load_data(store, D0, D0 + 15 * DAY)
    run_backtest(data, spy_params(D0, D0 + 15 * DAY, step=6 * H))
    seen_markets = [m for kind, _, ms in SEEN if kind == "select" for m in ms]
    seen_markets += [m for kind, _, snap in SEEN if kind == "snap" for m in snap.markets.values() if not m.closed]
    assert seen_markets
    for m in seen_markets:
        assert m.closed_time is None and m.resolution_status is None and m.liquidity_usd is None
        assert m.volume_usd == 10_000.0  # the placeholder, the same for 9 M and 6 k
        assert all(o.winner is None and o.payout is None for o in m.outcomes)
        assert m.tick_size == 0.01  # the stored tick (0.001) is the FINAL one
    for kind, now, ms in SEEN:
        if kind == "select":
            assert ("early" in {m.condition_id for m in ms}) == (now < closed)


def test_universe_needs_a_start_and_only_open_markets(store):
    tok = add_market(store, "late", start=D0 + 3 * DAY, end=D0 + 9 * DAY)
    add_prices(store, tok, flat(D0 + 3 * DAY, D0 + 9 * DAY, 0.5))
    md = HistoricalMarketData(load_data(store, D0, D0 + 10 * DAY))
    md.set_now(D0 + DAY)
    assert md.markets() == [] and md.market("late") is None
    md.set_now(D0 + 4 * DAY)
    assert [m.condition_id for m in md.markets()] == ["late"]
    md.set_now(D0 + 2 * DAY)  # the clock can go back (walk-forward reuses the data)
    assert md.markets() == []


def test_post_close_and_settlement_points_never_reach_books_history_or_fills(store):
    closed = D0 + 3 * DAY
    tok = add_market(store, "m", start=D0 - DAY, end=D0 + 9 * DAY, closed=closed, payout_yes=0.0)
    add_prices(store, tok, flat(D0 - DAY, closed, 0.70))
    add_prices(store, tok, [(closed + 3 * H * i, 0.0005) for i in range(12)])  # history keeps going
    add_prices(store, tok, [(closed + H, 0.0, 0)])  # settlement point
    data = load_data(store, D0, D0 + 6 * DAY)
    md = HistoricalMarketData(data)
    md.set_now(closed + 2 * DAY)
    assert md.books([tok, "m-n"]) == {}
    hist = PathHistory(data, closed + 2 * DAY)
    pts = hist.prices(tok, D0 - 9 * DAY, D0 + 99 * DAY)
    assert pts and all(p == pytest.approx(0.70) for _, p in pts)
    assert all(a <= closed for a, _ in pts)
    # a resting YES bid at 0.70 would fill on the post-close 0.0005 prices (and lose: Yes pays 0)
    res = run_backtest(data, spy_params(D0, D0 + 6 * DAY, leaf_params={"fair": 0.75}))
    assert res.fills == [] and res.final_equity == pytest.approx(1000.0)
    assert res.counters["órdenes_enviadas"] > 0


def test_old_12h_buckets_are_not_known_before_their_end(store):
    """Before July 2026 a point labelled 10800 s at 12:00 summarizes trading until 24:00: the news
    at 17:00 must not reach the book at 15:00 or 20:00."""
    day = OLD + 10 * DAY
    tok = add_market(store, "fomc", start=OLD, end=day + 40 * H, closed=day + 40 * H)
    add_prices(store, tok, [(OLD + 12 * H * i, 0.60) for i in range(20)])
    add_prices(store, tok, [(day + 12 * H, 0.97), (day + 24 * H, 0.97)])
    md = HistoricalMarketData(load_data(store, OLD, day + 2 * DAY))
    for hour, mid in ((15, 0.60), (20, 0.60), (23, 0.60), (24, 0.97)):
        md.set_now(day + hour * H)
        book = md.books([tok])[tok]
        assert book.mid == pytest.approx(mid, abs=0.011), hour


def test_3h_bucket_known_only_at_its_end(store):
    tok = add_market(store, "m3", start=D0 - DAY, end=D0 + 5 * DAY)
    add_prices(store, tok, flat(D0 - DAY, D0, 0.30) + [(D0, 0.80), (D0 + 3 * H, 0.80)])
    md = HistoricalMarketData(load_data(store, D0, D0 + DAY))
    md.set_now(D0 + 2 * H)
    assert md.books([tok])[tok].mid == pytest.approx(0.30, abs=0.011)
    md.set_now(D0 + 3 * H)
    assert md.books([tok])[tok].mid == pytest.approx(0.80, abs=0.011)


def test_history_given_to_the_leaf_is_clipped_at_now(store):
    tok = add_market(store, "h", start=D0 - DAY, end=D0 + 9 * DAY)
    add_prices(store, tok, flat(D0 - DAY, D0 + 9 * DAY, 0.5)[:-1] + [(D0 + 9 * DAY - 3 * H, 0.99)])
    data = load_data(store, D0, D0 + 4 * DAY)
    run_backtest(data, spy_params(D0, D0 + 4 * DAY, step=12 * H))
    checked = 0
    for kind, now, payload in SEEN:
        if kind != "history":
            continue
        token, pts, last = payload
        assert all(a <= now for a, _ in pts)
        if token == tok and pts:
            assert last == pytest.approx(0.5)  # price_at(far future) is the price known now
            checked += 1
    assert checked > 0


def test_no_side_book_mirrors_yes():
    model = BookModel(half_spread=0.01)
    yes = synthetic_book("y", 0.93, D0, model)
    no = synthetic_book("n", 0.07, D0, model)
    assert (yes.best_bid, yes.best_ask) == (0.92, 0.94)
    assert (no.best_bid, no.best_ask) == pytest.approx((0.06, 0.08))
    near = synthetic_book("y", 0.975, D0, model)  # beyond 96c the tick is 0.001
    assert near.tick_size == 0.001 and near.best_ask == pytest.approx(0.985) and near.best_bid == pytest.approx(0.965)
    flat_book = synthetic_book("y", 0.5, D0, BookModel(half_spread=0.0))
    assert flat_book.best_ask - flat_book.best_bid == pytest.approx(0.01)


def test_stale_price_gives_no_book(store):
    tok = add_market(store, "s", start=D0 - 9 * DAY, end=D0 + 9 * DAY)
    add_prices(store, tok, flat(D0 - 9 * DAY, D0 - 3 * DAY, 0.5))
    md = HistoricalMarketData(load_data(store, D0, D0 + DAY), BookModel(max_price_age=2 * DAY))
    md.set_now(D0)
    assert md.books([tok]) == {}
    assert md.with_prices(md.market("s")).outcomes[0].price is None


def test_market_view_closes_then_resolves_after_the_delay(store):
    closed = D0 + 2 * DAY
    tok = add_market(store, "r", start=D0 - DAY, end=closed, payout_yes=0.5)
    add_prices(store, tok, flat(D0 - DAY, closed, 0.5))
    md = HistoricalMarketData(load_data(store, D0, D0 + 5 * DAY), resolution_delay=6 * H)
    md.set_now(closed - H)
    assert not md.market("r").closed
    md.set_now(closed + 5 * H)
    m = md.market("r")
    assert m.closed and not m.accepting_orders and m.closed_time == closed
    assert all(o.payout is None and o.winner is None for o in m.outcomes)
    md.set_now(closed + 6 * H)
    assert [o.payout for o in md.market("r").outcomes] == [0.5, 0.5]


def test_bulk_paths_agree_with_store_history(store):
    """One availability rule: the engine's bulk loader and history.StoreHistory see the same points."""
    from pmidas.explorer.history import StoreHistory

    a = add_market(store, "a", start=OLD - 5 * DAY, end=OLD + 9 * DAY, closed=OLD + 4 * DAY)
    b = add_market(store, "b", start=D0 - DAY, end=D0 + 9 * DAY)
    add_prices(store, a, [(OLD - 5 * DAY + 12 * H * i, 0.4 + 0.01 * i) for i in range(16)])
    add_prices(store, b, flat(D0 - DAY, D0 + 2 * DAY, 0.2) + [(D0 + 3 * DAY, 0.3), (D0 + 3 * DAY + 3 * H, 0.0, 0)])
    data = load_data(store, OLD - 9 * DAY, D0 + 9 * DAY)
    far = D0 + 400 * DAY
    hist, ours = StoreHistory(store), PathHistory(data, far)
    for tok in (a, "a-n", b, "b-n"):
        mine, theirs = ours.prices(tok, OLD - 99 * DAY, far), hist.prices(tok, OLD - 99 * DAY, far)
        assert mine and [t for t, _ in mine] == [t for t, _ in theirs]
        assert [p for _, p in mine] == pytest.approx([p for _, p in theirs])
        for t in (OLD, OLD + 2 * DAY, D0 + DAY, D0 + 4 * DAY):
            assert ours.price_at(tok, t) == pytest.approx(hist.price_at(tok, t))
