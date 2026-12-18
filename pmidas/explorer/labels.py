"""Labels for markets that come in floods: recurring series such as crypto up/down every 5 minutes.

Why: in Dec 2026 a single day closes ~1,300 up/down markets with more than $1k of volume. Left
in, they dominate every count, calibration curve and win rate, although they are one repeated
bet. The store keeps them, labelled in `markets.recurring_kind`; lenses leave them out of the
main count unless they ask for them.

Labels (None = not recurring):
- updown_<interval>  "Up or Down" price markets (crypto, equities, commodities): 5m, 15m, 1h,
                     4h, 1d... The interval comes from the slug (btc-updown-5m-...), the series
                     cadence, or the time range in the question.
- intraday_<cadence> other series that repeat more than once a day.
- daily              non-sports series that repeat every day (weather highs, price ladders,
                     post counts). Daily sports series are NOT labelled: games are separate events.
"""

from __future__ import annotations

import re

from pmidas.models import Market

_UPDOWN_SLUG = re.compile(r"(?:^|-)updown-(\d+[mhdw])(?:-|$)")
_RANGE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*-\s*(\d{1,2})(?::(\d{2}))?\s*([ap]m)")
_SINGLE_HOUR = re.compile(r"\b\d{1,2}(?::\d{2})?\s*[ap]m\s+et\b")
_CADENCE = {
    "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
    "hourly": "1h", "1h": "1h", "4h": "4h",
}


def _minutes(h: str, m: str | None, ampm: str) -> int:
    hour = int(h) % 12 + (12 if ampm == "pm" else 0)
    return hour * 60 + int(m or 0)


def _interval_from_question(q: str) -> str | None:
    r = _RANGE.search(q)
    if r:
        a = _minutes(r.group(1), r.group(2), r.group(3))
        b = _minutes(r.group(4), r.group(5), r.group(6))
        span = (b - a) % (24 * 60)
        if span:
            return f"{span // 60}h" if span % 60 == 0 else f"{span}m"
    if _SINGLE_HOUR.search(q):
        return "1h"
    return None


def recurring_kind(m: Market) -> str | None:
    slug = m.slug.lower()
    q = m.question.lower()
    cadence = (m.recurrence or "").lower()
    hit = _UPDOWN_SLUG.search(slug)
    if hit:
        return f"updown_{hit.group(1)}"
    if "up or down" in q or "up-or-down" in slug:
        interval = _CADENCE.get(cadence) or _interval_from_question(q)
        if interval is None:
            interval = {"daily": "1d", "weekly": "1w", "monthly": "1mo"}.get(cadence, "1d")
        return f"updown_{interval}"
    if cadence in _CADENCE:
        return f"intraday_{_CADENCE[cadence]}"
    if cadence == "daily" and m.category not in ("sports", "esports"):
        return "daily"
    return None
