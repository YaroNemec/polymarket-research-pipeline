"""US sports and US politics markets: which league and market type, or which political kind.

Pure functions of what a market says about itself (slug, tags, question, category), never of
its outcome or volume, so they are safe to use for selection. Labels are Spanish (they reach
reports). Shared by the `eeuu` lens and by anyone who needs the same buckets.

Game slugs look like `nba-den-nop-2026-11-14` (league-away-home-date) for the winner market,
with suffixes for the rest: `-spread-home-1pt5`, `-total-224pt5`, `-1h-spread-...`, `-nrfi`.
"""

from __future__ import annotations

import re
from typing import Iterable

LEAGUES = {"nba": "NBA", "nfl": "NFL", "mlb": "MLB", "nhl": "NHL", "cfb": "Fútbol universitario",
           "cbb": "Básquet universitario", "wnba": "WNBA"}
_TAG_LEAGUE = {"nba": "nba", "nfl": "nfl", "mlb": "mlb", "nhl": "nhl", "cfb": "cfb", "ncaa-basketball": "cbb",
               "wnba": "wnba"}
_GAME = re.compile(r"^(nba|nfl|mlb|nhl|cfb|cbb|wnba)-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2}(?:-(.*))?$")
_GAME_KEY = re.compile(r"^((?:nba|nfl|mlb|nhl|cfb|cbb|wnba)-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2})(?:-|$)")
_PERIOD = re.compile(r"^(1h|2h|1q|f5)-")

WINNER, SPREAD, TOTAL = "ganador del partido", "spread", "total (O/U)"

_US_POL_TAGS = frozenset({
    "trump", "trump-presidency", "us-presidential-election", "midterms", "congress", "gov-shutdown", "nyc-mayor",
    "nyc", "senate-elections", "house", "united-states", "us-politics", "nov-4-elections", "governor", "primaries",
    "us-elections", "supreme-court", "scotus", "fed", "fed-rates", "fomc", "jerome-powell", "powell",
    "tweets-markets", "deprec-us-election", "mayoral-elections", "mayor", "doge", "elon-musk", "epstein", "tariffs",
    "economic-policy"})
_WORLD_TAGS = frozenset({"global-elections", "world-elections", "world", "world-affairs"})
_FED_TAGS = frozenset({"fed", "fed-rates", "fomc", "jerome-powell", "powell"})
_ELECTION_TAGS = frozenset({"midterms", "senate-elections", "house", "nyc-mayor", "mayoral-elections",
                            "us-presidential-election", "nov-4-elections", "primaries", "governor",
                            "deprec-us-election"})
_US_WORDS = re.compile(
    r"\b(trump|biden|vance|harris|newsom|desantis|aoc|ocasio|mamdani|congress|senate|house of representatives|"
    r"speaker|supreme court|scotus|fed\b|fomc|powell|warsh|hassett|white house|republican|democrat|gop|governor|"
    r"u\.s\.|us |united states|doge|musk|tariff|shutdown|impeach|cabinet|attorney general|press secretary|"
    r"executive order|pardon|midterm)", re.I)
_MENTION_SPEAKERS = re.compile(r"trump|vance|leavitt|white house|biden", re.I)
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Congreso y gobierno", re.compile(r"shutdown|bill|act\b|pass|congress|senate|house|filibuster|budget|"
                                       r"debt ceiling|impeach")),
    ("tribunales", re.compile(r"supreme court|scotus|court|judge|ruling|lawsuit|indict|convicted|sentenced|charged")),
    ("cargos y nombramientos", re.compile(r"out as|resign|fired|confirmed|nominate|cabinet|secretary|ambassador|"
                                          r"leave office")),
    ("acciones de Trump y la Casa Blanca", re.compile(r"tariff|trade deal|executive order|pardon|meet|visit|call|"
                                                      r"sign|announce|deport|ban|invoke")),
)
_ELECTION_WORDS = re.compile(r"\b(win|wins|winner)\b.*\b(election|primary|nomination|race|seat|governor|mayor|"
                             r"senate|house)\b|nominee|popular vote|electoral|control the (house|senate)|"
                             r"balance of power|flip")


def game_key(slug: str | None) -> str | None:
    """`nba-den-nop-2026-11-14` for any market of that game, None if the slug is not a game."""
    m = _GAME_KEY.match(slug or "")
    return m.group(1) if m else None


def sport_kind(slug: str | None, tags: Iterable[str] | None) -> tuple[str, str] | None:
    """(league code, market type) of a US-league market, or None. Types: ganador del partido,
    spread, total (O/U), the same per period ("(1T/2T)"), carrera 1.er inning, otro del partido,
    futuros y premios (season markets, recognised by tag)."""
    m = _GAME.match(slug or "")
    if m:
        league, rest = m.group(1), m.group(2) or ""
        if rest == "":
            return league, WINNER
        period = bool(_PERIOD.match(rest))
        if "spread" in rest:
            return league, "spread (1T/2T)" if period else SPREAD
        if "total" in rest:
            return league, "total (1T/2T)" if period else TOTAL
        if rest == "nrfi":
            return league, "carrera 1.er inning"
        return league, "otro del partido"
    tagset = set(tags or ())
    for tag, league in _TAG_LEAGUE.items():
        if tag in tagset:
            return league, "futuros y premios"
    return None


def politics_kind(question: str | None, tags: Iterable[str] | None, category: str | None) -> str | None:
    """Kind of a US-politics market (Fed y tasas, conteo de posts, aprobación, elecciones,
    Congreso y gobierno, tribunales, cargos y nombramientos, acciones de Trump y la Casa Blanca,
    menciones, otras de EE. UU.), or None if it is not about US politics."""
    q = question or ""
    tagset = set(tags or ())
    if category == "mentions":
        return "menciones («¿dirá X?»)" if _MENTION_SPEAKERS.search(q) else None
    if category not in ("politics", "economics"):
        return None
    us_words = bool(_US_WORDS.search(q))
    if not (tagset & _US_POL_TAGS or us_words) or (tagset & _WORLD_TAGS and not us_words):
        return None
    ql = q.lower()
    if tagset & _FED_TAGS or re.search(r"\bfed\b|fomc|interest rate", ql):
        return "Fed y tasas"
    if "tweets-markets" in tagset or "tweets" in ql or "post on truth social" in ql or "posts" in ql:
        return "conteo de posts"
    if "approval" in ql:
        return "aprobación"
    if tagset & _ELECTION_TAGS or _ELECTION_WORDS.search(ql):
        return "elecciones"
    for kind, pattern in _RULES:
        if pattern.search(ql):
            return kind
    return "otras de EE. UU."


__all__ = ["LEAGUES", "SPREAD", "TOTAL", "WINNER", "game_key", "politics_kind", "sport_kind"]
