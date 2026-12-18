"""Pairing a Polymarket game with its ESPN event and its Kalshi event, by league, date and teams.

ESPN is the hub: it knows both teams under several names (display name, short name, location,
nickname, abbreviation), which side is home and the start time. Polymarket names a team by its
nickname ("Nuggets"), its full name ("Los Angeles Angels") or its school ("Army"); Kalshi by its
city or school ("San Antonio", "Northern Iowa") plus a ticker code ("SAS"). A pairing needs BOTH
teams to agree, so a wrong date or a lookalike school cannot pair by itself.

Dates: Polymarket slugs and Kalshi tickers carry the US local date of the game; ESPN's
scoreboard is queried by that same date, and Polymarket's `game_start_time` (UTC) must also be
within MAX_START_GAP of ESPN's start.

Every unpaired game keeps a reason (UNMATCHED_REASONS) for the coverage table.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Iterable, Sequence

import numpy as np
import pandas as pd

__all__ = [
    "MIN_PAIR", "MIN_TEAM", "espn_frame", "kalshi_event_date", "kalshi_events", "match_kalshi", "match_polymarket",
    "norm", "team_sim",
]

MIN_TEAM = 0.72  # each team must look at least this alike
MIN_PAIR = 0.82  # and the pair, on average, at least this
MAX_START_GAP = pd.Timedelta(hours=6)
UNMATCHED_REASONS = {
    "sin_espn": "ESPN no tiene partidos de la liga ese día",
    "sin_hora": "ningún partido de ESPN empieza cerca de esa hora",
    "equipos": "los equipos no coinciden con ningún partido de ESPN",
    "ambiguo": "dos partidos de ESPN encajan igual (doble jornada)",
    "sin_kalshi": "Kalshi no tiene ese partido",
}
_SHORT = {"state": "st", "saint": "st", "se": "southeastern", "sw": "southwestern", "ne": "northeastern",
          "nw": "northwestern", "so": "southern", "no": "north", "ft": "fort", "mt": "mount", "intl": "international",
          "u": "university", "univ": "university", "and": "", "the": "", "of": "",
          # school spellings ESPN uses ("App State", "UL Monroe", "UT Martin", "UAlbany")
          "appalachian": "app", "ul": "louisiana", "ut": "tennessee", "ualbany": "albany"}
_KALSHI_DATE = re.compile(r"-(\d{2})([A-Z]{3})(\d{2})")
_MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV",
                                       "DEC"), 1)}


_GENERIC = frozenset({"st", "university", "college", "north", "south", "east", "west"})


def norm(text: object) -> str:
    """Lowercase ASCII words, common abbreviations spelled out ('SE' -> 'southeastern')."""
    return _norm(str(text or ""))


@lru_cache(maxsize=100_000)
def _norm(text: str) -> str:
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"[^a-z0-9& ]", " ", s.replace("'", "")).replace("&", " ")
    words = [_SHORT.get(w, w) for w in s.split()]
    return " ".join(w for w in words if w)


@lru_cache(maxsize=1_000_000)
def _sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = set(a.split()), set(b.split())
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if small <= big:  # "nuggets" in "denver nuggets": strong, but weaker the more is left over
        return 0.9 + 0.1 * len(small) / len(big)
    return SequenceMatcher(None, a, b).ratio()


def team_sim(names: Iterable[str], variants: Iterable[str]) -> float:
    """Best likeness between any name of one side and any name variant of the other."""
    a = [norm(n) for n in names if n]
    b = [norm(v) for v in variants if v]
    return max((_sim(x, y) for x in a for y in b), default=0.0)


def _espn_variants(t: dict) -> tuple[str, ...]:
    raw = (t.get("name", ""), t.get("short", ""), t.get("location", ""), t.get("nick", ""), t.get("abbr", ""),
           f"{t.get('location', '')} {t.get('nick', '')}")
    return tuple(dict.fromkeys(v for v in (norm(x) for x in raw) if v))


def _tokens(variants: Iterable[str]) -> frozenset[str]:
    return frozenset(w for v in variants for w in v.split() if w not in _GENERIC)


def _nsim(names: Sequence[str], variants: Sequence[str]) -> float:
    return max((_sim(x, y) for x in names for y in variants), default=0.0)


def espn_frame(days: dict[tuple[str, date], list[dict]]) -> pd.DataFrame:
    """One row per ESPN event: league, day (the scoreboard date), id, start (UTC), status,
    home/away team dicts. Events listed on two days keep the first."""
    rows = []
    for (league, day), events in days.items():
        for ev in events:
            home = next((t for t in ev["teams"] if t.get("home")), ev["teams"][1])
            away = next((t for t in ev["teams"] if not t.get("home")), ev["teams"][0])
            rows.append({"league": league, "day": day, "espn_id": ev["id"], "espn_start": ev["start"],
                         "status": ev.get("status", ""), "completed": ev.get("completed", False),
                         "neutral": ev.get("neutral", False), "home": home, "away": away, "odds_now": ev.get("odds", [])})
    df = pd.DataFrame(rows, columns=["league", "day", "espn_id", "espn_start", "status", "completed", "neutral",
                                     "home", "away", "odds_now"])
    df["espn_start"] = pd.to_datetime(df["espn_start"], utc=True)
    df = df.sort_values(["league", "day"]).drop_duplicates(["league", "espn_id"]).reset_index(drop=True)
    df["hv"] = [_espn_variants(t) for t in df["home"]]
    df["av"] = [_espn_variants(t) for t in df["away"]]
    df["htok"] = [_tokens(v) for v in df["hv"]]
    df["atok"] = [_tokens(v) for v in df["av"]]
    return df


def _best(names0: Sequence[str], names1: Sequence[str], cands: pd.DataFrame) -> tuple[int | None, bool, float, str]:
    """(row of cands, outcome-0 team is ESPN home, pair score, reason) of the best candidate."""
    n0 = tuple(v for v in (norm(x) for x in names0) if v)
    n1 = tuple(v for v in (norm(x) for x in names1) if v)
    t0, t1 = _tokens(n0), _tokens(n1)
    scored = []
    for i, (hv, av, ht, at) in enumerate(zip(cands["hv"], cands["av"], cands["htok"], cands["atok"])):
        if not ((t0 & ht or t0 & at) and (t1 & ht or t1 & at)):  # no shared word: cannot be the game
            scored.append((0.0, 0.0, i, True))
            continue
        s0h, s1a = _nsim(n0, hv), _nsim(n1, av)
        s0a, s1h = _nsim(n0, av), _nsim(n1, hv)
        if s0h + s1a >= s0a + s1h:
            scored.append((min(s0h, s1a), (s0h + s1a) / 2, i, True))
        else:
            scored.append((min(s0a, s1h), (s0a + s1h) / 2, i, False))
    ok = [s for s in scored if s[0] >= MIN_TEAM and s[1] >= MIN_PAIR]
    if not ok:
        return None, False, max((s[1] for s in scored), default=0.0), "equipos"
    ok.sort(key=lambda s: -s[1])
    if len(ok) > 1 and abs(ok[0][1] - ok[1][1]) < 1e-9:
        # same teams twice (a doubleheader): the start time decides, if it clearly does
        tied = [s for s in ok if abs(s[1] - ok[0][1]) < 1e-9]
        gaps = cands["_gap"] if "_gap" in cands else None
        if gaps is None:
            return None, False, ok[0][1], "ambiguo"
        tied.sort(key=lambda s: gaps.iloc[s[2]])
        g0, g1 = gaps.iloc[tied[0][2]], gaps.iloc[tied[1][2]]
        if not (g0 <= pd.Timedelta(hours=1) and g1 - g0 >= pd.Timedelta(hours=2)):
            return None, False, ok[0][1], "ambiguo"
        ok = tied
    return ok[0][2], ok[0][3], ok[0][1], ""


def match_polymarket(games: pd.DataFrame, espn: pd.DataFrame) -> pd.DataFrame:
    """`games` (polymarket_games) with espn_id, espn_start, home0 (outcome-0 team is ESPN's home
    team), match_score and reason ('' when paired). Candidates: same league, scoreboard date
    within a day of the slug date, start within MAX_START_GAP of game_start_time."""
    out = games.copy()
    out["espn_id"], out["espn_start"], out["home0"] = None, pd.NaT, None
    out["match_score"], out["reason"] = np.nan, ""
    out["espn_start"] = pd.to_datetime(out["espn_start"], utc=True)
    by_league = {lg: g for lg, g in espn.groupby("league")}
    for idx, r in out.iterrows():
        e = by_league.get(r["league"])
        if e is None or e.empty:
            out.at[idx, "reason"] = "sin_espn"
            continue
        near = e[(pd.to_datetime(e["day"]) - pd.Timestamp(r["slug_date"])).abs() <= pd.Timedelta(days=1)]
        if near.empty:
            out.at[idx, "reason"] = "sin_espn"
            continue
        gap = (near["espn_start"] - r["game_start_time"]).abs()
        cands = near[gap <= MAX_START_GAP].assign(_gap=gap[gap <= MAX_START_GAP])
        if cands.empty:
            out.at[idx, "reason"] = "sin_hora"
            continue
        slug = str(r["slug"]).split("-")
        i, home0, score, reason = _best([r["label0"], slug[1]], [r["label1"], slug[2]], cands.reset_index(drop=True))
        out.at[idx, "match_score"] = score
        if i is None:
            out.at[idx, "reason"] = reason
            continue
        c = cands.iloc[i]
        out.at[idx, "espn_id"], out.at[idx, "espn_start"], out.at[idx, "home0"] = c["espn_id"], c["espn_start"], home0
    return out


# ----------------------------------------------------------------------------------- Kalshi


def kalshi_event_date(ticker: str) -> date | None:
    """US date in a Kalshi game ticker: KXNBAGAME-26DEC11SASBOS -> 2026-12-11."""
    m = _KALSHI_DATE.search(ticker or "")
    if not m or m.group(2) not in _MONTHS:
        return None
    try:
        return date(2000 + int(m.group(1)), _MONTHS[m.group(2)], int(m.group(3)))
    except ValueError:
        return None


def kalshi_events(markets: Sequence[dict], league: str) -> pd.DataFrame:
    """One row per Kalshi game event with its two team markets (ticker, name, code, result)."""
    rows: dict[str, dict] = {}
    for m in markets:
        ev = m.get("event_ticker") or ""
        d = kalshi_event_date(ev)
        if d is None:
            continue
        r = rows.setdefault(ev, {"league": league, "event_ticker": ev, "day": d, "teams": []})
        r["teams"].append({"ticker": m["ticker"], "name": m.get("yes_sub_title") or "",
                           "code": m["ticker"].rsplit("-", 1)[-1], "result": m.get("result")})
    df = pd.DataFrame([r for r in rows.values() if len(r["teams"]) == 2],
                      columns=["league", "event_ticker", "day", "teams"])
    return df.reset_index(drop=True)


def match_kalshi(games: pd.DataFrame, espn: pd.DataFrame, kalshi: pd.DataFrame) -> pd.DataFrame:
    """For paired games (espn_id set): the Kalshi tickers of the outcome-0 and outcome-1 teams
    (k0, k1). A Kalshi event pairs with an ESPN event of the same league and date when both
    teams agree; then each Kalshi team goes with the ESPN team it resembles most."""
    out = games.copy()
    out["k0"], out["k1"], out["kalshi_event"] = None, None, None
    ek = {}
    for (lg, d), part in kalshi.groupby(["league", "day"]):
        off = (pd.to_datetime(espn["day"]) - pd.Timestamp(d)).abs()
        # a series (same teams on consecutive days) is decided by the date: same day wins
        near = (espn["league"] == lg) & (off <= pd.Timedelta(days=1))
        cands = espn[near].assign(_gap=off[near]).reset_index(drop=True)
        if cands.empty:
            continue
        for r in part.itertuples(index=False):
            a, b = r.teams
            i, a_home, _, _ = _best([a["name"], a["code"]], [b["name"], b["code"]], cands)
            if i is None:
                continue
            ek[(lg, cands.loc[i, "espn_id"])] = (r.event_ticker, a["ticker"] if a_home else b["ticker"],
                                                  b["ticker"] if a_home else a["ticker"])
    for idx, r in out.iterrows():
        if r.get("espn_id") is None or pd.isna(r.get("espn_id")):
            continue
        hit = ek.get((r["league"], r["espn_id"]))
        if hit is None:
            continue
        ev, home_t, away_t = hit
        out.at[idx, "kalshi_event"] = ev
        out.at[idx, "k0"], out.at[idx, "k1"] = (home_t, away_t) if r["home0"] else (away_t, home_t)
    return out


def coverage(games: pd.DataFrame) -> pd.DataFrame:
    """Per league: games, paired with ESPN, with Kalshi, and the unpaired reasons."""
    g = games.assign(espn=games["espn_id"].notna(), kal=games["k0"].notna() if "k0" in games else False)
    t = g.groupby("league").agg(partidos=("condition_id", "size"), con_espn=("espn", "sum"), con_kalshi=("kal", "sum"))
    t["pct_espn"] = t["con_espn"] / t["partidos"]
    t["pct_kalshi"] = t["con_kalshi"] / t["partidos"]
    reasons = g[g["reason"] != ""].groupby(["league", "reason"]).size().unstack(fill_value=0)
    return t.join(reasons, how="left").fillna(0)


def to_utc(x: object) -> datetime:
    return pd.Timestamp(x).tz_convert("UTC").to_pydatetime()
