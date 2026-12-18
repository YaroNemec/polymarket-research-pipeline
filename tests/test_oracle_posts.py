"""Post-count oracle (posts.conteo): parsing, tiling, point-in-time counts, the model and the
backtest frame. Offline: small fixtures trimmed from real XTracker and Gamma responses."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from pmidas.oracles import posts as P
from pmidas.oracles import posts_data as D
from pmidas.oracles import posts_model as M
from pmidas.oracles.base import check_frame

FIX = Path(__file__).parent / "fixtures" / "oracles" / "posts"


def _json(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------------ parsing


@pytest.mark.parametrize("spec, expected", [
    ("400-419", (400, 419)), ("280–294", (280, 294)), ("less than 100", (0, 99)), ("<100", (0, 99)),
    ("500 or more", (500, D.INF)), ("500+", (500, D.INF)), ("1,000+", (1000, D.INF)),
    ("between 70 and 79", (70, 79)), ("hello", None), ("20-10", None),
])
def test_parse_range(spec, expected):
    assert D.parse_range(spec) == expected


def test_parse_question_windows_match_xtracker_trackings():
    """The parsed windows are XTracker's own (trackings: 17:00Z to 16:59:59Z, month in ET)."""
    tr = {t["title"]: t for t in _json("trackings.json")["data"]}
    week = D.parse_question("Will Elon Musk post 400-419 tweets from December 15 to December 22, 2026?",
                            pd.Timestamp("2026-12-22T17:00Z"))
    t = tr["Elon Musk # tweets December 15 - December 22, 2026?"]
    assert week["user"] == "elonmusk" and (week["low"], week["high"]) == (400, 419) and week["window_kind"] == "week"
    assert week["window_start"] == pd.Timestamp(t["startDate"])
    assert week["window_end"] - pd.Timestamp(t["endDate"]) == pd.Timedelta(seconds=1)
    month = D.parse_question("Will Elon Musk post 1000+ tweets in December 2026?", pd.Timestamp("2027-01-01T05:00Z"))
    t = tr["Elon Musk # tweets in December 2026?"]
    assert month["window_start"] == pd.Timestamp(t["startDate"]) and month["high"] == D.INF
    assert month["window_kind"] == "month"
    trump = D.parse_question("Will Donald Trump post 0-19 Truth Social posts from December 15 to December 22, 2026?",
                             pd.Timestamp("2026-12-22T17:00Z"))
    assert trump["user"] == "realDonaldTrump" and (trump["low"], trump["high"]) == (0, 19)
    old = D.parse_question("Will Elon tweet less than 200 times in September 2026?", pd.Timestamp("2026-10-01T04:00Z"))
    assert (old["low"], old["high"]) == (0, 199)
    assert old["window_start"] == pd.Timestamp("2026-09-01T04:00Z")  # EDT
    assert D.parse_question('Will Elon post "Tesla" on X this week?', pd.Timestamp("2026-10-01T04:00Z")) is None


def test_year_crossing_window():
    w = D.parse_question("Will Elon Musk post 200-219 tweets from December 29 to January 5, 2027?",
                         pd.Timestamp("2027-01-05T17:00Z"))
    assert w["window_start"] == pd.Timestamp("2026-12-29T17:00Z") and w["window_end"] == pd.Timestamp("2027-01-05T17:00Z")


@pytest.mark.parametrize("question, end, start, stop", [
    ("Will Elon tweet 90–104 times July 25–August 1?", "2025-08-01T16:00Z", "2025-07-25T16:00Z", "2025-08-01T16:00Z"),
    ("Will Trump post 110-119 times on Truth Feb 28 - March 7?", "2025-03-07T17:00Z", "2025-02-28T17:00Z",
     "2025-03-07T17:00Z"),
    ("Will Elon tweet less than 550 times Jan 3-Jan 10?", "2025-01-10T17:00Z", "2025-01-03T17:00Z", "2025-01-10T17:00Z"),
])
def test_2025_wording_without_from(question, end, start, stop):
    """Early 2025 questions dropped the "from ... to": same noon-ET windows."""
    w = D.parse_question(question, pd.Timestamp(end))
    assert (w["window_start"], w["window_end"]) == (pd.Timestamp(start), pd.Timestamp(stop))
    assert w["window_kind"] == "week"


def test_rules_text_window_and_gamma_legs_tile():
    """Gamma's rules give the same window as the question, and every event's legs tile 0..inf."""
    rows = []
    for ev in _json("gamma_events.json"):
        got = D.window_from_rules(ev["description"])
        for m in ev["markets"]:
            spec = D.parse_question(m["question"], m["endDate"])
            assert spec is not None, m["question"]
            assert got == (spec["window_start"], spec["window_end"])
            rows.append({"event_slug": ev["slug"], "low": spec["low"], "high": spec["high"]})
    rep = D.tiling_report(pd.DataFrame(rows))
    assert rep["ok"].all() and len(rep) == 2


def test_tiling_report_flags_gaps_and_overlaps():
    df = pd.DataFrame({"event_slug": ["a"] * 3 + ["b"] * 3 + ["c"] * 2,
                       "low": [0, 20, 40, 0, 20, 35, 10, 20], "high": [19, 39, D.INF, 19, 39, D.INF, 19, 29]})
    rep = D.tiling_report(df).set_index("event_slug")
    assert rep.loc["a", "ok"]
    assert "solapes" in rep.loc["b", "problem"]
    assert "empieza en 10" in rep.loc["c", "problem"] and "termina en 29" in rep.loc["c", "problem"]


# ----------------------------------------------------------------------------- point in time


def test_count_uses_imported_at_not_created_at():
    posts = D.posts_frame(_json("posts_elonmusk.json")["data"], "elonmusk")
    late = posts[(posts["imported_at"] - posts["created_at"]) > pd.Timedelta(hours=1)].iloc[0]
    start, end = late["created_at"] - pd.Timedelta(hours=1), late["created_at"] + pd.Timedelta(days=3)
    before = late["imported_at"] - pd.Timedelta(minutes=1)
    assert D.known_count(posts, start, end, before) == 0  # published, but the tracker had not seen it
    assert D.known_count(posts, start, end, late["imported_at"]) == 1
    up = M.UserPosts(posts)
    assert up.count(M.hours(start), M.hours(end), M.hours(before)) == 0
    assert up.count(M.hours(start), M.hours(end), M.hours(late["imported_at"])) == 1


def test_partial_count_at_t_in_a_window():
    posts = D.posts_frame(_json("posts_elonmusk.json")["data"], "elonmusk")
    ws, we = pd.Timestamp("2026-12-12T07:00Z"), pd.Timestamp("2026-12-12T09:00Z")
    assert D.known_count(posts, ws, we, pd.Timestamp("2026-12-12T07:46Z")) == 2  # 07:41 and 07:44, seen 07:45
    assert D.known_count(posts, ws, we, pd.Timestamp("2026-12-12T07:55Z")) == 3
    assert D.known_count(posts, ws, we, pd.Timestamp("2026-12-12T08:00:36Z")) == 5
    assert D.known_count(posts, ws, we, pd.Timestamp("2026-12-13T00:00Z")) == 6


# -------------------------------------------------------------------------------------- model


def _synthetic_posts(days: int = 60, per_day: int = 24, seed: int = 1, start: str = "2026-01-01") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    t0 = pd.Timestamp(start, tz="UTC")
    n = rng.poisson(per_day * days)
    created = t0 + pd.to_timedelta(np.sort(rng.uniform(0, days * 86400, n)), unit="s")
    imported = created + pd.to_timedelta(rng.uniform(60, 400, n), unit="s")
    return pd.DataFrame({"platform_id": [str(i) for i in range(n)], "created_at": created, "imported_at": imported,
                         "kind": "post", "user": "elonmusk"})


def test_range_probabilities_sum_to_one_over_a_tiling():
    lows = [0, 100, 120, 140, 160, 180, 200]
    highs = [99, 119, 139, 159, 179, 199, D.INF]
    for partial, mu, alpha in ((50, 100.0, 0.05), (130, 30.0, 0.2), (0, 0.0, 0.1), (150, 3.0, 0.001)):
        p = M.range_probs(partial, mu, alpha, lows, highs)
        assert p.sum() == pytest.approx(1.0, abs=1e-9)
        assert (p[np.asarray(highs) < partial] == 0).all()  # ranges below the count are dead


def test_coverage_and_profile_mean():
    cov = M.coverage(10.5, 10.5 + 48, 24, 0)
    assert cov.sum() == pytest.approx(48) and np.allclose(cov, 2.0)
    up = M.UserPosts(_synthetic_posts())
    at, end = M.hours("2026-02-10T12:00Z"), M.hours("2026-02-12T12:00Z")
    flat = M.expected_remaining(up, at, end, M.RateConfig(7, "flat"))
    hod = M.expected_remaining(up, at, end, M.RateConfig(7, "hod"))
    assert flat == pytest.approx(48.0, rel=0.15) and hod == pytest.approx(flat, rel=0.15)


def test_tracker_outage_moves_the_frontier_back():
    """No imports for a day: what was posted meanwhile is still to come, not missing for good."""
    posts = _synthetic_posts()
    at = pd.Timestamp("2026-02-10T12:00Z")
    out = posts.copy()
    dark = (out["created_at"] > at - pd.Timedelta(hours=24)) & (out["created_at"] < at)
    out.loc[dark, "imported_at"] = at + pd.Timedelta(hours=6)
    end = M.hours(at + pd.Timedelta(days=2))
    live = M.expected_remaining(M.UserPosts(posts), M.hours(at), end, M.RateConfig(7, "flat"))
    down = M.expected_remaining(M.UserPosts(out), M.hours(at), end, M.RateConfig(7, "flat"))
    assert down == pytest.approx(live * 1.5, rel=0.2)


def test_no_look_ahead_in_forecast_inputs():
    """Posts created or imported after t, and windows settled after t, change nothing at t."""
    posts = _synthetic_posts(days=90)
    t = pd.Timestamp("2026-03-01T12:00Z")
    past = posts[posts["imported_at"] <= t]
    cfg = M.RateConfig(7, "flat")
    a, e, ws = M.hours(t), M.hours(t + pd.Timedelta(days=3)), M.hours(t - pd.Timedelta(days=4))

    def forecast(df: pd.DataFrame) -> tuple:
        up = M.UserPosts(df)
        fit = M.DispersionFit(M.samples(up, cfg))
        c0, c1 = fit.at(a)
        mu = M.expected_remaining(up, a, e, cfg)
        assert all(x <= a for x in fit.avail[: fit.n_at(a)])
        return up.count(ws, e, a), mu, c0, c1

    assert forecast(posts) == forecast(past)
    assert forecast(posts)[2:] != M.DEFAULT_ALPHA  # enough settled windows to fit


# -------------------------------------------------------------------------------------- frame


def test_backtest_frame_is_point_in_time():
    posts = _synthetic_posts(days=60)
    q = "Will Elon Musk post {} tweets from February 20 to February 27, 2026?"
    ranges = ["less than 140", "140-159", "160-179", "180-199", "200+"]
    end = pd.Timestamp("2026-02-27T17:00Z")
    mk = pd.DataFrame({
        "condition_id": [f"c{i}" for i in range(5)], "token_id": [f"y{i}" for i in range(5)],
        "question": [q.format(r) for r in ranges], "event_id": "e1", "neg_risk_id": "n1",
        "start_time": pd.Timestamp("2026-02-13T17:00Z"), "end_time": end,
        "closed_time": [pd.Timestamp("2026-02-24T00:00Z")] + [end + pd.Timedelta(hours=1)] * 4,
        "volume_usd": 1000.0, "taker_rate": 0.01, "fee_exponent": 1.0, "payout_yes": [0, 0, 1, 0, 0],
        "event_slug": "elon-musk-of-tweets-february-20-february-27-2026"})
    mk = D.with_specs(mk)
    assert len(mk) == 5 and mk["window_id"].nunique() == 1
    ts = pd.date_range("2026-02-13T18:00Z", "2026-02-28T00:00Z", freq="3h")
    pts = pd.DataFrame([(tok, t, p, 10800) for tok, p in zip(mk["token_id"], [0.05, 0.2, 0.4, 0.25, 0.1]) for t in ts],
                       columns=["token_id", "ts", "price", "bucket_seconds"])
    up = M.UserPosts(posts)
    frame = P.build_frame(mk, pts, {"elonmusk": up}, M.RateConfig(7, "flat"), quality=False)
    assert len(frame) > 0
    out = check_frame(frame)
    assert (out["as_of"] <= out["t"]).all() and (out["t"] < out["closed_time"]).all()
    assert not (out["condition_id"] == "c0").any() or (out.loc[out["condition_id"] == "c0", "t"] < mk["closed_time"].iloc[0]).all()
    assert out["cluster"].nunique() == 1
    for (_, at), g in out.groupby(["window_id", "as_of"]):  # the count is the one known at as_of
        expected = D.known_count(posts, mk["window_start"].iloc[0], mk["window_end"].iloc[0], at)
        assert (g["partial"] == expected).all()


def test_open_windows_are_left_out_of_the_backtest():
    """A window still open when the copy was taken holds only its early-resolved legs."""
    mk = pd.DataFrame({
        "window_end": pd.to_datetime(["2026-12-04T17:00Z", "2026-12-11T17:00Z", "2026-12-15T17:00Z"], utc=True),
        "closed_time": pd.to_datetime(["2026-12-04T20:00Z", "2026-12-11T19:00Z", "2026-12-12T00:24Z"], utc=True)})
    assert D.settled(mk).tolist() == [True, False, False]


def test_live_forecast_tiles_and_skips_a_stale_tracker(monkeypatch, tmp_path):
    """Live path with the network stubbed: legs of one window sum to 1, one fetch per account,
    and nothing when the tracker stopped syncing the account."""
    from pmidas.models import Market, Outcome

    posts = _synthetic_posts(days=60)
    now = posts["imported_at"].max().floor("s")
    calls = []
    sync = {"last": now}

    def fake_users(f, *, max_age_hours=None):
        return {"elonmusk": {"platform": "X", "registered": posts["created_at"].min(), "last_sync": sync["last"],
                             "last_sync_error": None, "posts": len(posts)}}

    def fake_posts(f, handle, since=None, max_age_hours=None):
        calls.append(handle)
        return posts

    monkeypatch.setattr(D, "users", fake_users)
    monkeypatch.setattr(D, "load_posts", fake_posts)
    oracle = P.PostsOracle(cache=tmp_path)
    start = (now - pd.Timedelta(days=3)).floor("D") + pd.Timedelta(hours=17)
    end = start + pd.Timedelta(days=7)
    window = f"from {start:%B} {start.day} to {end:%B} {end.day}, {end.year}"
    edges = [0, 100, 200, 300, 400, 500]
    specs = [f"less than {edges[1]}"] + [f"{a}-{b - 1}" for a, b in zip(edges[1:-1], edges[2:])] + [f"{edges[-1]}+"]

    def market(spec: str) -> Market:
        return Market(condition_id=spec, question=f"Will Elon Musk post {spec} tweets {window}?", slug="s",
                      outcomes=(Outcome("y", "Yes"), Outcome("n", "No")), end_time=end.to_pydatetime())

    ps = [oracle.forecast(market(s), now.to_pydatetime()) for s in specs]
    assert all(len(f) == 2 for f in ps)
    assert sum(f[0].p for f in ps) == pytest.approx(1.0, abs=1e-6)
    assert all(f[0].p + f[1].p == pytest.approx(1.0) for f in ps)
    assert len(set(calls)) == 1 and len(calls) <= 2  # the model is reused across the legs
    oracle._memo = {}
    sync["last"] = now - pd.Timedelta(days=3)
    stale = posts[posts["imported_at"] <= now - pd.Timedelta(days=3)]
    monkeypatch.setattr(D, "load_posts", lambda f, h, since=None, max_age_hours=None: stale)
    assert oracle.forecast(market(specs[2]), now.to_pydatetime()) == []


def test_oracle_applies_only_to_count_ranges():
    from pmidas.models import Market, Outcome

    def market(q: str) -> Market:
        return Market(condition_id="c", question=q, slug="s", outcomes=(Outcome("y", "Yes"), Outcome("n", "No")),
                      end_time=datetime(2026, 12, 22, 17, tzinfo=UTC))

    assert P.ORACLE.applies(market("Will Elon Musk post 400-419 tweets from December 15 to December 22, 2026?"))
    assert not P.ORACLE.applies(market('Will Elon post "Tesla" on X this week?'))
    assert P.ORACLE.name == "posts.conteo"
    assert timedelta(hours=P.MIN_LEFT_H) > timedelta(0)
