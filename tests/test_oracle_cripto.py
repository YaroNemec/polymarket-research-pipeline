"""Crypto oracle: questions and rules, point-in-time inputs, the model and the backtest frame."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from pmidas.models import Market, Outcome
from pmidas.oracles import cripto as C
from pmidas.oracles import cripto_data as D
from pmidas.oracles import cripto_model as M
from pmidas.oracles.base import check_frame
from pmidas.oracles.cripto_run import price_targets
from pmidas.oracles.cripto_specs import COINS, kind_family, parse_question, parse_strike, rule_terms, spec_for

FIX = Path(__file__).parent / "fixtures" / "oracles" / "cripto"
UTC0 = datetime(2026, 9, 1, tzinfo=UTC)


def ts(s: str) -> pd.Timestamp:
    return pd.Timestamp(s, tz="UTC")


# ------------------------------------------------------------------------- questions, rules


@pytest.mark.parametrize("q, kind, lo, hi, window", [
    ("Will the price of Bitcoin be above $62,000 on February 12?", "above", 62000, None, "instant"),
    ("Will the price of Ethereum be greater than $3,600 on January 16?", "above", 3600, None, "instant"),
    ("Will the price of XRP be less than $0.60 on August 16?", "below", None, 0.60, "instant"),
    ("Will the price of Solana be between $80 and $90 on February 12?", "range", 80, 90, "instant"),
    ("Will Bitcoin reach $64,000 on December 1?", "touch_up", 64000, None, "day"),
    ("Will Bitcoin dip to $64,000 November 16-22?", "touch_down", 64000, None, "week"),
    ("Will Bitcoin reach $60,000 November 30-December 6?", "touch_up", 60000, None, "week"),
    ("Will Ethereum reach $2,900 in November?", "touch_up", 2900, None, "month"),
    ("Will Ethereum dip to $1,250 by December 31, 2026?", "touch_down", 1250, None, "since_creation"),
    ("Will Bitcoin hit $150k by June 30, 2026?", "touch_up", 150000, None, "since_creation"),
])
def test_questions_become_specs(q, kind, lo, hi, window):
    s = parse_question(q)
    assert s is not None and (s.kind, s.window) == (kind, window)
    assert (np.isnan(s.lo) if lo is None else s.lo == pytest.approx(lo))
    assert (np.isnan(s.hi) if hi is None else s.hi == pytest.approx(hi))


@pytest.mark.parametrize("q", [
    "Bitcoin Up or Down - December 11, 12PM ET",
    "Will Bitcoin hit $90k or $100k first?",
    "Will Sui reach $3.00 before 2027?",  # resolves on Bybit
    "Will Airbnb reach $158 in November?",
    "MegaETH market cap (FDV) >$3B one day after launch?",
])
def test_other_questions_are_not_covered(q):
    assert parse_question(q) is None


def test_strikes_and_families():
    assert parse_strike("$1.5k") == 1500 and parse_strike("$1m") == 1e6 and parse_strike("$0.15") == 0.15
    assert kind_family("above", "above") == "above"
    assert kind_family("above", "greater than") == kind_family("below", "less than") == "range"
    assert kind_family("touch_down", "dip to") == "touch"


def test_windows_follow_new_york_wall_clock():
    day = spec_for("Will Bitcoin reach $54,000 on December 11?", ts("2026-12-12 05:00"))
    assert day is not None and day[1] == ts("2026-12-11 05:00")  # 00:00 EST
    week = spec_for("Will Bitcoin reach $62,000 December 7-13?", ts("2026-12-14 05:00"))
    assert week is not None and week[1] == ts("2026-12-07 05:00")
    march = spec_for("Will Solana reach $160 in March?", ts("2026-04-01 04:00"))  # ends in EDT
    assert march is not None and march[1] == ts("2026-03-01 05:00")  # starts in EST
    noon = spec_for("Will the price of Bitcoin be above $70,000 on June 26?", ts("2026-06-26 16:00"))
    assert noon is not None and noon[1] == ts("2026-06-26 16:00")
    assert spec_for("Will the price of Bitcoin be above $70,000 on June 26?", ts("2026-06-27 16:00")) is None
    added = spec_for("Will Bitcoin dip to $80,000 September 14-20?", ts("2026-09-21 04:00"), ts("2026-09-18 16:57:12"))
    assert added is not None and added[1] == ts("2026-09-18 16:57:12")  # a strike added mid-week counts from then
    ready = spec_for("Will Bitcoin reach $90,000 September 14-20?", ts("2026-09-21 04:00"), ts("2026-09-13 16:00"))
    assert ready is not None and ready[1] == ts("2026-09-14 04:00")
    created = ts("2025-11-24 19:07")
    by = spec_for("Will Bitcoin dip to $60,000 by December 31, 2026?", ts("2027-01-01 05:00"), created)
    assert by is not None and by[1] == created


def test_real_rules_agree_with_the_parser():
    rows = json.loads((FIX / "gamma_rules.json").read_text(encoding="utf-8"))
    for r in rows:
        terms = rule_terms(r["description"])
        got = spec_for(r["question"], ts(r["endDate"]), ts(r["startDate"]))
        if "Sui" in r["question"]:
            assert got is None and not terms["binance"]
            continue
        assert got is not None, r["question"]
        spec = got[0]
        assert terms["binance"] and terms["pair"] == COINS[spec.coin].symbol
        if spec.window == "instant":
            assert terms["field"] == "Close" and terms["noon_et"]
        else:
            assert terms["field"] in ({"High", "High/Low"} if spec.kind == "touch_up" else {"Low", "High/Low"})
        if terms["since_creation"]:  # "by <date>" sets, and strikes added to a running set
            assert spec.window != "instant" and got[1] == ts(r["startDate"])
        else:
            assert spec.window != "since_creation"
        if spec.kind == "range":
            assert terms["ties_up"]
    assert any(rule_terms(r["description"])["since_creation"] and "September 14-20" in r["question"] for r in rows)


# ------------------------------------------------------------------------------- the model


def flat_params(k: float = 1.0, nu: float = 30.0) -> M.Params:
    cell = ((k, nu), (k, nu))
    return M.Params((12.0, 720.0), {"rv": {"end": cell, "touch": cell}})


def test_scaled_t_and_its_fit():
    from scipy import stats

    x = np.array([-1.0, 0.0, 0.7, 2.0])
    assert np.allclose(M.scaled_t_sf(x, 1.0, 1e6), stats.norm.sf(x), atol=1e-4)
    assert np.allclose(M.scaled_t_sf(2 * x, 2.0, 5.0), M.scaled_t_sf(x, 1.0, 5.0))
    rng = np.random.default_rng(1)
    z = 1.3 * rng.standard_t(4.0, 40_000) / np.sqrt(4.0 / 2.0)
    k, nu = M.fit_scaled_t(z)
    assert k == pytest.approx(1.3, rel=0.05) and nu == pytest.approx(4.0, rel=0.25)
    kh, _ = M.fit_scaled_t(np.abs(z), half=True)
    assert kh == pytest.approx(1.3, rel=0.06)


def test_probabilities_are_consistent():
    p = flat_params(1.0, 5.0)
    n = 5
    spot, vol, tau = np.full(n, 100.0), np.full(n, 0.6), np.full(n, 72.0)
    kinds = np.array(["above", "below", "range", "touch_up", "above"], dtype=object)
    lo = np.array([105.0, np.nan, 95.0, 105.0, 100.0])
    hi = np.array([np.nan, 105.0, 105.0, np.nan, np.nan])
    out = M.prob(kinds, lo, hi, spot, vol, tau, np.full(n, "rv", dtype=object), p)
    above105, below105, range_, touch105, atm = out
    assert above105 + below105 == pytest.approx(1.0)
    above95 = M.prob(np.array(["above"], dtype=object), np.array([95.0]), np.array([np.nan]), spot[:1], vol[:1],
                     tau[:1], np.array(["rv"], dtype=object), p)[0]
    assert range_ == pytest.approx(above95 - above105)
    assert atm == pytest.approx(0.5) and touch105 > above105 and touch105 == pytest.approx(min(1, 2 * above105), rel=1e-6)
    strikes = np.array([90.0, 100.0, 110.0, 120.0])
    mono = M.prob(np.full(4, "above", dtype=object), strikes, np.full(4, np.nan), np.full(4, 100.0), np.full(4, 0.6),
                  np.full(4, 72.0), np.full(4, "rv", dtype=object), p)
    assert np.all(np.diff(mono) < 0)
    down = M.prob(np.array(["touch_down"], dtype=object), np.array([95.0]), np.array([np.nan]), spot[:1], vol[:1],
                  tau[:1], np.array(["rv"], dtype=object), p)[0]
    assert down == pytest.approx(M.prob(np.array(["touch_up"], dtype=object), np.array([100 * 100 / 95.0]),
                                        np.array([np.nan]), spot[:1], vol[:1], tau[:1], np.array(["rv"], dtype=object), p)[0])


def candles(start: pd.Timestamp, closes: np.ndarray, highs: np.ndarray | None = None, lows: np.ndarray | None = None
            ) -> pd.DataFrame:
    n = len(closes)
    opens = pd.date_range(start, periods=n, freq="h", tz="UTC")
    return pd.DataFrame({"open_time": opens, "open": closes, "high": closes if highs is None else highs,
                         "low": closes if lows is None else lows, "close": closes})


def test_spot_and_extremes_use_only_closed_candles():
    closes = np.array([100.0, 101, 102, 103, 104])
    highs = closes.copy()
    highs[3] = 150.0  # candle opened 03:00, closes 04:00
    kl = candles(ts("2026-09-01 00:00"), closes, highs, closes - 1)
    kl["known_at"] = kl["open_time"] + pd.Timedelta(hours=1)
    spot, hi, lo = M.spot_and_extremes(kl, pd.Series([ts("2026-09-01 03:00"), ts("2026-09-01 04:00")]),
                                       pd.Series([ts("2026-09-01 01:00")] * 2))
    assert spot.tolist() == [102.0, 103.0]
    assert hi.tolist() == [102.0, 150.0] and lo.tolist() == [100.0, 100.0]


def test_hour_of_week_profile_and_window_factor():
    rng = np.random.default_rng(3)
    opens = pd.date_range("2025-01-06 05:00", periods=24 * 7 * 60, freq="h", tz="UTC")  # Monday 00:00 EST
    sat = (opens.tz_convert("America/New_York").day_of_week == 5)
    r = rng.normal(0, 0.01, len(opens)) * np.where(sat, np.sqrt(0.5), 1.0)
    closes = 100 * np.exp(np.cumsum(r))
    kl = pd.DataFrame({"open_time": opens, "close": closes, "known_at": opens + pd.Timedelta(hours=1)})
    prof = M.season_profile({"X": kl}, opens[-1] + pd.Timedelta(hours=2))
    assert prof.mean() == pytest.approx(1.0)
    assert prof[5 * 24 + 2:6 * 24 - 2].mean() / np.delete(prof, range(5 * 24 - 2, 6 * 24 + 2)).mean() == pytest.approx(0.5, abs=0.1)
    week = np.ones(168)
    week[5 * 24:6 * 24] = 0.5
    week /= week.mean()
    start = pd.Series([ts("2026-11-07 05:00"), ts("2026-11-02 05:00"), ts("2026-11-07 15:00")])  # Sat 00:00 EST
    end = pd.Series([ts("2026-11-08 05:00"), ts("2026-11-09 05:00"), ts("2026-11-07 15:00")])
    f = M.variance_factor(start, end, week)
    assert f[0] == pytest.approx(week[5 * 24]) and f[1] == pytest.approx(1.0) and f[2] == 1.0
    assert np.all(M.variance_factor(start, end, ()) == 1.0)
    params = flat_params()
    one = dict(kind=np.array(["above"], dtype=object), lo=np.array([105.0]), hi=np.array([np.nan]),
               spot=np.array([100.0]), sigma=np.array([0.6]), tau_h=np.array([24.0]),
               source=np.array(["rv"], dtype=object), params=params)
    assert M.prob(**one, factor=np.array([0.5])) < M.prob(**one) < M.prob(**one, factor=np.array([2.0]))


def test_realized_vol_is_annualized_from_hourly_returns():
    r = np.tile([0.01, -0.01], 500)
    kl = candles(ts("2026-01-01"), 100.0 * np.exp(np.concatenate([[0.0], np.cumsum(r)])))
    kl["known_at"] = kl["open_time"] + pd.Timedelta(hours=1)
    v = M.realized_vol(kl).dropna()
    assert v.iloc[-1] == pytest.approx(0.01 * np.sqrt(365 * 24), rel=1e-6)


# ------------------------------------------------------------------- market price quality


def test_phantom_midpoints_and_incoherent_sets_are_flagged():
    t0 = ts("2026-09-01 00:00")
    prices = [0.02, 0.02, 0.50, 0.49, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02]
    pts = pd.DataFrame({"token_id": "A", "ts": [t0 + pd.Timedelta(hours=3 * i) for i in range(len(prices))],
                        "price": prices, "bucket_seconds": 10800})
    rows = pd.DataFrame({"token_id": "A", "condition_id": "c", "event_id": "e", "kind": "above", "verb": "above",
                         "lo": 1.0, "h": ["a", "b", "c", "d"],
                         "price_ts": [pts.ts[2], pts.ts[3], pts.ts[5], pts.ts[13]],
                         "p_market": [0.50, 0.49, 0.02, 0.02]})
    got = C.quality_flags(rows, pts)
    assert got["stable"].tolist() == [False, False, False, True]  # jump, flicker in the day, calm again
    sets = pd.DataFrame({"token_id": list("XYZUVW"), "condition_id": list("xyzuvw"),
                         "event_id": ["r", "r", "r", "a", "a", "a"], "h": "1d",
                         "kind": ["range", "range", "below", "above", "above", "above"],
                         "verb": ["between", "between", "less than", "above", "above", "above"],
                         "lo": [10, 20, np.nan, 10, 20, 30], "price_ts": t0, "p_market": [0.5, 0.5, 0.4, 0.9, 0.3, 0.5]})
    flags = C.quality_flags(sets, pts.iloc[:0])
    assert not flags["coherent"].any()  # buckets sum to 1.4; "above" rises from 0.3 to 0.5
    sets.loc[2, "p_market"], sets.loc[5, "p_market"] = 0.0, 0.1
    assert C.quality_flags(sets, pts.iloc[:0])["coherent"].all()


# ----------------------------------------------------------------------- frame (offline)


def synthetic_cache(tmp_path: Path, jump_at: pd.Timestamp) -> Path:
    """40 days of BTC candles around 100 with a jump to 120 at `jump_at`, no DVOL file."""
    rng = np.random.default_rng(0)
    start = ts("2026-08-01 00:00")
    n = 40 * 24
    closes = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    closes = closes / closes[-200] * 100.0
    opens = pd.date_range(start, periods=n, freq="h", tz="UTC")
    closes[opens >= jump_at] *= 1.2
    kl = pd.DataFrame({"open_time": opens, "open": closes, "high": closes * 1.001, "low": closes * 0.999, "close": closes})
    path = D.kline_path("BTC", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    kl.to_parquet(path, index=False)
    return tmp_path


def synthetic_market(end: pd.Timestamp, question: str, cid: str, payout: float) -> dict:
    got = spec_for(question, end, end - pd.Timedelta(days=7))
    assert got is not None
    spec, w0 = got
    return {"condition_id": cid, "token_id": f"y{cid}", "question": question, "category": "crypto", "event_id": f"e{cid}",
            "neg_risk_id": None, "neg_risk": False, "start_time": end - pd.Timedelta(days=7), "end_time": end,
            "closed_time": end + pd.Timedelta(hours=1), "volume_usd": 50_000.0, "taker_rate": 0.0, "fee_exponent": 1.0,
            "fee_type": None, "payout_yes": payout, "event_slug": cid, "coin": spec.coin, "kind": spec.kind,
            "lo": spec.lo, "hi": spec.hi, "window": spec.window, "verb": spec.verb, "window_start": w0}


def test_frame_is_dated_at_the_market_price_and_checks(tmp_path):
    end = ts("2026-09-08 16:00")  # noon EDT
    t = end - pd.Timedelta(days=1)
    jump = t - pd.Timedelta(hours=1)  # spot jumps after the last known market price, before t
    cache = synthetic_cache(tmp_path, jump)
    mk = pd.DataFrame([
        synthetic_market(end, "Will the price of Bitcoin be above $110 on September 8?", "c1", 1.0),
        synthetic_market(ts("2026-09-09 04:00"), "Will Bitcoin reach $101 September 2-8?", "c2", 1.0),
    ])
    grid = pd.date_range(ts("2026-09-01 18:00"), end, freq="3h", tz="UTC")
    pts = pd.concat([pd.DataFrame({"token_id": tok, "ts": grid, "price": 0.10, "bucket_seconds": 10800})
                     for tok in mk["token_id"]], ignore_index=True)
    fr = C.build_frame(mk, pts, flat_params(1.0, 30.0), horizons={"1d": timedelta(days=1)}, cache=cache)
    assert fr.attrs["conteos"]["ya_decididas"] == 1  # the weekly reach of $101 was already touched
    assert fr["condition_id"].tolist() == ["c1"]
    row = fr.iloc[0]
    assert row["as_of"] <= row["t"] - pd.Timedelta(hours=3)  # the price point's own time, not t
    assert row["spot"] == pytest.approx(100.0, abs=3.0)  # before the jump
    assert row["p_rv"] < 0.2 and row["p_market"] == pytest.approx(0.10)
    check_frame(C.apply_source(fr, {}))
    stale = C.build_frame(mk, pts, flat_params(1.0, 30.0), horizons={"1d": timedelta(days=1)}, cache=cache,
                          as_of_rule="t")
    assert stale.iloc[0]["p_rv"] > 0.5  # spot at t sees the jump the market price could not


def test_price_targets_sample_events_not_markets():
    mk = pd.DataFrame({"token_id": [f"t{i}" for i in range(60)], "condition_id": [f"c{i}" for i in range(60)],
                       "event_id": [f"e{i // 6}" for i in range(60)], "kind": ["above"] * 30 + ["touch_up"] * 30})
    a = price_targets(mk, have=set(), share={"above": 0.5, "range": 0.5, "touch": 1.0})
    b = price_targets(mk, have=set(), share={"above": 0.5, "range": 0.5, "touch": 1.0})
    assert a["token_id"].tolist() == b["token_id"].tolist()
    assert (a["kind"] == "touch_up").sum() == 30
    assert a.groupby("event_id").size().eq(6).all()  # whole events or nothing
    assert price_targets(mk, have=set(mk["token_id"])).empty


def test_oracle_follows_the_protocol():
    o = C.ORACLE
    assert o.name == "cripto.umbral" and o.version and o.description
    m = Market(condition_id="c", question="Will the price of Bitcoin be above $70,000 on June 26?", slug="s",
               outcomes=(Outcome("y", "Yes"), Outcome("n", "No")), end_time=datetime(2026, 6, 26, 16, tzinfo=UTC))
    assert o.applies(m)
    other = Market(condition_id="d", question="Bitcoin Up or Down - June 26, 12PM ET", slug="t",
                   outcomes=(Outcome("y", "Up"), Outcome("n", "Down")), end_time=datetime(2026, 6, 26, 16, tzinfo=UTC))
    assert not o.applies(other)
    late = o.forecast(m, datetime(2026, 6, 26, 12, tzinfo=UTC))
    assert late == []  # four hours from the end: latency game, no forecast (and no network)


# --------------------------------------------------------------------------------- network


@pytest.mark.network
def test_public_endpoints_answer(tmp_path):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert D.ensure_klines("BTC", start, start + timedelta(hours=5), cache=tmp_path) == 5
    assert D.ensure_dvol("BTC", start, start + timedelta(hours=5), cache=tmp_path) >= 4
    assert D.ensure_klines("HYPE", start, start + timedelta(hours=2), cache=tmp_path) == 2
    body = D.fetch_event("bitcoin-above-on-december-11-2026", cache=tmp_path)
    assert rule_terms(body[0]["description"])["pair"] == "BTCUSDT"
