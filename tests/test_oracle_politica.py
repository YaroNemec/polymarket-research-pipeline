"""US-politics oracles, offline: question parsing, rule matching, Kalshi quotes, the ratings
parser and map (fitted on past cycles only), frame validity and no look-ahead."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from pmidas.oracles import politica_calificaciones as C
from pmidas.oracles import politica_data as D
from pmidas.oracles import politica_kalshi as K
from pmidas.oracles import politica_match as PM
from pmidas.oracles.base import check_frame

FIX = Path(__file__).parent / "fixtures" / "oracles" / "politica"


def _kalshi() -> dict:
    return json.loads((FIX / "kalshi_markets.json").read_text(encoding="utf-8"))


def _rules(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------------------- parsing


@pytest.mark.parametrize("question, kind, event, legs", [
    ("Fed decreases interest rates by 25 bps after December 2025 meeting?", "fed", "fomc-2025-12", ("C25",)),
    ("Fed increases interest rates by 25+ bps after December 2025 meeting?", "fed", "fomc-2025-12", ("H25", "H26")),
    ("Fed decreases interest rates by 50+ bps after December 2025 meeting?", "fed", "fomc-2025-12", ("C26",)),
    ("No change in Fed interest rates after December 2025 meeting?", "fed", "fomc-2025-12", ("H0",)),
    ("Will the Fed increase interest rates by 50+ bps after the June 2026 meeting?", "fed", "fomc-2026-06", ("H26",)),
    ("Will there be no change in Fed interest rates after the April 2026 meeting?", "fed", "fomc-2026-04", ("H0",)),
    ("Will the Republican Party control the House after the 2026 Midterm elections?", "control", "control-H-2026",
     ("R",)),
    ("Will the Democrats win the Texas Senate race in 2026?", "senado", "senado-TX-2026", ("D",)),
    ("Will the Republicans win the New Hampshire governor race in 2026?", "gobernador", "gobernador-NH-2026", ("R",)),
    ("Will the Democratic Party win the NC-03 House seat?", "camara", "camara-NC03-2026", ("D",)),
    ("Will the Republican Party win the AK-AL House seat?", "camara", "camara-AKAL-2026", ("R",)),
])
def test_parse_question(question, kind, event, legs):
    s = PM.parse_question(question)
    assert s is not None and s.kind == kind and s.event == event and s.legs == legs


def test_parse_candidates_and_unrelated():
    s = PM.parse_question("Will Mikie Sherrill win the New Jersey Governor Election in 2025")
    assert s.kind == "candidato" and s.state == "NJ" and s.name == "Mikie Sherrill"
    assert PM.kalshi_event(s) == ("GOVPARTYNJ", "GOVPARTYNJ-25")
    s = PM.parse_question("Will Zohran Mamdani win the 2025 NYC mayoral election?")
    assert PM.kalshi_event(s) == ("KXMAYORNYCPARTY", "KXMAYORNYCPARTY-25")
    assert PM.parse_question("Will Mamdani get over 50% of the vote in the general mayoral election?") is None
    assert PM.parse_question("Will the Fed Cut–Cut–Pause in the next three decisions (Oct–Dec–Jan)?") is None
    assert PM.norm_name("Daniel J. Sullivan Jr.") == "daniel j sullivan"


# ------------------------------------------------------------------------------- matching


def test_fed_pair_sums_hike_legs_and_checks_the_meeting_date():
    fed = _kalshi()["fed"]
    end = pd.Timestamp("2025-12-10T00:00:00Z")
    q = "Fed increases interest rates by 25+ bps after December 2025 meeting?"
    res = PM.match_one("0xabc", q, PM.parse_question(q), fed, _rules("poly_fed_dec2025_rules.txt"), end)
    assert isinstance(res, PM.Pair)
    assert set(res.tickers) == {"KXFEDDECISION-25DEC-H25", "KXFEDDECISION-25DEC-H26"}
    assert res.event == "fomc-2025-12"
    wrong = _rules("poly_fed_dec2025_rules.txt").replace("December 9 - 10, 2025", "December 16 - 17, 2025")
    res = PM.match_one("0xabc", q, PM.parse_question(q), fed, wrong, end)
    assert isinstance(res, PM.Rejected) and "fecha distinta" in res.reason


def test_fed_rejects_missing_event_and_far_deadline():
    fed = _kalshi()["fed"]
    q = "Fed decreases interest rates by 25 bps after January 2026 meeting?"
    res = PM.match_one("0x1", q, PM.parse_question(q), fed, "", pd.Timestamp("2026-01-28T00:00:00Z"))
    assert isinstance(res, PM.Rejected) and "no tiene el evento" in res.reason
    q = "Fed decreases interest rates by 25 bps after December 2025 meeting?"
    res = PM.match_one("0x2", q, PM.parse_question(q), fed, _rules("poly_fed_dec2025_rules.txt"),
                       pd.Timestamp("2025-12-20T00:00:00Z"))
    assert isinstance(res, PM.Rejected) and "plazo distinto" in res.reason


def test_senate_party_pair_and_special_election_rejection():
    tx = _kalshi()["senate_tx"]
    q = "Will the Republicans win the Texas Senate race in 2026?"
    end = pd.Timestamp("2026-11-04T04:59:00Z")
    rules = _rules("poly_senate_tx_rules.txt")
    res = PM.match_one("0x3", q, PM.parse_question(q), tx, rules, end)
    assert isinstance(res, PM.Pair) and res.tickers == ("SENATETX-26-R",)
    res = PM.match_one("0x3", q, PM.parse_question(q), tx, rules.replace("Senate election", "Senate special election"),
                       end)
    assert isinstance(res, PM.Rejected) and "especial" in res.reason


def _leg(ticker, event, rules, close="2026-11-04T04:00:00Z"):
    return {"ticker": ticker, "event_ticker": event, "yes_sub_title": "", "close_time": close, "rules_primary": rules}


@pytest.mark.parametrize("rules, ok", [
    ("If the House member sworn in for CA-37 for the term beginning in 2027 is a member of the Republican Party", True),
    ("If the House member sworn in for the 37th District of California for the term beginning in 2027 is a member "
     "of the Republican Party", True),
    ("If the House member sworn in for the 7th District of California ... Republican Party", False),
    ("If the House member sworn in for CA-38 for the term beginning in 2027 ... Republican Party", False),
])
def test_house_rules_must_name_the_district(rules, ok):
    q = "Will the Republican Party win the CA-37 House seat?"
    ev = "KXHOUSERACE-CA37-26"
    res = PM.match_one("0x4", q, PM.parse_question(q), [_leg(f"{ev}-R", ev, rules)],
                       "the 2026 midterm election", pd.Timestamp("2026-11-04T04:59:00Z"))
    assert isinstance(res, PM.Pair) is ok


def test_control_rules_and_kalshi_typo_rejection():
    q = "Will the Republican Party control the Senate after the 2026 Midterm elections?"
    leg = _leg("CONTROLS-2026-R", "CONTROLS-2026",
               "If the Republican Party has won control of the U.S. Senate in 2026, then the market resolves to Yes.")
    end = pd.Timestamp("2026-11-04T00:00:00Z")
    res = PM.match_one("0x5", q, PM.parse_question(q), [leg], "control of the Senate", end)
    assert isinstance(res, PM.Pair)
    q = "Will the Republicans win the Louisiana Senate race in 2026?"
    leg = _leg("SENATELA-26-R", "SENATELA-26", "If a representative of the Republican party is sworn in as a Senator "
                                               "of Kentucky for the term beginning in 2027")
    res = PM.match_one("0x6", q, PM.parse_question(q), [leg], "2026 Louisiana", pd.Timestamp("2026-11-04T00:00:00Z"))
    assert isinstance(res, PM.Rejected) and "Louisiana" in res.reason


# ------------------------------------------------------------------------------- Kalshi quotes


def _candles(rows):
    return pd.DataFrame({"end": pd.to_datetime([r[0] for r in rows], utc=True), "bid": [r[1] for r in rows],
                         "ask": [r[2] for r in rows], "last": np.nan, "volume": 0.0})


def test_candles_frame_reads_live_and_historical_formats():
    live = D.candles_frame(json.loads((FIX / "candles_live.json").read_text(encoding="utf-8"))["candlesticks"])
    hist = D.candles_frame(json.loads((FIX / "candles_historical.json").read_text(encoding="utf-8"))["candlesticks"])
    assert live[["bid", "ask"]].notna().all().all() and hist[["bid", "ask"]].notna().all().all()
    assert live["end"].is_monotonic_increasing and str(live["end"].dt.tz) == "UTC"
    assert hist["ask"].iloc[0] == pytest.approx(0.01) and hist["bid"].iloc[0] == 0.0


def test_quote_rules():
    c = _candles([("2026-01-01T10:00Z", 0.40, 0.42), ("2026-01-01T11:00Z", 0.30, 0.40),
                  ("2026-01-01T12:00Z", 0.0, 0.01), ("2026-01-01T13:00Z", 0.0, 0.05)])
    t = pd.Timestamp("2026-01-01T10:30Z")
    mid, end, spread, tail = K.quote(c, t)
    assert mid == pytest.approx(0.41) and end <= t and not tail
    assert np.isnan(K.quote(c, pd.Timestamp("2026-01-01T11:00Z"))[0])  # 10¢ spread
    mid, _, _, tail = K.quote(c, pd.Timestamp("2026-01-01T12:00Z"))
    assert mid == pytest.approx(0.005) and tail  # bid 0, ask 1¢: tail quote
    assert np.isnan(K.quote(c, pd.Timestamp("2026-01-01T13:30Z"))[0])  # no bid, ask 5¢
    assert np.isnan(K.quote(c, pd.Timestamp("2026-01-01T09:59Z"))[0])  # nothing before t
    assert np.isnan(K.quote(c, pd.Timestamp("2026-01-01T20:00Z"))[0])  # stale


def test_quote_never_uses_a_candle_after_t():
    c = _candles([(f"2026-01-01T{h:02d}:00Z", 0.40 + h / 100, 0.42 + h / 100) for h in range(1, 20)])
    for minute in range(60, 19 * 60, 37):
        t = pd.Timestamp("2026-01-01T00:00Z") + pd.Timedelta(minutes=minute)
        mid, end, _, _ = K.quote(c, t)
        assert end is not None and end <= t


# ------------------------------------------------------------------------------- frame


def _decisions():
    t = pd.Timestamp("2025-12-03T00:00Z")
    base = {"condition_id": "0xabc", "token_id": "1", "question": "q", "event": "fomc-2025-12", "payout": 1.0,
            "fee_rate": 0.0, "fee_exponent": 1.0, "start_time": pd.Timestamp("2025-08-01T00:00Z"),
            "closed_time": pd.Timestamp("2025-12-10T22:00Z"), "end_time": pd.Timestamp("2025-12-10T00:00Z"),
            "volume_usd": 1.0, "h": "7d", "kind": "fed", "tickers": ["A", "B"], "event_slug": "x",
            "price_age_h": 1.0}
    rows = [{**base, "t": t, "p_kalshi": 0.93, "p_market": 0.90, "kalshi_spread": 0.01, "kalshi_tail": False,
             "kalshi_candle_end": t - pd.Timedelta(minutes=30)},
            {**base, "condition_id": "0xdef", "token_id": "2", "t": t, "p_kalshi": np.nan, "p_market": 0.1,
             "kalshi_spread": np.nan, "kalshi_tail": False, "kalshi_candle_end": pd.NaT}]
    return pd.DataFrame(rows)


def test_to_frame_is_valid_and_point_in_time():
    df = K.to_frame(_decisions())
    assert len(df) == 1  # the row without a Kalshi quote is dropped
    out = check_frame(df)
    assert (out["as_of"] <= out["t"]).all() and out["cluster"].iloc[0] == "fomc-2025-12"
    assert out["kalshi_tickers"].iloc[0] == "A+B"


def test_fetcher_offline_never_fetches(tmp_path):
    f = D.Fetcher(cache=tmp_path, offline=True)
    with pytest.raises(FileNotFoundError):
        f.get("https://example.invalid/x", {}, "nothing.json")
    (tmp_path / "k.json").write_text('{"a": 1}', encoding="utf-8")
    assert f.get("https://example.invalid/x", {}, "k.json") == {"a": 1}


# ------------------------------------------------------------------------------- ratings

WIKI = """
{| class="wikitable sortable"
|- valign=bottom
! District
! [[Cook Partisan Voting Index|CPVI]]<ref>{{cite web|date=2024}}</ref>
! Incumbent
! Last result
! [[Cook Political Report|Cook]]<br />{{small|Nov. 1,<br />2024}}
! [[Stuart Rothenberg|IE]]<br />{{small|Oct. 31,<br />2024}}
! [[Sabato's Crystal Ball|Sabato]]<br />{{small|Nov. 4,<br />2024}}
! [[FiveThirtyEight|538]]{{efn|ranges 2024}}<br />{{Small|Nov. 5,<br />2024}}
! Result
|-
! {{ushr|AZ|1|X}}
| {{Shading PVI|R|2}}
| {{Party shading/Republican}} | {{sortname|David|Schweikert}}
| 50.4% R
| {{USRaceRating|Tossup}}
| {{USRaceRating|Tilt|R}}
| {{USRaceRating|Lean|R}}
| {{USRaceRating|Lean|D|Flip}}
| {{Party shading/Republican}} | [[David Schweikert|Schweikert]]
|-
! {{ushr|NE|2|X}}
| {{Shading PVI|EVEN}}
| {{Party shading/Republican}} | Don Bacon
| 51% R
| {{USRaceRating|Lean|D|Flip}}
| {{USRaceRating|Likely|D|Flip}}
| {{USRaceRating|Lean|D|Flip}}
| {{USRaceRating|Lean|D|Flip}}
| {{Party shading/Democratic}} | [[John Doe]]
|-
! {{ushr|CA|9|X}}
| {{Shading PVI|D|1}}
| x
| y
| {{USRaceRating|Lean|D}}
| {{USRaceRating|Lean|D}}
| {{Party shading/Democratic}} | broken row
|}
"""


def test_parse_ratings_table():
    df = C.parse_ratings(WIKI, "camara").set_index("key")
    assert list(df.index) == ["AZ-01", "NE-02"]  # CA-09 has too few rating cells
    assert df.loc["AZ-01", "cook"] == 0.0 and df.loc["AZ-01", "ie"] == 0.5 and df.loc["AZ-01", "sabato"] == 1.0
    assert df.loc["NE-02", "ie"] == -2.0 and df.loc["NE-02", "winner"] == "D" and df.loc["AZ-01", "winner"] == "R"
    assert C.score_of(df).loc["AZ-01"] == pytest.approx(0.5)


def test_slope_recovers_a_known_map():
    rng = np.random.default_rng(0)
    s = rng.uniform(-3, 3, 4000)
    y = (rng.uniform(size=s.size) < 1 / (1 + np.exp(-2.0 * s))).astype(float)
    assert C.fit_slope(s, y) == pytest.approx(2.0, abs=0.2)


def test_rating_map_uses_past_cycles_only(monkeypatch):
    calls = []

    def fake_revision(f, office, year, t):
        calls.append((office, year, pd.Timestamp(t)))
        before = pd.Timestamp(t) < pd.Timestamp(C.ELECTION_DAY[year], tz="UTC")
        df = pd.DataFrame({"key": ["AA", "BB"], "independent": [False, False],
                           "winner": [None, None] if before else ["R", "D"], "cook": [1.0, -2.0],
                           "ie": [1.0, -2.0], "sabato": [0.5, -1.0]})
        return df, str(t)

    monkeypatch.setattr(C, "_revision", fake_revision)
    past = C.past_cycles(object())
    assert set(past["year"]) == set(C.PAST) and 2026 not in {y for _, y, _ in calls}
    assert all(t < pd.Timestamp("2025-07-01", tz="UTC") for _, _, t in calls)
    assert (past["winner"].isin(["D", "R"])).all()
