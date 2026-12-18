"""US sports oracles: parsing, pairing, de-vig, Kalshi mids and point-in-time frames (offline).

Fixtures in tests/fixtures/oracles/deportes are real ESPN and Kalshi responses trimmed by hand.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from pmidas.oracles import deportes_data as D
from pmidas.oracles import deportes_frame as F
from pmidas.oracles import deportes_match as M
from pmidas.oracles.base import FRAME_COLUMNS, check_frame
from pmidas.oracles.prices import PriceCache

FIX = Path(__file__).parent / "fixtures" / "oracles" / "deportes"


def _load(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _espn() -> pd.DataFrame:
    events = D.parse_scoreboard(_load("espn_scoreboard_nba.json"))
    return M.espn_frame({("nba", date(2026, 11, 14)): events})


def _game(**kw) -> dict:
    base = {"condition_id": "0xabc", "league": "nba", "slug": "nba-den-nop-2026-11-14", "slug_date": date(2026, 11, 14),
            "label0": "Nuggets", "label1": "Pelicans", "game_start_time": pd.Timestamp("2026-11-15T00:00Z")}
    return {**base, **kw}


# ------------------------------------------------------------------------------- parsing


def test_parse_scoreboard_keeps_teams_sides_and_start() -> None:
    events = D.parse_scoreboard(_load("espn_scoreboard_nba.json"))
    assert [e["id"] for e in events] == ["401909980", "401909981"]
    ev = events[0]
    home = next(t for t in ev["teams"] if t["home"])
    assert home["name"] == "New Orleans Pelicans" and home["abbr"] == "NO"
    assert ev["start"] == "2026-11-15T00:00Z" and ev["completed"]


def test_moneyline_open_close_and_implied_probability() -> None:
    items = [D._trim(it) for it in _load("espn_odds_nba.json")["items"]]
    assert "$ref" not in json.dumps(items)
    op, cl = D.moneyline(items, "open"), D.moneyline(items, "close")
    assert (op["away"], op["home"]) == (-556.0, 417.0)
    assert (cl["away"], cl["home"]) == (-650.0, 470.0)
    assert op["provider"] == "DraftKings"
    assert D.american_to_prob(-556) == pytest.approx(556 / 656)
    assert D.american_to_prob("+417") == pytest.approx(100 / 517)
    assert D.american_to_prob("EVEN") == pytest.approx(0.5)
    assert D.american_to_prob("garbage") is None


def test_devig_methods_remove_the_margin_and_shade_longshots() -> None:
    q_fav, q_dog = np.array([556 / 656]), np.array([100 / 517])
    mult = F.devig2(q_fav, q_dog, "multiplicativo")[0]
    power = F.devig2(q_fav, q_dog, "potencia")[0]
    shin = F.devig2(q_fav, q_dog, "shin")[0]
    assert mult == pytest.approx(q_fav[0] / (q_fav[0] + q_dog[0]))
    assert power > mult and shin > mult  # both move probability from the longshot to the favourite
    assert 0.5 < mult < 1 and power < 1 and shin < 1
    # no margin: every method returns the line itself; implausible books are refused
    assert F.devig2(np.array([0.6]), np.array([0.4]), "shin")[0] == pytest.approx(0.6)
    assert np.isnan(F.devig2(np.array([0.9]), np.array([0.9]), "multiplicativo")[0])
    with pytest.raises(ValueError):
        F.devig2(q_fav, q_dog, "otro")


# ------------------------------------------------------------------------------- pairing


def test_norm_and_team_similarity() -> None:
    assert M.norm("St. John's Red Storm") == M.norm("Saint Johns Red Storm")
    assert M.norm("SE Louisiana") == "southeastern louisiana"
    assert M.team_sim(["Nuggets"], ["Denver Nuggets", "DEN"]) > 0.9
    assert M.team_sim(["Pelicans"], ["Denver Nuggets", "DEN"]) < 0.6


def test_match_polymarket_pairs_both_teams_and_sides() -> None:
    games = pd.DataFrame([_game(),
                          _game(condition_id="0xdef", slug="nba-dal-cle-2026-11-14", label0="Cavaliers",
                                label1="Mavericks", game_start_time=pd.Timestamp("2026-11-15T00:30Z")),
                          _game(condition_id="0x111", slug="nba-bos-mia-2026-11-14", label0="Celtics", label1="Heat"),
                          _game(condition_id="0x222", game_start_time=pd.Timestamp("2026-11-16T00:00Z"))])
    out = M.match_polymarket(games, _espn()).set_index("condition_id")
    assert out.loc["0xabc", "espn_id"] == "401909980" and out.loc["0xabc", "home0"] == False  # noqa: E712
    assert out.loc["0xdef", "espn_id"] == "401909981" and out.loc["0xdef", "home0"] == True  # noqa: E712
    assert out.loc["0x111", "reason"] == "equipos"  # same day and time, other teams
    assert out.loc["0x222", "reason"] == "sin_hora"  # a day off: never paired on names alone


def test_doubleheader_is_decided_by_start_time() -> None:
    events = D.parse_scoreboard(_load("espn_scoreboard_nba.json"))
    second = {**events[0], "id": "999", "start": "2026-11-15T04:00Z"}  # same teams, 4 h later
    espn = M.espn_frame({("nba", date(2026, 11, 14)): [events[0], second]})
    out = M.match_polymarket(pd.DataFrame([_game(game_start_time=pd.Timestamp("2026-11-15T04:00Z")),
                                           _game(condition_id="0x9", game_start_time=pd.Timestamp("2026-11-15T02:00Z"))]),
                             espn).set_index("condition_id")
    assert out.loc["0xabc", "espn_id"] == "999"
    assert out.loc["0x9", "reason"] == "ambiguo"  # halfway between: no pairing
    assert M.norm("Appalachian State") == M.norm("App State") and M.norm("UL Monroe") == M.norm("Louisiana-Monroe")


def test_kalshi_event_date_and_pairing() -> None:
    assert M.kalshi_event_date("KXNBAGAME-26DEC11SASBOS-SAS") == date(2026, 12, 11)
    assert M.kalshi_event_date("KXNBAGAME-26XYZ11SASBOS") is None
    markets = _load("kalshi_markets_nba.json")["markets"]
    kal = M.kalshi_events(markets, "nba")
    assert len(kal) == 1 and {t["code"] for t in kal.loc[0, "teams"]} == {"SAS", "BOS"}
    espn = M.espn_frame({("nba", date(2026, 12, 11)): [{
        "id": "9", "start": "2026-12-12T00:30Z", "teams": [
            {"id": "2", "abbr": "BOS", "name": "Boston Celtics", "short": "Celtics", "location": "Boston",
             "nick": "Celtics", "home": True},
            {"id": "24", "abbr": "SA", "name": "San Antonio Spurs", "short": "Spurs", "location": "San Antonio",
             "nick": "Spurs", "home": False}]}]})
    games = pd.DataFrame([_game(slug="nba-sas-bos-2026-12-11", slug_date=date(2026, 12, 11), label0="Spurs",
                                label1="Celtics", game_start_time=pd.Timestamp("2026-12-12T00:30Z"))])
    out = M.match_kalshi(M.match_polymarket(games, espn), espn, kal)
    assert out.loc[0, "k0"] == "KXNBAGAME-26DEC11SASBOS-SAS" and out.loc[0, "k1"] == "KXNBAGAME-26DEC11SASBOS-BOS"


# ------------------------------------------------------------------------------- Kalshi mids


def test_kalshi_candles_parse_both_api_styles() -> None:
    live = D._candle(_load("kalshi_candles.json")["candlesticks"][0])
    assert live[1] == pytest.approx(0.58) and live[2] == pytest.approx(0.61)
    hist = D._candle({"end_period_ts": 10, "yes_bid": {"close": "0.42"}, "yes_ask": {"close": "0.50"},
                      "price": {"close": None}, "volume": "0.00"})
    assert hist[:3] == [10, 0.42, 0.50] and hist[3] is None


def test_kalshi_mid_rules() -> None:
    t0 = pd.Timestamp("2026-12-11T20:00Z")
    s = int(t0.timestamp())
    candles = [[s - 7200, 0.40, 0.44], [s - 3600, 0.50, 0.52], [s + 3600, 0.90, 0.92]]
    mid, spread, age = F.kalshi_mid(candles, t0)
    assert mid == pytest.approx(0.51) and spread == pytest.approx(0.02) and age == pytest.approx(1.0)
    assert np.isnan(F.kalshi_mid([[s, 0.40, 0.47]], t0)[0])  # wider than 6 cents
    assert np.isnan(F.kalshi_mid([[s, 0.0, 0.47]], t0)[0])  # empty bid
    assert np.isnan(F.kalshi_mid([[s - 4 * 3600, 0.50, 0.52]], t0)[0])  # stale
    assert np.isnan(F.kalshi_mid([[s + 60, 0.50, 0.52]], t0)[0])  # nothing ended by then
    p, _ = F.kalshi_pair_mid([[s, 0.50, 0.52]], [[s, 0.46, 0.50]], t0)
    assert p == pytest.approx((0.51 + 0.52) / 2)
    p, _ = F.kalshi_pair_mid([[s, 0.50, 0.52]], None, t0)
    assert p == pytest.approx(0.51)


# ------------------------------------------------------------------------- frame, point in time


def _pairs() -> pd.DataFrame:
    start = pd.Timestamp("2026-08-10T23:00Z")
    rows = []
    for i in range(3):
        rows.append({"condition_id": f"0x{i}", "token_id": f"tok{i}", "question": f"A{i} vs. B{i}",
                     "event_id": f"ev{i}", "neg_risk_id": None, "league": "mlb", "espn_id": str(i), "home0": False,
                     "label0": f"A{i}", "label1": f"B{i}", "slug": f"mlb-a{i}-b{i}-2026-08-10", "k0": f"K{i}-A",
                     "k1": f"K{i}-B", "start_time": start - pd.Timedelta(days=3),
                     "closed_time": start + pd.Timedelta(hours=3), "game_start_time": start, "payout": float(i % 2),
                     "fee_rate": 0.05, "fee_exponent": 1.0, "volume_usd": 1e5, "fee_type": "sports_fees_v3",
                     "explorer_prices": False})
    return pd.DataFrame(rows)


def test_decisions_need_an_open_market() -> None:
    p = _pairs()
    p.loc[0, "start_time"] = p.loc[0, "game_start_time"] - pd.Timedelta(hours=10)  # created after the 24 h decision
    dec = F.decisions(p)
    assert set(dec.loc[dec["condition_id"] == "0x0", "h"]) == {"6h", "2h"}
    assert (dec["t"] < dec["game_start_time"]).all() and (dec["t"] > dec["start_time"]).all()


def test_frame_is_point_in_time_and_valid(tmp_path: Path) -> None:
    p = _pairs()
    start = p.loc[0, "game_start_time"]
    pts = []
    for i in range(3):  # 3 h buckets ending well before each decision, plus a point after the game
        for k in range(30, 0, -3):
            pts.append((f"tok{i}", start - pd.Timedelta(hours=k), 0.40 + 0.01 * i, 10800))
        pts.append((f"tok{i}", start + pd.Timedelta(hours=1), 0.99, 10800))
    with PriceCache(tmp_path / "p.duckdb") as pc:
        df = pd.DataFrame(pts, columns=["token_id", "ts", "price", "bucket_seconds"])
        pc.con.register("_n", df)
        pc.con.execute("INSERT INTO prices SELECT * FROM _n")
    dec = F.attach_prices(F.decisions(p), tmp_path / "p.duckdb")
    assert np.isfinite(dec["p_market"]).all()
    assert (dec["price_available_at"] <= dec["t"]).all()  # never a price known after the decision
    assert (dec["p_market"] < 0.9).all()  # the post-game point is not tradable
    # the point's own time (bucket start) comes before it was known, which comes before t
    assert (dec["price_ts"] + pd.Timedelta(hours=3) == dec["price_available_at"]).all()
    # Kalshi is read at the market price's own time, never later than t
    as_of = pd.to_datetime(dec["price_ts"], utc=True)
    late = int((start + pd.Timedelta(hours=1)).timestamp())
    candles = [[int((start - pd.Timedelta(hours=h)).timestamp()), 0.45, 0.47] for h in range(30, 0, -1)]
    candles.append([late, 0.97, 0.99])  # after every decision: must not leak
    dec["as_of"] = as_of
    dec["p_oracle"] = [F.kalshi_pair_mid(candles, None, a)[0] for a in as_of]
    assert (dec["as_of"] <= dec["t"]).all()
    assert np.allclose(dec["p_oracle"].to_numpy(dtype=float), 0.46)
    frame = check_frame(F.to_frame(dec, "deportes.kalshi"))
    assert list(frame.columns[:len(FRAME_COLUMNS)]) == list(FRAME_COLUMNS)
    assert frame["cluster"].nunique() == 3 and set(frame["h"]) == {"24h", "6h", "2h"}
    bad = frame.copy()
    bad.loc[0, "as_of"] = bad.loc[0, "t"] + timedelta(minutes=1)
    with pytest.raises(ValueError):
        check_frame(bad)
    # the diagnostic read (bucket start) is fresher than the tradable rule but never after its time
    got = F.price_by_start(dec, tmp_path / "p.duckdb", "t")
    assert (got["pm_ts"] <= got["t"]).all() and (got["pm_ts"] >= got["price_ts"]).all()
    assert (got["pm_price"] < 0.9).all()


def test_open_line_is_never_newer_than_the_market_price() -> None:
    from pmidas.oracles import deportes_cuotas as C

    start = pd.Timestamp("2026-08-10T23:00Z")
    dec = pd.DataFrame({"league": ["nba", "nba", "nba", "nfl"],
                        "t": [start - pd.Timedelta(hours=h) for h in (2, 6, 24, 24)],
                        "game_start_time": [start] * 4,
                        "price_ts": [start - pd.Timedelta(hours=h) for h in (5, 20, 27, 27)]})
    as_of, keep = C.line_known(dec, {"nba": 12.0, "nfl": 48.0})
    # kept only when the line (public 12 h / 48 h before) is no newer than the price's information
    assert keep.tolist() == [True, False, False, True]
    assert (as_of <= dec["t"]).all() and (as_of[keep] <= dec.loc[keep, "price_ts"]).all()
    assert as_of[0] == start - pd.Timedelta(hours=12)
    as_t, all_rows = C.line_known(dec, None)  # no control: the optimistic bound
    assert all_rows.all() and (as_t == dec["t"]).all()


# ------------------------------------------------------------------------------- cache


def test_jsonl_cache_resumes_and_skips_cut_lines(tmp_path: Path) -> None:
    c = D.JsonlCache(tmp_path / "c.jsonl")
    c.put("a", {"x": 1}, final=True)
    c.put("b", {"x": 2}, final=False)
    with (tmp_path / "c.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"key": "c", "x": ')  # a crash in the middle of a line
    again = D.JsonlCache(tmp_path / "c.jsonl")
    assert again.get("a")["x"] == 1 and again.get("c") is None
    assert again.get("a", timedelta(seconds=0)) is not None  # final rows never expire
    old = again.rows()["b"]
    old["at"] = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    assert again.get("b", timedelta(hours=1)) is None and again.get("b") is not None


def test_oracles_are_discovered() -> None:
    from pmidas import oracles

    found = oracles.discover(strict=True)
    assert {"deportes.kalshi", "deportes.cuotas"} <= set(found)
    m = type("M", (), {"slug": "nba-den-nop-2026-11-14", "outcomes": (1, 2)})()
    assert found["deportes.kalshi"].applies(m) and found["deportes.cuotas"].applies(m)
    m.slug = "nba-den-nop-2026-11-14-spread-home-1pt5"
    assert not found["deportes.kalshi"].applies(m)


@pytest.mark.network
def test_espn_and_kalshi_answer_as_expected(tmp_path: Path) -> None:
    with D.research_client() as http:
        events = D.scoreboard(http, D.LEAGUES["nba"], date(2026, 11, 14), D.JsonlCache(tmp_path / "s.jsonl"))
        assert any(e["id"] == "401909980" for e in events)
        cut = http.get_json(f"{D.KALSHI_URL}/historical/cutoff")
        assert "market_settled_ts" in cut
