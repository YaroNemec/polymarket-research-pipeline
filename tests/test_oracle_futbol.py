"""Football oracle: question parsing, de-vig, collection times, name matching and a point-in-time
frame built offline from tiny fixtures."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from pmidas.models import Market, Outcome
from pmidas.oracles import futbol as FO
from pmidas.oracles import futbol_data as D
from pmidas.oracles import futbol_frame as F
from pmidas.oracles import futbol_model as M
from pmidas.oracles import futbol_names as N
from pmidas.oracles.base import check_frame
from pmidas.oracles.prices import PriceCache

FIX = Path(__file__).parent / "fixtures" / "oracles" / "futbol"


# ------------------------------------------------------------------------------- parsing


def test_parse_question_reads_win_and_draw_markets():
    assert D.parse_question("Will Manchester United FC win on 2026-01-04?") == {
        "kind": "win", "team": "Manchester United FC", "date": "2026-01-04"}
    assert D.parse_question("Will Leeds United FC vs. Manchester United FC end in a draw?") == {
        "kind": "draw", "home": "Leeds United FC", "away": "Manchester United FC"}
    assert D.parse_question("Will Arsenal win the Premier League?") is None


def test_parse_odds_file_main_league_has_both_phases_and_uk_kickoff():
    df = D.parse_odds_file(FIX / "E0.csv", "E0")
    assert len(df) == 3 and set(df["result"]) <= {"H", "D", "A"}
    first = df.iloc[0]
    assert (first["home_fd"], first["away_fd"], first["result"]) == ("Leeds", "Man United", "D")
    assert first["kickoff_fd"] == pd.Timestamp("2026-01-04 12:30", tz="UTC")  # GMT in January
    for src in ("PS", "B365", "Avg", "BFE"):
        assert np.isfinite(first[f"odds_{src}_pre_H"]) and np.isfinite(first[f"odds_{src}_cierre_H"])


def test_parse_odds_file_new_league_has_closing_odds_only():
    df = D.parse_odds_file(FIX / "BRA.csv", "BRA")
    assert len(df) == 2 and df["home_fd"].tolist() == ["Santos", "Vasco"]
    assert df["odds_Avg_pre_H"].isna().all() and df["odds_Avg_cierre_H"].notna().all()
    assert df["odds_PS_cierre_H"].isna().all()  # Pinnacle columns are empty in late 2026
    assert df["kickoff_fd"].iloc[0] == pd.Timestamp("2026-12-03 00:30", tz="UTC")


# -------------------------------------------------------------------------------- de-vig


def test_devig_methods_sum_to_one_and_shade_longshots():
    odds = np.array([[1.5, 4.2, 7.0], [2.6, 3.3, 2.9]])
    prop = M.devig(odds, "proporcional")
    for m in M.METHODS:
        p = M.devig(odds, m)
        assert np.allclose(p.sum(axis=1), 1.0)
        assert (p > 0).all()
    for m in ("shin", "potencia"):
        p = M.devig(odds, m)
        assert p[0, 2] < prop[0, 2] and p[0, 0] > prop[0, 0]  # longshot down, favourite up


def test_devig_rejects_missing_and_implausible_books():
    odds = np.array([[np.nan, 3.0, 3.0], [1.01, 1.01, 1.05], [0.9, 3.0, 4.0]])
    assert np.isnan(M.devig(odds, "potencia")).all()


def test_choose_method_ignores_matches_after_the_cutoff():
    rng = np.random.default_rng(1)
    n = 400
    p_true = rng.dirichlet([4, 2.5, 3], size=n)
    res = np.array([rng.choice(list("HDA"), p=p) for p in p_true])
    good = 1.0 / (p_true * 1.05)  # sharp book
    bad = 1.0 / (np.clip(p_true + rng.normal(0, 0.08, p_true.shape), 0.03, None) * 1.05)
    bad = 1.0 / ((1.0 / bad) / (1.0 / bad).sum(axis=1, keepdims=True) * 1.05)
    kick = [datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=int(i % 300)) for i in range(n)]
    df = pd.DataFrame({"kickoff_fd": kick, "result": res})
    after = np.array([k >= datetime(2026, 7, 1, tzinfo=UTC) for k in kick])
    for o, i in zip("HDA", range(3)):
        # before the cutoff BFE is the sharp book; after it Avg is, and must not matter
        df[f"odds_BFE_pre_{o}"] = np.where(after, bad[:, i], good[:, i])
        df[f"odds_Avg_pre_{o}"] = np.where(after, good[:, i], bad[:, i])
    choice = M.choose_method(df, "pre", datetime(2026, 7, 1, tzinfo=UTC), sources=("BFE", "Avg"))
    assert choice["fuente"] == "BFE"
    assert max(r["partidos"] for r in choice["tabla"]) == int((~after).sum())


# ------------------------------------------------------------------------- collection times


@pytest.mark.parametrize("match_day, expected", [
    (date(2026, 1, 10), datetime(2026, 1, 9, 18, 0, tzinfo=UTC)),  # Saturday -> Friday, GMT
    (date(2026, 8, 23), datetime(2026, 8, 21, 17, 0, tzinfo=UTC)),  # Sunday -> Friday, BST
    (date(2026, 8, 24), datetime(2026, 8, 21, 17, 0, tzinfo=UTC)),  # Monday -> previous Friday
    (date(2026, 1, 9), datetime(2026, 1, 9, 18, 0, tzinfo=UTC)),  # Friday -> same day
    (date(2026, 1, 14), datetime(2026, 1, 13, 18, 0, tzinfo=UTC)),  # Wednesday -> Tuesday
    (date(2026, 1, 15), datetime(2026, 1, 13, 18, 0, tzinfo=UTC)),  # Thursday -> Tuesday
])
def test_collection_time_follows_football_data_notes(match_day, expected):
    assert M.collection_time(match_day) == expected


# ------------------------------------------------------------------------------- matching


def _fixtures():
    """Six rounds of a four-team league in both spellings; Polymarket renames one team midway."""
    teams_fd = ["Man United", "Wolves", "Nott'm Forest", "Sheffield Weds"]
    teams_pm = ["Manchester United FC", "Wolverhampton Wanderers FC", "Nottingham Forest FC", "Sheffield Wednesday FC"]
    rounds = [(0, 1, 2, 3), (2, 0, 3, 1), (0, 3, 1, 2), (1, 0, 3, 2), (2, 0, 1, 3), (0, 2, 3, 1)]
    fd, pm = [], []
    for k, (a, b, c, d) in enumerate(rounds):
        day = date(2026, 1, 3) + timedelta(days=7 * k)
        for h, w in ((a, b), (c, d)):
            fd.append({"date": day, "home_fd": teams_fd[h], "away_fd": teams_fd[w]})
            ph = teams_pm[h] if not (k >= 4 and h == 0) else "Manchester United"
            pm.append({"event_id": f"e{k}{h}", "date_pm": day + timedelta(days=1 if h == 2 else 0), "home_pm": ph,
                       "away_pm": teams_pm[w]})
    return pd.DataFrame(fd), pd.DataFrame(pm)


def test_team_table_learns_names_from_the_fixture_list():
    fd, pm = _fixtures()
    tab = N.team_table(fd, pm)
    got = dict(zip(tab["team_pm"], tab["team_fd"]))
    assert got["Wolverhampton Wanderers FC"] == "Wolves"
    assert got["Sheffield Wednesday FC"] == "Sheffield Weds"
    assert got["Nottingham Forest FC"] == "Nott'm Forest"
    assert got["Manchester United"] == got["Manchester United FC"] == "Man United"
    m = N.match_events(fd, pm, tab)
    assert m["event_id"].notna().all() and m["event_id"].is_unique and not m["swapped"].any()


def test_match_events_pairs_swapped_order_and_rejects_far_dates():
    fd, pm = _fixtures()
    tab = N.team_table(fd, pm)
    pm2 = pm.copy()
    pm2.loc[0, ["home_pm", "away_pm"]] = pm.loc[0, ["away_pm", "home_pm"]].to_numpy()
    pm2.loc[1, "date_pm"] = pm.loc[1, "date_pm"] + timedelta(days=3)
    m = N.match_events(fd, pm2, tab)
    assert m.loc[0, "event_id"] == pm.loc[0, "event_id"] and bool(m.loc[0, "swapped"])
    assert pd.isna(m.loc[1, "event_id"])


# ----------------------------------------------------------------------------------- frame


def _rows():
    """One matched Saturday game (home favourite) with its three markets."""
    kick = pd.Timestamp("2026-08-22 14:00", tz="UTC")
    base = {"league": "E0", "group": "top5", "date": date(2026, 8, 22), "kickoff_fd": kick, "game_start_time": kick,
            "home_fd": "Arsenal", "away_fd": "Coventry", "result": "H", "event_id": "ev1", "neg_risk_id": "nr1",
            "swapped": False, "start_time": kick - pd.Timedelta(days=5), "closed_time": kick + pd.Timedelta(hours=3),
            "fee_rate": 0.05, "fee_exponent": 1.0, "fee_type": "sports_fees_v3", "volume_usd": 50_000.0,
            "explorer_prices": False}
    odds = {"B365": ((1.25, 6.5, 11.0), (1.2, 7.0, 13.0)), "BFE": ((1.27, 7.0, 12.5), (1.22, 7.6, 15.0)),
            "Avg": ((1.24, 6.3, 10.5), (1.2, 6.8, 12.8))}
    for src, (pre, close) in odds.items():
        for o, a, b in zip("HDA", pre, close):
            base[f"odds_{src}_pre_{o}"], base[f"odds_{src}_cierre_{o}"] = a, b
    rows = []
    for o, payout in zip("HDA", (1.0, 0.0, 0.0)):
        rows.append({**base, "outcome": o, "condition_id": f"c{o}", "token_id": f"t{o}", "payout": payout,
                     "question": f"q{o}", "result_ok": True})
    return pd.DataFrame(rows)


def test_decisions_place_previa_at_collection_and_cierre_at_kickoff():
    rows = _rows()
    pre = F.decisions(rows, "previa", "B365", "potencia")
    assert (pre["as_of"] == pd.Timestamp("2026-08-21 17:00", tz="UTC")).all() and (pre["t"] == pre["as_of"]).all()
    p = M.devig(np.array([[1.25, 6.5, 11.0]]), "potencia")[0]
    assert np.allclose(pre.sort_values("outcome")["p_oracle"], [p[2], p[1], p[0]])  # A, D, H
    close = F.decisions(rows, "cierre", "BFE", "potencia")
    assert (close["t"] == pd.Timestamp("2026-08-22 14:00", tz="UTC")).all()
    late = rows.assign(start_time=pd.Timestamp("2026-08-22 06:00", tz="UTC"))  # listed after the odds
    assert F.decisions(late, "previa", "B365", "potencia").empty


def test_decisions_drop_games_whose_kickoff_sources_disagree():
    rows = _rows().assign(kickoff_fd=pd.Timestamp("2026-08-23 14:00", tz="UTC"))  # rescheduled
    assert F.decisions(rows, "cierre", "BFE", "potencia").empty


def test_swapped_event_maps_outcomes_by_team():
    m = pd.DataFrame([{"event_id": "e", "swapped": True, "cid_H": "pmH", "cid_D": "pmD", "cid_A": "pmA",
                       "league": "E0", "result": "A", "date": date(2026, 1, 3)}])
    mk = pd.DataFrame([{"condition_id": c, "token_id": c + "t", "question": c, "payout": float(c == "pmH"),
                        "fee_rate": 0.0, "fee_exponent": 1.0, "start_time": pd.NaT, "closed_time": pd.NaT,
                        "volume_usd": 0.0, "neg_risk_id": "n", "game_start_time": pd.NaT, "explorer_prices": False,
                        "fee_type": None} for c in ("pmH", "pmD", "pmA")])
    rows = F.outcome_rows(m, mk)
    got = dict(zip(rows["outcome"], rows["condition_id"]))
    assert got == {"H": "pmA", "D": "pmD", "A": "pmH"}
    assert rows["result_ok"].all()  # football-data away win = Polymarket's first-listed team won


def test_frame_reads_prices_point_in_time_and_passes_the_contract(tmp_path):
    rows = _rows()
    dec = pd.concat([F.decisions(rows, lb, "B365" if lb == "previa" else "BFE", "potencia") for lb in F.LABELS])
    kick = pd.Timestamp("2026-08-22 14:00", tz="UTC")
    pts = []
    for tok, price in (("tH", 0.78), ("tD", 0.14), ("tA", 0.08)):
        for hours in range(-60, 3, 3):  # 3 h buckets up to kickoff
            pts.append((tok, kick + pd.Timedelta(hours=hours), price + hours / 1000, 10_800))
    cache_path = tmp_path / "prices.duckdb"
    with PriceCache(cache_path) as cache:
        df = pd.DataFrame(pts, columns=["token_id", "ts", "price", "bucket_seconds"])
        cache.con.register("_p", df)
        cache.con.execute("INSERT INTO prices SELECT * FROM _p")
    priced = F.attach_prices(dec, cache_path=cache_path)
    frame = check_frame(F.to_frame(priced, FO.NAME))
    assert set(frame["h"]) == {"previa", "cierre"} and frame["cluster"].nunique() == 1
    pre_h = frame[(frame["h"] == "previa") & (frame["outcome"] == "H")].iloc[0]
    # Friday 17:00 UTC: the bucket that started at 14:00 ends then and is the last one known
    assert pre_h["p_market"] == pytest.approx(0.78 + (-24) / 1000)
    close_h = frame[(frame["h"] == "cierre") & (frame["outcome"] == "H")].iloc[0]
    assert close_h["p_market"] == pytest.approx(0.78 + (-3) / 1000) and close_h["price_age_h"] == 0


def test_oracle_object_and_applies():
    assert FO.ORACLE.name == "futbol.cuotas" and FO.ORACLE.version and FO.ORACLE.description
    mk = Market(condition_id="c", question="Will Arsenal FC win on 2026-08-22?", slug="s",
                outcomes=(Outcome("y", "Yes"), Outcome("n", "No")), event_slug="epl-ars-cov-2026-08-22")
    assert FO.ORACLE.applies(mk)
    other = Market(condition_id="c", question="Will Arsenal FC win on 2026-08-22?", slug="s",
                   outcomes=(Outcome("y", "Yes"), Outcome("n", "No")), event_slug="nba-lal-bos-2026-08-22")
    assert not FO.ORACLE.applies(other)
    assert FO.ORACLE.forecast(other, datetime(2026, 8, 20, tzinfo=UTC)) == []


@pytest.mark.network
def test_football_data_notes_still_describe_the_collection_times(tmp_path):
    path = D.download(f"{D.BASE_URL}/notes.txt", tmp_path / "notes.txt", max_age_hours=None)
    text = path.read_text(encoding="utf-8", errors="replace")
    assert "Friday afternoons" in text and "Tuesday afternoons" in text
