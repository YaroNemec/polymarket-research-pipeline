"""Crypto price-threshold markets as structured specs: coin, kind, strikes, resolution window.

What the rules say (read from Gamma event descriptions, December 2026; fixtures in
tests/fixtures/oracles/cripto/):

- "Will the price of Bitcoin be above $X on <date>?" (and "greater than" / "less than" /
  "between $A and $B", the range buckets): the Binance 1-minute candle of COIN/USDT closing at
  12:00 ET on that date, its "Close". A value exactly on a bracket edge goes to the higher
  bracket. The scheduled end_time is that noon, in UTC.
- "Will Bitcoin reach $X on <date>?" / "dip to $X": any Binance 1-minute candle between
  00:00 and 23:59 ET of that date with High >= X (reach) or Low <= X (dip). Resolves Yes at
  once when touched. Weekly ("<Month D>-<D>") and monthly ("in <Month>") sets: the same over
  the date range, from 00:00 ET of the first day to 23:59 ET of the last. "by <date>" and
  "before <year>": from the market's creation (earlier prices do not count). Strikes added to
  a weekly or monthly set after it began say the same ("from the creation of this market"),
  and the payouts show it held even where the text did not say it: a window opens at the
  later of the period start and the market's creation.
- Hyperliquid resolves on Binance futures HYPEUSDT; every other coin on Binance spot. Sui's
  markets resolve on Bybit, so Sui is not covered.

Windows are computed from the scheduled end_time in New York wall-clock time, so daylight
saving changes are handled; questions whose date does not match their end_time are skipped.
"Up or Down" markets and anything that is not one of these shapes are not specs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import pandas as pd

__all__ = ["COINS", "Coin", "ET", "Spec", "kind_family", "parse_question", "parse_strike", "rule_terms", "spec_for"]

ET = "America/New_York"

Kind = Literal["above", "below", "range", "touch_up", "touch_down"]
Window = Literal["instant", "day", "week", "month", "since_creation"]


@dataclass(frozen=True, slots=True)
class Coin:
    code: str  # BTC, ETH...
    symbol: str  # Binance pair the rules name
    venue: Literal["spot", "futures"]
    dvol: str | None  # Deribit DVOL currency, when there is one


COINS: dict[str, Coin] = {c.code: c for c in (
    Coin("BTC", "BTCUSDT", "spot", "BTC"),
    Coin("ETH", "ETHUSDT", "spot", "ETH"),
    Coin("SOL", "SOLUSDT", "spot", None),
    Coin("XRP", "XRPUSDT", "spot", None),
    Coin("DOGE", "DOGEUSDT", "spot", None),
    Coin("BNB", "BNBUSDT", "spot", None),
    Coin("HYPE", "HYPEUSDT", "futures", None),
    Coin("LINK", "LINKUSDT", "spot", None),
    Coin("ZEC", "ZECUSDT", "spot", None),
    Coin("AVAX", "AVAXUSDT", "spot", None),
)}  # Sui is left out: its markets resolve on Bybit, not Binance

_ALIASES = {
    "bitcoin": "BTC", "btc": "BTC", "ethereum": "ETH", "eth": "ETH", "solana": "SOL", "sol": "SOL",
    "xrp": "XRP", "dogecoin": "DOGE", "doge": "DOGE", "bnb": "BNB", "hyperliquid": "HYPE", "hype": "HYPE",
    "chainlink": "LINK", "link": "LINK", "zcash": "ZEC", "zec": "ZEC", "avax": "AVAX", "avalanche": "AVAX",
}

_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")
_MONTH_RE = "|".join(m.capitalize() for m in _MONTHS)
_PRICE = r"\$\s?(?P<{name}>[0-9][0-9,]*(?:\.[0-9]+)?\s?[kKmM]?)"

_FIXED = re.compile(
    r"^Will the price of (?P<coin>[A-Za-z ]+?) be (?:(?P<rel>above|greater than|less than) "
    + _PRICE.format(name="k") + r"|between " + _PRICE.format(name="a") + r" and " + _PRICE.format(name="b")
    + r") on (?P<month>" + _MONTH_RE + r") (?P<day>[0-9]{1,2})(?:, (?P<year>20[0-9]{2}))?\?$"
)
_TOUCH = re.compile(
    r"^Will (?P<coin>[A-Za-z ]+?) (?P<verb>reach|hit|dip to|dip below) " + _PRICE.format(name="k")
    + r" (?P<when>.+?)\?$"
)
_DAY = re.compile(r"^on (?P<month>" + _MONTH_RE + r") (?P<day>[0-9]{1,2})(?:, 20[0-9]{2})?$")
_WEEK = re.compile(r"^(?P<month>" + _MONTH_RE + r") (?P<day>[0-9]{1,2})-(?:(?:" + _MONTH_RE + r") )?[0-9]{1,2}(?:, 20[0-9]{2})?$")
_MONTH = re.compile(r"^in (?P<month>" + _MONTH_RE + r")(?: 20[0-9]{2})?$")
_BY = re.compile(r"^(?:by (?:" + _MONTH_RE + r") [0-9]{1,2}(?:, 20[0-9]{2})?|before 20[0-9]{2}|in 20[0-9]{2})$")


@dataclass(frozen=True, slots=True)
class Spec:
    """One market, structured. `lo`/`hi`: the strike(s); NaN where the kind has none."""

    coin: str
    kind: Kind
    lo: float
    hi: float
    window: Window
    month: int | None = None  # month named in the question (for the date check)
    day: int | None = None
    verb: str = ""

    @property
    def strike(self) -> float:
        return self.hi if self.kind == "below" else self.lo


def parse_strike(text: str) -> float:
    """"$62,000" -> 62000, "$150k" -> 150000, "$1m" -> 1e6, "$0.15" -> 0.15."""
    t = text.replace("$", "").replace(",", "").replace(" ", "").lower()
    mult = 1.0
    if t.endswith("k"):
        mult, t = 1e3, t[:-1]
    elif t.endswith("m"):
        mult, t = 1e6, t[:-1]
    return float(t) * mult


def _coin(text: str) -> str | None:
    return _ALIASES.get(text.strip().lower())


def parse_question(question: str) -> Spec | None:
    """The spec a question describes, or None when it is not a supported crypto threshold."""
    q = (question or "").strip()
    if not q or "up or down" in q.lower():
        return None
    nan = float("nan")
    m = _FIXED.match(q)
    if m:
        coin = _coin(m["coin"])
        if coin is None:
            return None
        month, day = _MONTHS.index(m["month"].lower()) + 1, int(m["day"])
        if m["rel"] in ("above", "greater than"):
            return Spec(coin, "above", parse_strike(m["k"]), nan, "instant", month, day, m["rel"])
        if m["rel"] == "less than":
            return Spec(coin, "below", nan, parse_strike(m["k"]), "instant", month, day, m["rel"])
        lo, hi = parse_strike(m["a"]), parse_strike(m["b"])
        return Spec(coin, "range", lo, hi, "instant", month, day, "between") if hi > lo else None
    m = _TOUCH.match(q)
    if not m:
        return None
    coin = _coin(m["coin"])
    if coin is None:
        return None
    when = m["when"].strip()
    verb = m["verb"]
    kind: Kind = "touch_down" if verb.startswith("dip") else "touch_up"
    k = parse_strike(m["k"])
    if (w := _DAY.match(when)) is not None:
        return Spec(coin, kind, k, nan, "day", _MONTHS.index(w["month"].lower()) + 1, int(w["day"]), verb)
    if (w := _WEEK.match(when)) is not None:
        return Spec(coin, kind, k, nan, "week", _MONTHS.index(w["month"].lower()) + 1, int(w["day"]), verb)
    if (w := _MONTH.match(when)) is not None:
        return Spec(coin, kind, k, nan, "month", _MONTHS.index(w["month"].lower()) + 1, None, verb)
    if _BY.match(when):
        return Spec(coin, kind, k, nan, "since_creation", None, None, verb)
    return None


def window_start(spec: Spec, end_time: datetime, start_time: datetime | None) -> pd.Timestamp | None:
    """When the resolution window opens (UTC), or None if the question's date does not match
    the scheduled end. For fixed-time kinds this is the resolution instant itself."""
    end = pd.Timestamp(end_time)
    end = end.tz_localize("UTC") if end.tzinfo is None else end.tz_convert("UTC")
    end_et = end.tz_convert(ET)
    if spec.window == "instant":
        ok = end_et.hour == 12 and end_et.minute == 0 and (end_et.month, end_et.day) == (spec.month, spec.day)
        return end if ok else None
    if spec.window == "since_creation":
        if start_time is None or pd.isna(start_time):
            return None
        s = pd.Timestamp(start_time)
        return s.tz_localize("UTC") if s.tzinfo is None else s.tz_convert("UTC")
    if end_et.hour != 0 or end_et.minute != 0:
        return None
    if spec.window == "day":
        first = (end_et - pd.DateOffset(days=1)).normalize()
        ok = (first.month, first.day) == (spec.month, spec.day)
    elif spec.window == "week":
        first = (end_et - pd.DateOffset(days=7)).normalize()
        ok = (first.month, first.day) == (spec.month, spec.day)
    else:
        first = (end_et - pd.DateOffset(days=1)).normalize().replace(day=1)
        ok = first.month == spec.month
    if not ok:
        return None
    first = first.tz_convert("UTC")
    # Strikes added to a set after its period began count only from their own creation ("Price
    # action before this market's creation will not be considered"); payouts follow that rule.
    if start_time is not None and not pd.isna(start_time):
        s = pd.Timestamp(start_time)
        s = s.tz_localize("UTC") if s.tzinfo is None else s.tz_convert("UTC")
        if s < end:
            first = max(first, s)
    return first


def spec_for(question: str, end_time: datetime, start_time: datetime | None = None) -> tuple[Spec, pd.Timestamp] | None:
    """(spec, window start) for a market, or None when it is not covered or not consistent."""
    spec = parse_question(question)
    if spec is None:
        return None
    start = window_start(spec, end_time, start_time)
    return (spec, start) if start is not None else None


_RULE_PAIR = re.compile(r"\b([A-Z0-9]{2,10})/?(USDT)\b")
_EXPLICIT_START = re.compile(r"between \w+ \d{1,2}, 20\d\d, \d{1,2}:\d{2}")


def rule_terms(description: str) -> dict[str, object]:
    """What a market's rules text says, as far as the oracle cares: the exchange, the pair, the
    candle field (Close for fixed-time markets, High or Low for touch markets, "High/Low" when
    one text covers a whole set) and whether the instant is noon ET. Used to check the
    question parser against the real rules."""
    text = (description or "").replace("“", '"').replace("”", '"').replace("�", '"')
    pair = _RULE_PAIR.search(text)
    field = None
    if re.search(r'"?High"? or "?Low"? price', text):
        field = "High/Low"
    for name in ("Close", "High", "Low"):
        if field is None and (re.search(rf'final "?{name}"? price', text) or f'"{name}" price' in text
                              or f"{name} prices" in text):
            field = name
    low = text.lower().replace("1-minute", "1 minute")
    return {
        "binance": "binance 1 minute" in low or ("binance" in low and "1 minute" in low and "bybit" not in low),
        "pair": f"{pair.group(1)}{pair.group(2)}" if pair else None,
        "field": field,
        "noon_et": bool(re.search(r"12:00 in the ET timezone \(noon\)", text)),
        "ties_up": "resolve to the higher range bracket" in text,
        "since_creation": "creation of this market" in text or bool(_EXPLICIT_START.search(text)),
    }


def kind_family(kind: str, verb: str = "") -> str:
    """Reporting group by event type: "above" (the multi-strike "above $X" sets), "range" (the
    exclusive buckets, edge buckets "less than" / "greater than" included) and "touch"."""
    if kind.startswith("touch"):
        return "touch"
    return "above" if verb == "above" else "range"
