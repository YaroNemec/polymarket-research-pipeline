"""Oracle politica.calificaciones: expert race ratings for the Nov 3, 2026 midterms.

Cook Political Report, Inside Elections and Sabato's Crystal Ball, as Wikipedia tabulated them
at decision time t (the page revision in force at t, read through the MediaWiki revision
history: point in time). Each rating becomes a score (Solid/Safe 3, Likely 2, Lean 1, Tilt 0.5,
Tossup 0; positive for Republicans) and the race's score is the mean over the three raters
present. A one-parameter logistic, P(Republican wins) = 1 / (1 + exp(-b * score)), is fitted on
PAST cycles only (2018, 2020, 2022, 2024: the last ratings before each election against the
winner Wikipedia lists afterwards), never on 2026 outcomes.

Markets: "Will the Democrats/Republicans win the <State> Senate/governor race in 2026?" and
"Will the <party> Party win the <ST>-<N> House seat?" (politica_match). House seats outside the
"competitive seats" table (Safe for everyone) and races where a rater names an independent are
left out. Every 2026 general-election decision is after the July 2026 cutoff: this is a pure
out-of-sample test.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from pmidas.models import Forecast, Market
from pmidas.oracles import politica_data as D
from pmidas.oracles import politica_match as PM
from pmidas.oracles.base import FRAME_COLUMNS

__all__ = ["ORACLE", "RatingsOracle", "fit_slope", "parse_ratings", "past_cycles", "score_of"]

log = logging.getLogger(__name__)

NAME = "politica.calificaciones"
VERSION = "1"
RATERS = ("cook", "ie", "sabato")
LEVEL = {"safe": 3.0, "solid": 3.0, "likely": 2.0, "lean": 1.0, "tilt": 0.5, "tossup": 0.0}
ELECTION_DAY = {2018: "2018-11-06", 2020: "2020-11-03", 2022: "2022-11-08", 2024: "2024-11-05", 2026: "2026-11-03"}
PAST = (2018, 2020, 2022, 2024)
HORIZONS = {"30d": timedelta(days=30), "7d": timedelta(days=7), "1d": timedelta(days=1)}
OFFICES = ("camara", "senado", "gobernador")

_RATING = re.compile(r"\{\{\s*USRaceRating\s*\|\s*([A-Za-z]+)\s*(?:\|\s*([A-Za-z]+))?[^}]*\}\}", re.I)
_USHR = re.compile(r"\{\{\s*ushr\s*\|\s*([A-Z]{2})\s*\|\s*([0-9]+|AL)", re.I)
_LINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_WINNER = re.compile(r"Party shading/(Democratic|Republican|DFL|Independent)", re.I)


def page_titles(office: str, year: int) -> tuple[str, ...]:
    if office == "camara":
        return (f"{year} United States House of Representatives election ratings",
                f"{year} United States House of Representatives elections")
    if office == "senado":
        return (f"{year} United States Senate elections",)
    return (f"{year} United States gubernatorial elections",)


def _rater(header: str) -> str | None:
    h = header.lower()
    if "cook political" in h or "|cook]]" in h or "amy walter|cook" in h:
        return "cook"
    if "inside elections|" in h or "rothenberg|ie" in h or "|ie]]" in h:
        return "ie"
    if "sabato" in h:
        return "sabato"
    if re.search(r"^\s*!?\s*(result|winner)\b", h) or "| result" in h:
        return "result"
    return None


def _row_key(head: str, office: str) -> str | None:
    """'TX-07' for House rows, 'TX' (or 'OH-special') for Senate and governor rows."""
    m = _USHR.search(head)
    if m:
        d = m.group(2).upper()
        return f"{m.group(1).upper()}-{'AL' if d == 'AL' else int(d):0>2}"
    if office == "camara":
        return None
    links = _LINK.findall(head)
    text = " ".join(f"{a} {b}" for a, b in links) if links else head
    for name, code in sorted(PM.STATES.items(), key=lambda kv: -len(kv[0])):
        if name in text:
            return f"{code}-special" if "special" in head.lower() else code
    return None


def _rater_columns(headers: list[str]) -> list[int]:
    """Indexes of the rating columns: headers with a publication date in a {{small|...}} template
    (every rater column has one; PVI, incumbent and result columns do not). Every rating cell is
    a USRaceRating template, in the same order."""
    out = []
    for i, h in enumerate(headers):
        text = re.sub(r"<ref.*?(</ref>|/>)", "", h, flags=re.S)
        if _rater(h) == "result":
            continue
        if re.search(r"\{\{\s*small\s*\|[^}]*\b(19|20)\d{2}", text, re.I):
            out.append(i)
    return out


def parse_ratings(wikitext: str, office: str) -> pd.DataFrame:
    """One row per race of the first table with USRaceRating cells and one of the three raters:
    key, cook/ie/sabato scores (NaN when absent), independent flag, and the winner party
    ("D"/"R"/"I") when the table has a result column. Rows whose number of rating cells does not
    match the dated rater columns are skipped (a merged or broken row)."""
    for table in re.split(r"\n\{\|", wikitext)[1:]:
        table = table.split("\n|}")[0]
        if "USRaceRating" not in table:
            continue
        rows = re.split(r"\n\|-[^\n]*", table)
        headers: list[str] = []
        for r in rows:
            if "USRaceRating" in r:
                break
            headers += [h for h in re.split(r"\n!|!!", "\n" + r) if h.strip() and not h.lstrip().startswith("|")]
        dated = _rater_columns(headers)
        names = [_rater(headers[i]) for i in dated]
        if not any(n in RATERS for n in names):
            continue
        has_result = any(_rater(h) == "result" for h in headers)
        out = []
        for r in rows:
            if "USRaceRating" not in r:
                continue
            head = next((ln for ln in r.split("\n") if ln.lstrip().startswith("!")), "")
            key = _row_key(head, office)
            ratings = _RATING.findall(r)
            if key is None or len(ratings) != len(dated):
                continue
            rec: dict[str, Any] = {"key": key, "independent": False, "winner": None, **{n: np.nan for n in RATERS}}
            for name, (level, party) in zip(names, ratings):
                p = (party or "").strip().upper()
                if p == "I":
                    rec["independent"] = True
                lv = LEVEL.get(level.strip().lower())
                if name not in RATERS or lv is None:
                    continue
                rec[name] = 0.0 if lv == 0 else (lv if p == "R" else -lv if p == "D" else np.nan)
            if has_result:
                w = _WINNER.findall(r.split("USRaceRating")[-1])
                if w:
                    party = w[-1].lower()
                    rec["winner"] = "D" if party in ("democratic", "dfl") else "R" if party == "republican" else "I"
            out.append(rec)
        df = pd.DataFrame(out)
        if len(df):
            return df.drop_duplicates("key", keep=False).reset_index(drop=True)
    return pd.DataFrame(columns=["key", "independent", "winner", *RATERS])


def score_of(df: pd.DataFrame) -> pd.Series:
    """Mean of the raters present (NaN when none)."""
    return df[list(RATERS)].mean(axis=1, skipna=True)


def _revision(f: D.Fetcher, office: str, year: int, t: datetime) -> tuple[pd.DataFrame, str | None]:
    for title in page_titles(office, year):
        rid, ts, text = D.wiki_revision_at(f, title, t)
        if not text:
            continue
        df = parse_ratings(text, office)
        if len(df):
            return df.assign(revid=rid, rev_time=ts, title=title), ts
    return pd.DataFrame(), None


def past_cycles(f: D.Fetcher, years: tuple[int, ...] = PAST) -> pd.DataFrame:
    """Ratings the day before each past election joined to the winner listed ~7 months later."""
    parts = []
    for year in years:
        eday = pd.Timestamp(ELECTION_DAY[year], tz="UTC")
        for office in OFFICES:
            before, _ = _revision(f, office, year, (eday - pd.Timedelta(hours=12)).to_pydatetime())
            after, _ = _revision(f, office, year, (eday + pd.Timedelta(days=210)).to_pydatetime())
            if before.empty or after.empty or after["winner"].isna().all():
                log.info("Sin calificaciones o resultados para %s %d", office, year)
                continue
            m = before.drop(columns=["winner"]).merge(after[["key", "winner"]], on="key", how="inner")
            parts.append(m.assign(year=year, office=office))
    df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    if len(df):
        df["score"] = score_of(df)
        df = df[df["winner"].isin(["D", "R"]) & ~df["independent"].astype(bool) & df["score"].notna()]
    return df.reset_index(drop=True)


def fit_slope(scores: np.ndarray, rep_won: np.ndarray) -> float:
    """Maximum-likelihood b of P(R) = sigmoid(b * score), by Newton steps (no intercept: a rating
    is symmetric between parties, and an intercept would learn one cycle's national mood)."""
    b = 1.0
    for _ in range(100):
        p = 1.0 / (1.0 + np.exp(-b * scores))
        grad = float(np.sum((rep_won - p) * scores))
        hess = float(np.sum(p * (1 - p) * scores * scores))
        if hess <= 0:
            break
        step = grad / hess
        b += step
        if abs(step) < 1e-8:
            break
    return float(b)


def prob_r(score: float | np.ndarray, b: float) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-b * np.asarray(score, dtype=float)))


@dataclass(frozen=True)
class Built:
    frame: pd.DataFrame
    decisions: pd.DataFrame
    past: pd.DataFrame
    slope: float


def build(f: D.Fetcher | None = None) -> Built:
    from pmidas.oracles.politica_kalshi import attach_market_prices

    own = f is None
    f = f or D.Fetcher()
    try:
        past = past_cycles(f)
        b = fit_slope(past["score"].to_numpy(float), (past["winner"] == "R").to_numpy(float))
        universe, pts = D.load_universe()
        universe = universe[universe["payout"].notna()]
        rows = []
        for r in universe.itertuples(index=False):
            s = PM.parse_question(r.question)
            if s is None or s.kind not in OFFICES or s.year != 2026:
                continue
            key = f"{s.state}-{s.district}" if s.kind == "camara" else s.state
            for label, delta in HORIZONS.items():
                rows.append({**r._asdict(), "kind": s.kind, "key": key, "party": s.legs[0], "event": s.event,
                             "h": label, "t": pd.Timestamp(r.end_time) - delta})
        dec = pd.DataFrame(rows)
        dec["t"] = pd.to_datetime(dec["t"], utc=True)
        dec = dec[(dec["t"] < dec["closed_time"]) & (dec["start_time"].isna() | (dec["start_time"] < dec["t"]))]
        got = []
        for (office, t), part in dec.groupby(["kind", "t"]):
            ratings, rev_time = _revision(f, office, 2026, pd.Timestamp(t).to_pydatetime())
            if ratings.empty:
                continue
            ratings = ratings.assign(score=score_of(ratings))
            if office != "camara":  # a state with only a special race: its row is the state's race
                sp = ratings["key"].str.endswith("-special")
                base = ratings.loc[sp, "key"].str.replace("-special", "", regex=False)
                lone = sp & ~base.reindex(ratings.index).isin(set(ratings.loc[~sp, "key"])).fillna(False)
                ratings.loc[lone, "key"] = ratings.loc[lone, "key"].str.replace("-special", "", regex=False)
            cols = ["key", "score", "independent", "revid", "rev_time", *RATERS]
            m = part.merge(ratings[cols], on="key", how="inner")
            got.append(m)
    finally:
        if own:
            f.close()
    dec = pd.concat(got, ignore_index=True) if got else pd.DataFrame()
    if dec.empty:
        return Built(pd.DataFrame(columns=list(FRAME_COLUMNS)), dec, past, b)
    dec = dec[~dec["independent"].astype(bool) & dec["score"].notna()].reset_index(drop=True)
    pr = prob_r(dec["score"].to_numpy(float), b)
    dec["p_oracle"] = np.where(dec["party"] == "R", pr, 1.0 - pr)
    dec["as_of"] = pd.to_datetime(dec["rev_time"], utc=True)
    dec = attach_market_prices(dec, pts)
    df = dec[np.isfinite(dec["p_market"].to_numpy(float))].copy()
    df["oracle"] = NAME
    df["cluster"] = df["event"]
    extras = ["h", "kind", "key", "party", "score", "revid", "price_age_h", *RATERS]
    for c in ("as_of", "t", "start_time", "closed_time"):
        df[c] = pd.to_datetime(df[c], utc=True)
    frame = df[list(FRAME_COLUMNS) + extras].sort_values(["t", "condition_id"]).reset_index(drop=True)
    return Built(frame, dec, past, b)


class RatingsOracle:
    name = NAME
    version = VERSION
    description = ("Elecciones de 2026 en EE. UU. (Senado, gobernaciones, cámara): calificaciones de Cook, "
                   "Inside Elections y Sabato leídas en Wikipedia, calibradas con 2018–2024.")

    def __init__(self) -> None:
        self._slope: float | None = None
        self._f: D.Fetcher | None = None

    def applies(self, market: Market) -> bool:
        s = PM.parse_question(market.question)
        return s is not None and s.kind in OFFICES and s.year == 2026

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        """From the current ratings page (cached for 6 h); the 2026 races are decided, so this only
        matters for later cycles with the same page layout."""
        s = PM.parse_question(market.question)
        if s is None or s.kind not in OFFICES or len(market.outcomes) != 2:
            return []
        f = self._f = self._f or D.Fetcher()
        if self._slope is None:
            past = past_cycles(f)
            self._slope = fit_slope(past["score"].to_numpy(float), (past["winner"] == "R").to_numpy(float))
        hour = pd.Timestamp(as_of).floor("6h").to_pydatetime()
        ratings, rev_time = _revision(f, s.kind, s.year, hour)
        key = f"{s.state}-{s.district}" if s.kind == "camara" else s.state
        row = ratings[ratings["key"] == key] if len(ratings) else ratings
        if row.empty or bool(row["independent"].iloc[0]):
            return []
        score = float(score_of(row).iloc[0])
        if not math.isfinite(score):
            return []
        pr = float(prob_r(score, self._slope))
        p = pr if s.legs[0] == "R" else 1.0 - pr
        stamp = pd.Timestamp(rev_time).to_pydatetime() if rev_time else as_of
        note = f"calificación media {score:+.2f} (R positivo), pendiente {self._slope:.2f}"
        yes, no = market.outcomes[0].token_id, market.outcomes[1].token_id
        return [Forecast(NAME, market.condition_id, yes, p, stamp, None, version=VERSION, note=note),
                Forecast(NAME, market.condition_id, no, 1.0 - p, stamp, None, version=VERSION, note=note)]

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        df = build().frame
        return df[(df["t"] >= pd.Timestamp(since)) & (df["t"] < pd.Timestamp(until))].reset_index(drop=True)


ORACLE = RatingsOracle()
