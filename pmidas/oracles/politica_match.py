"""Which Kalshi markets resolve exactly like a Polymarket US-politics market.

A pair is accepted only when both venues ask the same question with the same deadline: the
same FOMC meeting and move, the same chamber and cycle, the same race and party. Every
Polymarket question the parsers read but cannot pair is kept with the reason (`Rejected`), so
the report can say what was left out and why. Nothing here touches the network: the Kalshi
markets of each event and the Polymarket rules text are passed in.

Kinds (`Spec.kind`):
- "fed": "<move> after the <Month YYYY> meeting" vs KXFEDDECISION-<YY><MON>. A "25+ bps hike" is
  the sum of Kalshi's "Hike 25bps" and "Hike >25bps" (mutually exclusive outcomes).
- "control": which party controls the House or Senate after the 2026 midterms (CONTROLH/S).
- "senado", "gobernador": party winning a 2026 Senate or governor race (SENATE<ST>, GOVPARTY<ST>).
- "camara": party winning a House seat in 2026 (KXHOUSERACE-<ST><NN>-26).
- "candidato": a named candidate in the 2025 NJ and VA governor races and the 2025 NYC mayoral
  race, against Kalshi's per-party or per-person legs whose label is that candidate.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, Mapping

import pandas as pd

__all__ = ["Pair", "Rejected", "Spec", "kalshi_candidates", "kalshi_event", "match_one", "parse_question", "STATES"]

STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID",
    "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA",
    "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
    "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX",
    "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
    "Wisconsin": "WI", "Wyoming": "WY",
}
CODES = {v: k for k, v in STATES.items()}
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
PARTY = {"democrats": "D", "democratic": "D", "republicans": "R", "republican": "R"}
# Kalshi FOMC outcome labels (yes_sub_title) -> code; old series used other words for "hold".
FED_LABELS = {"hike >25bps": "H26", "hike 25bps": "H25", "fed maintains rate": "H0", "no change": "H0",
              "hike 0bps": "H0", "no cut/hike": "H0", "cut 25bps": "C25", "cut >25bps": "C26"}

_FED = re.compile(r"^(?:will the )?fed (decrease|increase)s? interest rates by (25|50)(\+?) bps after (?:the )?"
                  r"([a-z]+) (\d{4}) meeting\??$", re.I)
_FED_HOLD = re.compile(r"^(?:will there be )?no change in fed interest rates after (?:the )?([a-z]+) (\d{4}) "
                       r"meeting\??$", re.I)
_CONTROL = re.compile(r"^will the (republican|democratic) party control the (house|senate) after the (2026) "
                      r"midterm elections\?$", re.I)
_RACE = re.compile(r"^will the (democrats|republicans) win the ([a-z ]+?) (senate|governor) race in (2026)\?$", re.I)
_SEAT = re.compile(r"^will the (democratic|republican) party win the ([A-Z]{2})-(\d{1,2}|AL) house seat\?$", re.I)
_CAND_GOV = re.compile(r"^will (.+?) win the (new jersey|virginia) governor election in (2025)\??$", re.I)
_CAND_NYC = re.compile(r"^will (.+?) win the (2025) nyc mayoral election\?$", re.I)


@dataclass(frozen=True)
class Spec:
    """What a Polymarket question asks, in venue-neutral terms."""

    kind: str
    event: str  # the underlying event, used as the cluster key (e.g. "fomc-2025-12", "senado-TX-2026")
    legs: tuple[str, ...] = ()  # fed: Kalshi outcome codes summed; races: party codes; candidato: ()
    state: str = ""
    year: int = 0
    month: int = 0
    party: str = ""
    name: str = ""  # candidato
    district: str = ""


@dataclass(frozen=True)
class Pair:
    condition_id: str
    kind: str
    event: str
    tickers: tuple[str, ...]  # Kalshi markets whose YES mids add up to this market's YES
    series: str
    kalshi_close: str
    note: str = ""


@dataclass(frozen=True)
class Rejected:
    condition_id: str
    question: str
    kind: str
    reason: str
    extra: Mapping[str, str] = field(default_factory=dict)


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()


def norm_name(text: str) -> str:
    """Lower-case ASCII name without punctuation or suffixes, for candidate labels."""
    t = re.sub(r"[^a-z ]", " ", _ascii(text))
    t = re.sub(r"\b(jr|sr|ii|iii)\b", " ", t)
    return " ".join(t.split())


def parse_question(question: str) -> Spec | None:
    """The Spec of a Polymarket question the matchers can pair, or None."""
    q = " ".join(str(question).split())
    m = _FED.match(q)
    if m:
        move, bps, plus, month, year = m.group(1).lower(), m.group(2), m.group(3), m.group(4).lower(), int(m.group(5))
        if month not in MONTHS:
            return None
        if move == "decrease":
            legs = ("C25",) if bps == "25" and not plus else ("C26",) if bps == "50" else ("C25", "C26")
        else:
            legs = ("H25",) if bps == "25" and not plus else ("H25", "H26") if bps == "25" else ("H26",)
        mi = MONTHS.index(month) + 1
        return Spec("fed", f"fomc-{year}-{mi:02d}", legs, year=year, month=mi)
    m = _FED_HOLD.match(q)
    if m and m.group(1).lower() in MONTHS:
        mi, year = MONTHS.index(m.group(1).lower()) + 1, int(m.group(2))
        return Spec("fed", f"fomc-{year}-{mi:02d}", ("H0",), year=year, month=mi)
    m = _CONTROL.match(q)
    if m:
        ch = "H" if m.group(2).lower() == "house" else "S"
        year = int(m.group(3))
        return Spec("control", f"control-{ch}-{year}", (PARTY[m.group(1).lower()],), state=ch, year=year)
    m = _RACE.match(q)
    if m:
        st = STATES.get(m.group(2).strip().title())
        if st is None:
            return None
        kind = "senado" if m.group(3).lower() == "senate" else "gobernador"
        return Spec(kind, f"{kind}-{st}-{m.group(4)}", (PARTY[m.group(1).lower()],), state=st, year=int(m.group(4)))
    m = _SEAT.match(q)
    if m and m.group(2).upper() in CODES:
        st, d = m.group(2).upper(), m.group(3).upper()
        d = "AL" if d == "AL" else f"{int(d):02d}"
        return Spec("camara", f"camara-{st}{d}-2026", (PARTY[m.group(1).lower()],), state=st, year=2026, district=d)
    m = _CAND_GOV.match(q)
    if m:
        st = STATES[m.group(2).title()]
        return Spec("candidato", f"gobernador-{st}-{m.group(3)}", state=st, year=int(m.group(3)), name=m.group(1))
    m = _CAND_NYC.match(q)
    if m:
        return Spec("candidato", f"alcaldia-NYC-{m.group(2)}", state="NYC", year=int(m.group(2)), name=m.group(1))
    return None


def kalshi_event(spec: Spec) -> tuple[str, str]:
    """(series, event ticker) on Kalshi for a Spec."""
    yy = f"{spec.year % 100:02d}"
    if spec.kind == "fed":
        return "KXFEDDECISION", f"KXFEDDECISION-{yy}{MONTHS[spec.month - 1][:3].upper()}"
    if spec.kind == "control":
        series = "CONTROLH" if spec.state == "H" else "CONTROLS"
        return series, f"{series}-{spec.year}"
    if spec.kind == "senado":
        return f"SENATE{spec.state}", f"SENATE{spec.state}-{yy}"
    if spec.kind == "gobernador":
        return f"GOVPARTY{spec.state}", f"GOVPARTY{spec.state}-{yy}"
    if spec.kind == "camara":
        return "KXHOUSERACE", f"KXHOUSERACE-{spec.state}{spec.district}-{yy}"
    if spec.kind == "candidato" and spec.state == "NYC":
        return "KXMAYORNYCPARTY", f"KXMAYORNYCPARTY-{yy}"
    if spec.kind == "candidato":
        return f"GOVPARTY{spec.state}", f"GOVPARTY{spec.state}-{yy}"
    raise ValueError(spec.kind)


def kalshi_candidates(spec: Spec) -> list[tuple[str, str]]:
    """Where to look, in order. Kalshi lists most 2026 House seats in KXHOUSERACE but the
    competitive ones in their own series (HOUSEAZ1, HOUSENJ9 or HOUSENJ09...)."""
    first = kalshi_event(spec)
    if spec.kind != "camara":
        return [first]
    yy = str(spec.year)[-2:]
    d = spec.district
    names = [f"HOUSE{spec.state}AL"] if d == "AL" else [f"HOUSE{spec.state}{int(d)}", f"HOUSE{spec.state}{d}"]
    return [first] + [(n, f"{n}-{yy}") for n in dict.fromkeys(names)]


# --------------------------------------------------------------------------------- rules


def _poly_meeting_day(rules: str) -> tuple[int, int, int] | None:
    """(year, month, last day) of 'meeting scheduled for December 9 - 10, 2025' in Polymarket rules."""
    m = re.search(r"meeting scheduled for ([A-Za-z]+) (\d{1,2})(?:\s*-\s*(?:([A-Za-z]+) )?(\d{1,2}))?,? (\d{4})", rules)
    if not m:
        return None
    month = (m.group(3) or m.group(1)).lower()
    if month not in MONTHS:
        return None
    return int(m.group(5)), MONTHS.index(month) + 1, int(m.group(4) or m.group(2))


def _kalshi_day(rules: str) -> tuple[int, int, int] | None:
    m = re.search(r"on ([A-Za-z]+) (\d{1,2}), (\d{4})", rules)
    if not m or m.group(1).lower() not in MONTHS:
        return None
    return int(m.group(3)), MONTHS.index(m.group(1).lower()) + 1, int(m.group(2))


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _names_district(krules: str, state: str, district: str) -> bool:
    """Kalshi House rules say either 'CA-37' or 'the 8th District of Wisconsin' / 'at-large'."""
    num = "al" if district == "AL" else f"0?{int(district)}"
    if re.search(rf"\b{state.lower()}-{num}\b", krules):
        return True
    if _ascii(CODES[state]) not in krules:
        return False
    if district == "AL":
        return "at-large" in krules or "at large" in krules
    return f"{_ordinal(int(district))} district" in krules


def _party_leg(markets: Iterable[Mapping], party: str) -> Mapping | None:
    word = "democratic" if party == "D" else "republican"
    for k in markets:
        rules = str(k.get("rules_primary") or "").lower()
        if str(k["ticker"]).endswith(f"-{party}") and word in rules:
            return k
    return None


def match_one(cid: str, question: str, spec: Spec, kalshi: list[Mapping], poly_rules: str,
              poly_end: pd.Timestamp, target: tuple[str, str] | None = None) -> Pair | Rejected:
    """Pair one Polymarket market with the Kalshi legs of its event (`target`, default the
    first candidate), or say why not."""
    series, event = target or kalshi_event(spec)
    ev = [k for k in kalshi if k.get("event_ticker") == event]
    if not ev:
        return Rejected(cid, question, spec.kind, f"Kalshi no tiene el evento {event}")
    rules_l = _ascii(poly_rules)
    if spec.kind == "fed":
        legs = {}
        for k in ev:
            code = FED_LABELS.get(str(k.get("yes_sub_title", "")).strip().lower())
            if code:
                legs[code] = k
        if any(c not in legs for c in spec.legs):
            return Rejected(cid, question, spec.kind, f"faltan resultados de Kalshi {spec.legs} en {event}")
        pday, kday = _poly_meeting_day(poly_rules), _kalshi_day(str(legs[spec.legs[0]].get("rules_primary", "")))
        if pday is None or kday is None:
            return Rejected(cid, question, spec.kind, "no se pudo leer la fecha de la reunión en las reglas")
        if pday != kday:
            return Rejected(cid, question, spec.kind, f"fecha distinta: Polymarket {pday}, Kalshi {kday}")
        if "upper bound" not in rules_l:
            return Rejected(cid, question, spec.kind, "Polymarket no mide el techo del rango objetivo")
        chosen = [legs[c] for c in spec.legs]
    elif spec.kind in ("control", "senado", "gobernador", "camara"):
        leg = _party_leg(ev, spec.legs[0])
        if leg is None:
            return Rejected(cid, question, spec.kind, f"Kalshi no tiene la pata del partido {spec.legs[0]} en {event}")
        krules = _ascii(str(leg.get("rules_primary", "")))
        if spec.kind == "control":
            word = "house" if spec.state == "H" else "senate"
            if f"control of the {word} in {spec.year}" not in krules.replace("u.s. ", "") or word not in rules_l:
                return Rejected(cid, question, spec.kind, "la cámara o el ciclo no coinciden en las reglas")
        else:
            if spec.kind == "camara" and not _names_district(krules, spec.state, spec.district):
                where = f"{spec.state}-{spec.district}"
                return Rejected(cid, question, spec.kind, f"las reglas de Kalshi no nombran {where}")
            if spec.kind != "camara" and _ascii(CODES[spec.state]) not in krules:
                return Rejected(cid, question, spec.kind, f"las reglas de Kalshi no nombran {CODES[spec.state]}")
            if spec.kind == "senado" and "special" in rules_l and "special" not in krules:
                return Rejected(cid, question, spec.kind, "Polymarket es la elección especial y Kalshi no")
            if spec.kind == "senado" and "special" in krules and "special" not in rules_l:
                return Rejected(cid, question, spec.kind, "Kalshi es la elección especial y Polymarket no")
            if poly_rules and str(spec.year) not in rules_l:
                return Rejected(cid, question, spec.kind, "las reglas de Polymarket no nombran el año")
        chosen = [leg]
    elif spec.kind == "candidato":
        target = norm_name(spec.name)
        hits = [k for k in ev if norm_name(str(k.get("yes_sub_title", ""))) == target]
        if len(hits) != 1:
            return Rejected(cid, question, spec.kind, f"ninguna pata de {event} lleva el nombre {spec.name}")
        chosen = hits
    else:  # pragma: no cover - parse_question makes no other kind
        return Rejected(cid, question, spec.kind, "tipo desconocido")
    close = max(pd.Timestamp(k["close_time"]) for k in chosen)
    # Only the Fed has a deadline to compare: the meeting. For elections the event ticker and the
    # rules fix the cycle, and Kalshi's close_time is rewritten when a race is called (later for
    # close races) or delisted, so comparing it would select pairs on what happened after t.
    if spec.kind == "fed" and abs(close - poly_end) > pd.Timedelta(days=1):
        return Rejected(cid, question, spec.kind, f"plazo distinto: Kalshi cierra {close:%Y-%m-%d %H:%M}, "
                                                    f"Polymarket termina {poly_end:%Y-%m-%d %H:%M}")
    tickers = tuple(str(k["ticker"]) for k in chosen)
    note = " + ".join(f"{k['ticker']} ({k.get('yes_sub_title', '')})" for k in chosen)
    return Pair(cid, spec.kind, spec.event, tickers, series, close.isoformat(), note)
