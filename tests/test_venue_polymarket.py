"""Read layer: HTTP pacing/retries, Gamma/CLOB/Data API parsing, PolymarketMarketData.

Offline by default (fixtures in tests/fixtures/api/ through httpx.MockTransport). The smoke tests
marked `network` hit the real public APIs: uv run pytest -m network
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from pmidas.explorer.labels import recurring_kind
from pmidas.models import Market
from pmidas.venue.base import MarketData
from pmidas.venue.clob import ClobClient
from pmidas.venue.data_api import DataApiClient
from pmidas.venue.gamma import GammaClient, MarketFilter
from pmidas.venue.http import USER_AGENT, ApiError, HttpClient, RateLimiter, TokenBucket
from pmidas.venue.parse import category_of, parse_book, parse_dt, parse_market, token_ids
from pmidas.venue.polymarket import PolymarketMarketData
from polymarket_fakes import (
    ETH_1H, FEE_OPEN, HAWKS, V2_OPEN, ZEC_5M, FakeApi, Seq, Sleeps, load, make_http, market_raw,
)

# ----------------------------------------------------------------------------------- parsing


def test_parse_dt_accepts_every_spelling_the_apis_use():
    want = datetime(2025, 4, 19, 5, 45, 53, tzinfo=UTC)
    assert parse_dt("2025-04-19 05:45:53+00") == want
    assert parse_dt("2025-04-19T05:45:53Z") == want
    assert parse_dt(int(want.timestamp())) == want
    assert parse_dt(str(int(want.timestamp() * 1000))) == want
    assert parse_dt("2025-06-23") == datetime(2025, 6, 23, tzinfo=UTC)
    assert parse_dt("2026-12-09 13:19:30.46549+00").microsecond == 465490
    assert parse_dt("") is None and parse_dt(None) is None and parse_dt("not a date") is None


def test_v1_resolved_neg_risk_market():
    m = parse_market(market_raw(HAWKS))
    assert m.protocol_version == 1 and m.closed and not m.accepting_orders
    assert m.resolved and [o.winner for o in m.outcomes] == [False, True]
    assert [o.label for o in m.outcomes] == ["Yes", "No"]
    assert m.neg_risk and m.neg_risk_id and m.category == "sports"
    assert m.tick_size == 0.001 and m.min_order_size == 5
    assert m.fees.taker_rate == 0 and m.fees.maker_rate == 0  # 2025 market: no fees
    assert m.closed_time == datetime(2025, 4, 19, 5, 45, 53, tzinfo=UTC)
    assert m.event_id == "12815" and m.event_slug == "nba-champion-2024-2025"
    assert "nba" in m.tags and m.volume_usd > 1e7 and m.market_id == "507856"
    assert m.token_ids == tuple(json.loads(market_raw(HAWKS)["clobTokenIds"]))


def test_v2_market_trades_with_position_ids():
    raw = market_raw(V2_OPEN)
    m = parse_market(raw)
    assert m.protocol_version == 2 and m.accepting_orders and not m.resolved
    assert list(m.token_ids) == [str(x) for x in raw["positionIds"]]
    # The version decides, even when both id lists are present and differ.
    raw["clobTokenIds"] = json.dumps(["111", "222"])
    assert token_ids(raw) == [str(x) for x in raw["positionIds"]]
    raw["version"] = "v1"
    assert token_ids(raw) == ["111", "222"]


def test_fees_come_from_the_market_fee_schedule():
    raw = market_raw(FEE_OPEN)
    m = parse_market(raw)
    assert raw["feesEnabled"] is True
    assert m.fees.taker_rate == pytest.approx(raw["feeSchedule"]["rate"])
    assert m.fees.maker_rate == 0.0  # takerOnly
    assert m.fees.taker_fee(100, 0.5) == pytest.approx(100 * raw["feeSchedule"]["rate"] * 0.25)
    assert (m.fee_type, m.fee_rate, m.fee_exponent) == ("politics_fees", 0.01, 1.0)
    raw["feeSchedule"] = None  # enabled but no schedule: fall back to the documented table
    assert parse_market(raw).fees.taker_rate == pytest.approx(0.01)  # politics, not elections
    raw["feesEnabled"] = False
    assert parse_market(raw).fees.taker_rate == 0.0


def test_fee_exponent_two_is_modelled_exactly():
    # Older crypto markets: fee = C * 0.25 * (p * (1 - p)) ** 2, far below the linear curve
    # near 0 and 1 (at p = 0.95 the linear rate matched at 0.5 would charge 2.8 times more).
    raw = market_raw(FEE_OPEN)
    raw["feeType"] = "crypto_fees"
    raw["feeSchedule"] = {"exponent": 2, "rate": 0.25, "takerOnly": True, "rebateRate": 0.2}
    m = parse_market(raw)
    assert m.fee_exponent == 2 and m.fee_rate == 0.25 and m.category == "crypto"
    assert (m.fees.taker_rate, m.fees.exponent, m.fees.maker_rate) == (0.25, 2.0, 0.0)
    real = lambda p: 100 * 0.25 * (p * (1 - p)) ** 2  # noqa: E731
    for p in (0.05, 0.2, 0.5, 0.8, 0.95):
        assert m.fees.taker_fee(100, p) == pytest.approx(real(p))


def test_split_and_unsettled_resolutions():
    raw = market_raw(HAWKS)
    raw["outcomePrices"] = json.dumps(["0.5", "0.5"])
    m = parse_market(raw)
    assert m.resolved and [o.payout for o in m.outcomes] == [0.5, 0.5]
    assert [o.winner for o in m.outcomes] == [False, False]
    raw["umaResolutionStatus"] = "proposed"  # closed, last prices only: not resolved yet
    raw["outcomePrices"] = json.dumps(["0.9995", "0.0005"])
    assert not parse_market(raw).resolved
    raw["outcomePrices"] = json.dumps(["1", "0"])
    assert not parse_market(raw).resolved  # a proposal can still be disputed


def test_v2_updown_market_resolves_and_is_labelled_recurring():
    m = parse_market(market_raw(ZEC_5M))
    assert m.protocol_version == 2 and m.resolved and m.category == "crypto"
    assert sum(1 for o in m.outcomes if o.winner) == 1
    assert recurring_kind(m) == "updown_5m"
    assert recurring_kind(parse_market(market_raw(ETH_1H))) == "updown_1h"
    assert recurring_kind(parse_market(market_raw(HAWKS))) is None


def test_recurring_labels_from_question_and_series():
    base = parse_market(market_raw(HAWKS))

    def kind(**kw) -> str | None:
        from dataclasses import replace

        return recurring_kind(replace(base, **kw))

    assert kind(slug="x", question="Bitcoin Up or Down - October 13, 5:30PM-5:45PM ET") == "updown_15m"
    assert kind(slug="btc-updown-4h-1791927000") == "updown_4h"
    assert kind(slug="x", question="Bitcoin Up or Down on December 10?", recurrence="daily") == "updown_1d"
    assert kind(slug="x", question="Highest temperature in NYC?", recurrence="daily", category="weather") == "daily"
    assert kind(slug="x", question="Lakers vs Celtics", recurrence="daily", category="sports") is None
    assert kind(slug="x", question="Gold above 3000?", recurrence="hourly", category="finance") == "intraday_1h"


def test_category_from_fee_type_then_tags():
    assert category_of("sports_fees_v3", ["sports"]) == "sports"
    assert category_of("sports_fees_v3", ["esports", "dota-2"]) == "esports"
    assert category_of("politics_elections_fees", []) == "politics"
    assert category_of("crypto_btc_5m_15m_fees", []) == "crypto"
    assert category_of("zero_fees", ["tech", "ai"]) == "tech"  # zero_fees is not a category
    assert category_of(None, ["politics", "geopolitics"]) == "geopolitics"
    assert category_of(None, ["something-new"]) == "other"
    assert category_of(None, []) is None


def test_books_are_sorted_best_first():
    raw = load("clob_books.json")[0]
    book = parse_book(raw)
    assert [lvl.price for lvl in book.bids] == sorted((lvl.price for lvl in book.bids), reverse=True)
    assert [lvl.price for lvl in book.asks] == sorted(lvl.price for lvl in book.asks)
    assert book.best_bid == max(float(b["price"]) for b in raw["bids"])
    assert book.best_ask == min(float(a["price"]) for a in raw["asks"])
    assert book.timestamp.tzinfo is not None and book.tick_size > 0


# --------------------------------------------------------------------------------------- http


def test_http_sends_a_descriptive_user_agent():
    api = FakeApi({("GET", "/x"): {"ok": 1}})
    make_http(api).get_json("https://gamma-api.polymarket.com/x")
    ua = api.requests[0].headers["user-agent"]
    assert ua == USER_AGENT and "urllib" not in ua.lower() and "python" not in ua.lower()


def test_http_retries_429_with_retry_after_and_slows_down():
    api = FakeApi({("GET", "/v2/leaderboard"): Seq(
        httpx.Response(429, headers={"Retry-After": "3"}, json={"error": "busy", "code": "rate_limited"}),
        {"data": []},
    )})
    sleeps = Sleeps()
    http = make_http(api, sleeps, safety=1.0)
    url = "https://data-api.polymarket.com/v2/leaderboard"
    before = http.limiter.rate_for(url)
    assert http.get_json(url) == {"data": []}
    assert len(api.requests) == 2
    assert any(3.0 <= s <= 3.6 for s in sleeps)
    assert http.limiter.rate_for(url) == pytest.approx(before / 2)


def test_http_retries_5xx_and_network_errors_but_not_4xx():
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("reset", request=request)
        if calls["n"] == 2:
            return httpx.Response(503, json={"error": "timeout", "code": "request_timeout"})
        return httpx.Response(200, json={"fine": True})

    api = FakeApi({("GET", "/ok"): flaky, ("GET", "/bad"): httpx.Response(400, json={"error": "bad cursor"})})
    http = make_http(api)
    assert http.get_json("https://data-api.polymarket.com/ok") == {"fine": True}
    with pytest.raises(ApiError) as err:
        http.get_json("https://data-api.polymarket.com/bad")
    assert err.value.status == 400 and "bad cursor" in err.value.message
    assert len(api.calls("/bad")) == 1
    assert http.get_json("https://data-api.polymarket.com/missing", allow_404=True) is None


def test_http_gives_up_after_max_retries():
    api = FakeApi({("GET", "/down"): httpx.Response(502, text="bad gateway")})
    http = HttpClient(transport=httpx.MockTransport(api), sleep=Sleeps(), max_retries=2, backoff=0.0)
    with pytest.raises(ApiError):
        http.get_json("https://clob.polymarket.com/down")
    assert len(api.requests) == 3


def test_token_bucket_paces_and_rate_limiter_matches_endpoint_families():
    now = [0.0]
    bucket = TokenBucket(rate=2.0, capacity=2.0, clock=lambda: now[0])
    waits = [bucket.reserve() for _ in range(4)]
    assert waits[:2] == [0.0, 0.0] and waits[2] == pytest.approx(0.5) and waits[3] == pytest.approx(1.0)
    bucket.penalize()
    bucket.penalize()  # same burst: counts once
    assert bucket.rate == pytest.approx(1.0)
    now[0] += 3.0
    bucket.penalize()
    assert bucket.rate == pytest.approx(0.5)
    now[0] += 61.0
    bucket.reserve()
    assert bucket.rate == pytest.approx(0.7)  # +10% of the base rate after a quiet minute
    limiter = RateLimiter(safety=0.5, clock=lambda: now[0])
    # /v2/prices-history: 200 per 10 s documented -> 10/s at half; the host-wide rule is looser.
    assert limiter.rate_for("https://data-api.polymarket.com/v2/prices-history?x=1") == pytest.approx(10.0)
    assert limiter.rate_for("https://gamma-api.polymarket.com/markets/keyset") == pytest.approx(15.0)
    assert limiter.rate_for("https://clob.polymarket.com/books") == pytest.approx(25.0)
    assert limiter.rate_for("https://clob.polymarket.com/book") == pytest.approx(75.0)  # /books is not /book


# -------------------------------------------------------------------------------- gamma, clob


def _keyset_routes() -> FakeApi:
    page1 = load("gamma_markets_keyset.json")
    page2 = {"markets": [market_raw(FEE_OPEN) | {"conditionId": "0xsecondpage"}], "next_cursor": None}

    def keyset(request: httpx.Request) -> dict:
        return page2 if request.url.params.get("after_cursor") == "fixture-cursor-2" else page1

    return FakeApi({
        ("GET", "/markets/keyset"): keyset,
        ("POST", "/books"): lambda req: [
            load("clob_books.json")[0] | {"asset_id": item["token_id"]} for item in json.loads(req.content)
        ],
    })


def test_gamma_pages_follow_cursor_and_send_filters():
    api = _keyset_routes()
    gamma = GammaClient(make_http(api))
    flt = MarketFilter(closed=True, end_date_min=datetime(2025, 1, 1, tzinfo=UTC), volume_min=1000)
    pages = list(gamma.iter_market_pages(flt))
    assert [len(p.markets) for p in pages] == [5, 1]
    assert pages[0].next_cursor == "fixture-cursor-2" and pages[1].next_cursor is None
    q = api.requests[0].url.params
    assert q["closed"] == "true" and q["end_date_min"] == "2025-01-01T00:00:00Z"
    assert q["volume_num_min"] == "1000" and q["include_tag"] == "true" and "offset" not in q
    assert api.requests[1].url.params["after_cursor"] == "fixture-cursor-2"
    assert {e.event_id for e in pages[0].events} >= {"12815"}


def test_market_data_universe_is_cached_and_filtered():
    api = _keyset_routes()
    now = [0.0]
    md = PolymarketMarketData(make_http(api), universe_ttl_s=300, min_liquidity_usd=500, clock=lambda: now[0])
    as_protocol: MarketData = md  # structural check for type checkers; the protocol is not runtime_checkable
    assert callable(as_protocol.now) and md.now().tzinfo is not None
    universe = md.markets()
    assert {m.slug for m in universe} == {V2_OPEN, FEE_OPEN}  # closed ones are not tradable
    assert all(m.accepting_orders and not m.closed for m in universe)
    assert api.requests[0].url.params["closed"] == "false"
    assert api.requests[0].url.params["liquidity_num_min"] == "500"
    n = len(api.requests)
    md.markets()
    assert len(api.requests) == n  # cached
    now[0] = 301.0
    md.markets()
    assert len(api.requests) > n  # refreshed after the TTL


def test_market_data_market_and_books():
    api = _keyset_routes()
    md = PolymarketMarketData(make_http(api))
    hawks = parse_market(market_raw(HAWKS))
    m = md.market(hawks.condition_id)
    assert m is not None and m.resolved and m.outcome(m.token_ids[1]).winner is True
    q = api.requests[-1].url.params
    assert q["closed"] == "any" and q.get_list("condition_ids") == [hawks.condition_id]
    assert md.market("0xnope") is None
    ids = [f"tok{i}" for i in range(150)]
    books = ClobClient(make_http(api)).books(ids)
    assert set(books) == set(ids)
    assert len(api.calls("/books")) == 2  # batches of 100
    assert all(b.best_bid is None or b.best_ask is None or b.best_bid < b.best_ask for b in books.values())


# ------------------------------------------------------------------------------------ data api


def _data_api(routes: dict) -> tuple[DataApiClient, FakeApi]:
    api = FakeApi(routes)
    return DataApiClient(make_http(api)), api


def test_price_history_keeps_bucket_width_and_settlement_point():
    data, api = _data_api({("GET", "/v2/prices-history"): load("data_prices_history.json")})
    pts = data.price_history("tok")
    q = api.requests[0].url.params
    assert q["interval"] == "max" and q["bucket_seconds"] == "10800" and "start" not in q
    assert pts[0].bucket_seconds == 10800 and pts[-1].bucket_seconds == 0  # settlement
    assert pts[-1].price == 0.0  # Hawks YES lost
    assert all(a.ts <= b.ts for a, b in zip(pts, pts[1:]))


def test_price_history_follows_cursor():
    body = load("data_prices_history.json")
    first = {"data": body["data"][:3], "pagination": {"has_more": True, "next_cursor": "c2"}}
    second = {"data": body["data"][3:], "pagination": {"has_more": False, "next_cursor": None}}
    data, api = _data_api({("GET", "/v2/prices-history"): Seq(first, second)})
    assert len(data.price_history("tok")) == len(body["data"])
    assert api.requests[1].url.params["cursor"] == "c2"


def test_leaderboard_cursor_is_sent_alone():
    data, api = _data_api({("GET", "/v2/leaderboard"): load("data_leaderboard.json")})
    page = data.leaderboard_page(time_period="all", category="overall", sort_by="PNL", limit=3)
    assert len(page.items) == 3 and page.next_cursor
    e = page.items[0]
    assert e.rank == 1 and e.wallet.startswith("0x") and e.wallet == e.wallet.lower() and e.pnl_usd > 0
    data.leaderboard_page(time_period="all", cursor=page.next_cursor)
    assert dict(api.requests[1].url.params) == {"cursor": page.next_cursor}


def test_wallet_reads():
    data, api = _data_api({
        ("GET", "/v2/user-pnl"): load("data_user_pnl.json"),
        ("GET", "/v2/positions"): load("data_positions_closed.json"),
        ("GET", "/v2/trades"): load("data_trades.json"),
    })
    pnl = data.user_pnl("0xABC")
    assert len(pnl) == 3 and pnl[-1].realized_pnl is not None and pnl[0].ts < pnl[-1].ts
    assert pnl[0].deposits is None  # null means unavailable, never zero
    pos = data.positions_page(user="0xabc", status="CLOSED", sort_by="TIMESTAMP", sort_direction="DESC", limit=2)
    assert len(pos.items) == 2 and pos.items[0].status == "CLOSED" and pos.items[0].last_event is not None
    q = api.calls("/v2/positions")[0].url.params
    assert q["status"] == "CLOSED" and q["sort_by"] == "TIMESTAMP" and "offset" not in q
    data.positions_page(user="0xabc", cursor="cur")
    assert dict(api.calls("/v2/positions")[1].url.params) == {"cursor": "cur", "user": "0xabc"}
    trades = data.trades_page(user="0xabc", taker_only=False, limit=2)
    assert len(trades.items) == 2 and trades.items[0].side in ("BUY", "SELL")
    assert api.calls("/v2/trades")[0].url.params["start"] == "1"  # full history, not 3 years


def test_holders_and_resolutions():
    data, _ = _data_api({
        ("GET", "/v2/holders"): load("data_holders.json"),
        ("GET", "/v2/resolutions"): load("data_resolutions.json"),
    })
    holders = data.holders("0xc")
    assert holders and all(h.shares > 0 and h.token_id for h in holders)
    res = {r.condition_id: r for r in data.resolutions(["0xa", "0xb"])}
    zec = res[parse_market(market_raw(ZEC_5M)).condition_id]
    assert zec.status == "resolved" and zec.payouts == (1.0, 0.0) and zec.resolved_at is not None
    hawks = res[parse_market(market_raw(HAWKS)).condition_id]
    assert hawks.payouts == (0.0, 1.0)  # UMA price "0": NO won


# ------------------------------------------------------------------------------------ network


@pytest.mark.network
def test_live_market_data_smoke():
    md = PolymarketMarketData(min_liquidity_usd=200_000)
    try:
        universe = md.markets()
        assert universe and all(isinstance(m, Market) and m.accepting_orders for m in universe)
        books = md.books([t for m in universe[:3] for t in m.token_ids])
        assert books
        hawks = md.market("0x68c8641a89ffa9cd42c09216f63ed188b42302103edfa691c3f70fc55e7fc195")
        assert hawks is not None and hawks.resolved
    finally:
        md.close()


@pytest.mark.network
def test_live_data_api_smoke():
    with HttpClient() as http:
        data = DataApiClient(http)
        pts = data.price_history("1681554239082965674117694766379990086393936617559526553377609206655639590735")
        assert len(pts) > 100 and pts[-1].bucket_seconds == 0
        board = data.leaderboard_page(time_period="all", limit=5)
        assert len(board.items) == 5


@pytest.mark.network
def test_live_token_ids_match_the_official_sdk():
    """Our version-based id choice must agree with the SDK's on a live V2 market."""
    from polymarket import PublicClient

    with HttpClient() as http:
        body = http.get_json("https://gamma-api.polymarket.com/markets/keyset",
                             {"closed": "false", "version": "v2", "limit": 1})
    ours = parse_market(body["markets"][0])
    with PublicClient() as sdk:
        theirs = sdk.get_market(id=ours.market_id)
    sdk_ids = [theirs.outcomes.yes.position_id, theirs.outcomes.no.position_id]
    assert list(ours.token_ids) == [str(x) for x in sdk_ids]
