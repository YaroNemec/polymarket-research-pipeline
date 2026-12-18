"""Matching football-data matches to Polymarket match events.

The two sources spell teams differently ("Man United" / "Manchester United FC", "Ath Madrid" /
"Club Atlético de Madrid", "M'gladbach" / "Borussia Mönchengladbach"). Names alone mislead
(two "Real", two "Sheffield"), so the team table of each league is learnt from the fixture
list: a Polymarket team that plays on the same days, in the same role (home / away), as a
football-data team, all season long, is that team. Name similarity only breaks ties, and
ALIASES pins the cases a person checked by hand. Matches are then paired on (home, away) with
the dates at most one day apart (football-data dates are UK dates; Polymarket times are UTC).
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

import numpy as np
import pandas as pd

__all__ = ["ALIASES", "match_events", "name_similarity", "normalize", "polymarket_events", "team_table"]

# Words that say "club" in some language and carry no identity.
_STOP = frozenset("""
fc afc cf sc ac as ssc sv vfb vfl tsg fk sk cd ud rcd sd ca club de del la el the calcio us ss rc
cfc bk if ik fsv spvgg sad sl sv07 1 04 05 07 09 1899 1846 1848 1860 1900 1903 1907 1909 1910 ec se cr
""".split())

# Polymarket name -> football-data name, per league code, checked by hand. Only needed where
# the fixture list cannot decide (too few matches in the period) or names disagree badly.
ALIASES: dict[str, dict[str, str]] = {}


def normalize(name: str) -> str:
    """Lowercase ASCII words without club words: "1. FC Köln" -> "koln"."""
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode("ascii").lower()
    s = s.replace("&", " and ").replace("'", "")
    words = [w for w in re.split(r"[^a-z0-9]+", s) if w and w not in _STOP]
    return " ".join(words)


def name_similarity(a: str, b: str) -> float:
    """0..1. Best of the string ratio and a word-prefix cover ("man utd" vs "manchester
    united": every short word starts a long one)."""
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ratio = SequenceMatcher(None, na, nb).ratio()
    wa, wb = na.split(), nb.split()
    short, long_ = (wa, wb) if len(na) <= len(nb) else (wb, wa)
    cover = sum(any(lw.startswith(sw) or sw.startswith(lw) for lw in long_) for sw in short) / len(short)
    return max(ratio, 0.9 * cover)


def polymarket_events(markets: pd.DataFrame) -> pd.DataFrame:
    """One row per Polymarket match event: event_id, prefix, home_pm, away_pm, kickoff, and the
    condition of each outcome (cid_H, cid_D, cid_A). Home and away come from the draw question
    or the event title ("A vs. B"); win markets are assigned to the side whose name they carry."""
    rows = []
    for ev, g in markets.groupby("event_id", sort=False):
        draw = g[g["kind"] == "draw"]
        title = str(g["event_title"].iloc[0] or "")
        if len(draw):
            home, away = draw["draw_home"].iloc[0], draw["draw_away"].iloc[0]
        elif " vs. " in title:
            home, away = (x.strip() for x in title.split(" vs. ", 1))
        else:
            continue
        row = {"event_id": ev, "prefix": g["prefix"].iloc[0], "home_pm": home, "away_pm": away,
               "kickoff": g["game_start_time"].min(), "closed": g["closed_time"].max(),
               "cid_H": None, "cid_D": None, "cid_A": None}
        row["draw_paid"] = float(draw["payout"].iloc[0]) if len(draw) and "payout" in draw else np.nan
        if len(draw):
            row["cid_D"] = draw["condition_id"].iloc[0]
        for _, m in g[g["kind"] == "win"].iterrows():
            sh, sa = name_similarity(m["team"], home), name_similarity(m["team"], away)
            side = "H" if (m["team"] == home or (sh > sa and m["team"] != away)) else "A"
            if row[f"cid_{side}"] is None:
                row[f"cid_{side}"] = m["condition_id"]
        rows.append(row)
    ev = pd.DataFrame(rows)
    if len(ev):
        ev["date_pm"] = pd.to_datetime(ev["kickoff"], utc=True).dt.date
    return ev


TABLE_COLUMNS = ["team_fd", "team_pm", "votes", "share", "similarity", "source"]


def team_table(fd: pd.DataFrame, pm: pd.DataFrame, *, aliases: dict[str, str] | None = None,
               min_pair: float = 0.9, min_votes: int = 2, min_share: float = 0.6) -> pd.DataFrame:
    """football-data team -> Polymarket team for one league, learnt from the fixture lists.

    `fd`: date, home_fd, away_fd. `pm`: date_pm, home_pm, away_pm. Step 1 pairs matches one to
    one (Hungarian) on the sum of both names' similarity, only within one day and either side
    order, keeping pairs that score at least `min_pair` (out of 2). Step 2: every kept pair
    votes for its two teams; a Polymarket name goes to the football-data team it was paired
    with in at least `min_votes` pairs and `min_share` of its votes (or in every pair, if it
    is a near-identical spelling seen once). A team whose name is badly spelt is still found,
    because its opponents' names are not. `aliases`: Polymarket name -> football-data name.
    """
    from scipy.optimize import linear_sum_assignment

    aliases = aliases or {}
    teams_fd = sorted(set(fd["home_fd"]) | set(fd["away_fd"]))
    teams_pm = sorted(set(pm["home_pm"]) | set(pm["away_pm"]))
    if not teams_fd or not teams_pm:
        return pd.DataFrame(columns=TABLE_COLUMNS)
    ifd = {t: i for i, t in enumerate(teams_fd)}
    ipm = {t: i for i, t in enumerate(teams_pm)}
    sim = np.array([[name_similarity(a, b) for b in teams_pm] for a in teams_fd])
    for p, f in aliases.items():
        if f in ifd and p in ipm:
            sim[:, ipm[p]] = 0.0
            sim[ifd[f], ipm[p]] = 1.0
    hf = np.array([ifd[t] for t in fd["home_fd"]])
    af = np.array([ifd[t] for t in fd["away_fd"]])
    hp = np.array([ipm[t] for t in pm["home_pm"]])
    ap = np.array([ipm[t] for t in pm["away_pm"]])
    gap = np.abs((pd.to_datetime(pd.Series(fd["date"])).to_numpy()[:, None]
                  - pd.to_datetime(pd.Series(pm["date_pm"])).to_numpy()[None, :]) / np.timedelta64(1, "D"))
    same = sim[hf][:, hp] + sim[af][:, ap]
    cross = sim[hf][:, ap] + sim[af][:, hp]
    score = np.where(gap <= 1, np.maximum(same, cross), -10.0)
    r, c = linear_sum_assignment(-score)
    votes = np.zeros((len(teams_fd), len(teams_pm)))
    for i, j in zip(r, c):
        if score[i, j] < min_pair:
            continue
        if same[i, j] >= cross[i, j]:
            votes[hf[i], hp[j]] += 1
            votes[af[i], ap[j]] += 1
        else:
            votes[hf[i], ap[j]] += 1
            votes[af[i], hp[j]] += 1
    # Polymarket renames teams now and then ("Arsenal" -> "Arsenal FC"): several Polymarket
    # names may point to one football-data team, never the other way round.
    total = votes.sum(axis=0)
    rows = []
    for j, p in enumerate(teams_pm):
        pinned = aliases.get(p)
        if pinned is not None and pinned in ifd:
            i, source = ifd[pinned], "alias"
        elif total[j] > 0:
            i, source = int(np.argmax(votes[:, j])), "calendario"
        else:
            continue
        f, share = teams_fd[i], float(votes[i, j] / max(total[j], 1))
        sim_fp = name_similarity(f, p)
        strong = votes[i, j] >= min_votes and share >= min_share
        lone = votes[i, j] >= 1 and share == 1.0 and sim_fp >= 0.7  # a short-lived spelling
        if source == "alias" or strong or lone:
            rows.append({"team_fd": f, "team_pm": p, "votes": int(votes[i, j]), "share": share,
                         "similarity": float(sim_fp), "source": source})
    return pd.DataFrame(rows, columns=TABLE_COLUMNS)


def match_events(fd: pd.DataFrame, events: pd.DataFrame, table: pd.DataFrame) -> pd.DataFrame:
    """Pair football-data matches with Polymarket events of the same league through the team
    table: same home and away, dates at most one day apart (the nearest wins). Returns fd rows
    with event_id and `swapped` (Polymarket lists the away side first) added; unmatched rows
    keep event_id NaN."""
    to_fd = dict(zip(table["team_pm"], table["team_fd"]))
    out = fd.copy()
    out["event_id"], out["swapped"] = None, False
    if events.empty:
        return out
    by_pair: dict[tuple[str, str], list[tuple[object, object]]] = {}
    for ev, h, a, d in zip(events["event_id"], events["home_pm"], events["away_pm"], events["date_pm"]):
        hf, af = to_fd.get(h), to_fd.get(a)
        if hf is not None and af is not None:
            by_pair.setdefault((hf, af), []).append((d, ev))
    used: set = set()
    for i, (h, a, d) in enumerate(zip(fd["home_fd"], fd["away_fd"], fd["date"])):
        for pair, swapped in (((h, a), False), ((a, h), True)):
            cands = [(abs((pd.Timestamp(dd) - pd.Timestamp(d)).days), ev) for dd, ev in by_pair.get(pair, [])]
            cands = sorted((gap, ev) for gap, ev in cands if gap <= 1 and ev not in used)
            if cands:
                out.iat[i, out.columns.get_loc("event_id")] = cands[0][1]
                out.iat[i, out.columns.get_loc("swapped")] = swapped
                used.add(cands[0][1])
                break
    return out
