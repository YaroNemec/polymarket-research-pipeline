"""Raw Gamma / CLOB payloads -> pmidas.models types. Pure functions, no I/O.

Everything that knows the shape of Polymarket's JSON lives here or in data_api.py, so an API
change is fixed in one place. Parsers are tolerant: unknown fields are ignored and a missing
optional field becomes None, never an exception.

Facts this module relies on (docs/polymarket-api/pages/market-data__market-details.md and
migrate__polymarket-v2__api-integrations.md, checked against live data on 2026-12-11):
- `outcomes`, `outcomePrices` and `clobTokenIds` are JSON-encoded strings; `positionIds` is a list.
- The trading id is chosen by `version`: `positionIds` for "v2", `clobTokenIds` for "v1",
  even when both are present.
- A resolved market shows its payout in `outcomePrices` ("1"/"0", or "0.5"/"0.5" on a split).
- Fees: `feesEnabled` + `feeSchedule {rate, exponent, takerOnly, rebateRate}`; fee per fill is
  shares * rate * p * (1 - p). `feeType` names the fee table, which tells the category.
- CLOB books list bids ascending and asks descending (best price LAST); we re-sort.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime
from typing import Any, Iterable, Mapping, Sequence

from pmidas.models import BookLevel, EventInfo, FeeSchedule, Market, OrderBook, Outcome

log = logging.getLogger(__name__)

# feeType prefix -> category. `zero_fees` is not a category (GPU-compute and other fee-free
# markets use it), so those fall back to tags.
_FEE_TYPE_CATEGORY: tuple[tuple[str, str], ...] = (
    ("politics", "politics"),
    ("sports", "sports"),
    ("crypto", "crypto"),
    ("tech", "tech"),
    ("finance", "finance"),
    ("economics", "economics"),
    ("culture", "culture"),
    ("weather", "weather"),
    ("mentions", "mentions"),
    ("general", "other"),
)

# Tag slug -> category, first match wins. Used when a market has no feeType (fee-free and older
# markets). Category names follow the Data API leaderboard (`?category=`) plus geopolitics/other.
_TAG_CATEGORY: tuple[tuple[str, str], ...] = (
    ("esports", "esports"),
    ("mentions", "mentions"),
    ("weather", "weather"),
    ("sports", "sports"),
    ("crypto", "crypto"),
    ("crypto-prices", "crypto"),
    ("bitcoin", "crypto"),
    ("ethereum", "crypto"),
    ("geopolitics", "geopolitics"),
    ("politics", "politics"),
    ("elections", "politics"),
    ("economy", "economics"),
    ("economics", "economics"),
    ("fed", "economics"),
    ("finance", "finance"),
    ("business", "finance"),
    ("stocks", "finance"),
    ("commodities", "finance"),
    ("tech", "tech"),
    ("ai", "tech"),
    ("science", "tech"),
    ("pop-culture", "culture"),
    ("culture", "culture"),
    ("movies", "culture"),
    ("music", "culture"),
    ("celebrities", "culture"),
)

# Taker rates by category (docs/polymarket-api/pages/trading__fees.md), used only when a market
# says fees are enabled but does not carry its feeSchedule.
CATEGORY_TAKER_RATES: Mapping[str, float] = {
    "sports": 0.05, "esports": 0.05, "finance": 0.05, "tech": 0.05, "other": 0.05,
    "crypto": 0.01, "politics": 0.01, "economics": 0.01, "culture": 0.01, "weather": 0.01,
    "mentions": 0.01, "geopolitics": 0.0,
}


# ------------------------------------------------------------------------------------ helpers


def json_list(value: Any) -> list[Any]:
    """Gamma encodes some arrays as JSON text; accept both forms. Bad input -> []."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        if not value.strip():
            return []
        try:
            out = json.loads(value)
        except ValueError:
            return [v.strip() for v in value.split(",") if v.strip()]
        return list(out) if isinstance(out, list) else []
    return []


def to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_dt(value: Any) -> datetime | None:
    """Parse the several timestamp spellings the APIs use into aware UTC datetimes.

    Seen: "2024-09-24T17:04:06.478Z", "2025-04-19 05:45:53+00", "2026-12-09 13:19:30.46549+00",
    "2025-06-23" (date only), epoch seconds or milliseconds (int or numeric string).
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        n = float(value)
        if n > 1e11:  # milliseconds
            n /= 1000.0
        return datetime.fromtimestamp(n, UTC)
    s = str(value).strip().replace(" ", "T", 1)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if len(s) >= 3 and s[-3] in "+-" and s[-2:].isdigit() and "T" in s:  # "+00" -> "+00:00"
        s += ":00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            d = date.fromisoformat(s[:10])
        except ValueError:
            log.debug("Fecha no reconocida: %r", value)
            return None
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _bool(value: Any, default: bool = False) -> bool:
    return default if value is None else bool(value)


def _str(value: Any) -> str | None:
    return None if value is None or value == "" else str(value)


# ------------------------------------------------------------------------------- categories


def tag_slugs(raw: Mapping[str, Any]) -> tuple[str, ...]:
    out: list[str] = []
    for t in raw.get("tags") or ():
        slug = t.get("slug") if isinstance(t, Mapping) else t
        if slug and slug not in out:
            out.append(str(slug))
    return tuple(out)


def category_of(fee_type: str | None, tags: Sequence[str]) -> str | None:
    """Market category: the fee table name first (Polymarket's own classification), else tags."""
    tagset = {t.lower() for t in tags}
    if fee_type:
        ft = fee_type.lower()
        for prefix, cat in _FEE_TYPE_CATEGORY:
            if ft.startswith(prefix):
                if cat == "sports" and "esports" in tagset:
                    return "esports"
                return cat
    for slug, cat in _TAG_CATEGORY:
        if slug in tagset:
            return cat
    return "other" if tagset else None


def fee_schedule(raw: Mapping[str, Any], category: str | None) -> FeeSchedule:
    if raw.get("feesEnabled") is False:
        return FeeSchedule()
    fs = raw.get("feeSchedule") or {}
    rate = to_float(fs.get("rate"))
    if rate is None:
        if not raw.get("feesEnabled"):
            return FeeSchedule()  # older markets: no fee fields at all, and no fees were charged
        rate = CATEGORY_TAKER_RATES.get(category or "other", 0.05)
    exponent = to_float(fs.get("exponent"))
    if exponent is None:
        exponent = 1.0  # older crypto markets publish 2: 0.25 * (p * (1 - p)) ** 2
    taker_only = fs.get("takerOnly") is not False
    return FeeSchedule(taker_rate=rate, maker_rate=0.0 if taker_only else rate, exponent=exponent)


def fee_params(raw: Mapping[str, Any]) -> tuple[str | None, float | None, float | None]:
    """The market's raw fee type, rate and exponent, as published (for research tables)."""
    fs = raw.get("feeSchedule") or {}
    return _str(raw.get("feeType")), to_float(fs.get("rate")), to_float(fs.get("exponent"))


# ------------------------------------------------------------------------------------ markets


def token_ids(raw: Mapping[str, Any]) -> list[str]:
    """Trading ids by protocol version (V2: positionIds, V1: clobTokenIds), as decimal strings."""
    v2 = json_list(raw.get("positionIds"))
    v1 = json_list(raw.get("clobTokenIds"))
    first, second = (v2, v1) if raw.get("version") == "v2" else (v1, v2)
    return [str(t) for t in (first or second)]


def _series(raw: Mapping[str, Any]) -> tuple[str | None, str | None]:
    for ev in raw.get("events") or ():
        for s in ev.get("series") or ():
            slug = _str(s.get("slug"))
            if slug:
                return slug, _str(s.get("recurrence"))
        if ev.get("seriesSlug"):
            return str(ev["seriesSlug"]), None
    return None, None


def _resolution(raw: Mapping[str, Any], prices: list[float | None], n: int) -> list[tuple[bool | None, float | None]]:
    """(winner, payout) per outcome. Unresolved -> (None, None) everywhere."""
    status = raw.get("resolutionStatus") if raw.get("version") == "v2" else raw.get("umaResolutionStatus")
    if not raw.get("closed") or len(prices) != n or any(p is None for p in prices):
        return [(None, None)] * n
    ps = [float(p) for p in prices if p is not None]
    if status in ("proposed", "disputed", "challenged", "reproposed", "active", "inactive"):
        return [(None, None)] * n
    if all(p in (0.0, 1.0) for p in ps) and sum(ps) == 1.0:
        return [(p == 1.0, None) for p in ps]
    # A split or "last fair market price" resolution pays fractions: only trust them when the
    # status says resolved (a closed, unresolved market also shows its last prices here).
    if status == "resolved" and abs(sum(ps) - 1.0) < 1e-6:
        return [(p >= 1.0 - 1e-9, p) for p in ps]
    return [(None, None)] * n


def parse_market(raw: Mapping[str, Any]) -> Market:
    labels = [str(x) for x in json_list(raw.get("outcomes"))]
    ids = token_ids(raw)
    prices = [to_float(p) for p in json_list(raw.get("outcomePrices"))]
    n = min(len(labels), len(ids)) if labels else len(ids)
    labels = labels[:n] if labels else [f"#{i}" for i in range(n)]
    ids = ids[:n]
    if len(prices) != n:
        prices = [None] * n
    res = _resolution(raw, prices, n)
    outcomes = tuple(
        Outcome(token_id=ids[i], label=labels[i], price=prices[i], winner=res[i][0], payout=res[i][1])
        for i in range(n)
    )
    tags = tag_slugs(raw)
    events = raw.get("events") or ()
    ev = events[0] if events else {}
    if not tags and ev:
        tags = tag_slugs(ev)
    category = category_of(_str(raw.get("feeType")), tags)
    series_slug, recurrence = _series(raw)
    volume = to_float(raw.get("volumeNum"))
    if volume is None:
        volume = to_float(raw.get("volume")) or 0.0
    liquidity = to_float(raw.get("liquidityNum"))
    if liquidity is None:
        liquidity = to_float(raw.get("liquidity"))
    version = raw.get("version")
    fee_type, fee_rate, fee_exp = fee_params(raw)
    return Market(
        condition_id=str(raw.get("conditionId") or ""),
        question=str(raw.get("question") or ""),
        slug=str(raw.get("slug") or ""),
        outcomes=outcomes,
        event_id=_str(ev.get("id")) if ev else None,
        event_slug=_str(ev.get("slug")) if ev else None,
        category=category,
        tags=tags,
        end_time=parse_dt(raw.get("endDate")) or parse_dt(raw.get("endDateIso")),
        closed_time=parse_dt(raw.get("closedTime")),
        active=_bool(raw.get("active"), True),
        closed=_bool(raw.get("closed")),
        accepting_orders=_bool(raw.get("acceptingOrders")),
        neg_risk=_bool(raw.get("negRisk")),
        protocol_version=2 if version == "v2" else 1,
        tick_size=to_float(raw.get("orderPriceMinTickSize")) or 0.01,
        min_order_size=to_float(raw.get("orderMinSize")) or 5.0,
        fees=fee_schedule(raw, category),
        volume_usd=volume,
        liquidity_usd=liquidity,
        raw=raw,
        market_id=_str(raw.get("id")),
        start_time=parse_dt(raw.get("startDate")) or parse_dt(raw.get("startDateIso")),
        game_start_time=parse_dt(raw.get("gameStartTime")),
        neg_risk_id=_str(raw.get("negRiskMarketID")),
        series_slug=series_slug,
        recurrence=recurrence,
        resolution_status=_str(raw.get("resolutionStatus") if version == "v2" else raw.get("umaResolutionStatus")),
        fee_type=fee_type,
        fee_rate=fee_rate,
        fee_exponent=fee_exp,
    )


def parse_event(raw: Mapping[str, Any], category: str | None = None, tags: Sequence[str] = ()) -> EventInfo:
    """Event nested in a market payload (or from /events). `category`/`tags` come from its market
    when the nested event carries none."""
    series = raw.get("series") or ()
    s0 = series[0] if series else {}
    own_tags = tag_slugs(raw)
    return EventInfo(
        event_id=str(raw.get("id") or ""),
        slug=str(raw.get("slug") or ""),
        title=str(raw.get("title") or ""),
        category=category if category else (category_of(None, own_tags) if own_tags else None),
        tags=own_tags or tuple(tags),
        neg_risk=_bool(raw.get("negRisk")) or _bool(raw.get("enableNegRisk")),
        neg_risk_augmented=_bool(raw.get("negRiskAugmented")),
        series_slug=_str(s0.get("slug")) or _str(raw.get("seriesSlug")),
        recurrence=_str(s0.get("recurrence")),
        start_time=parse_dt(raw.get("startDate")),
        end_time=parse_dt(raw.get("endDate")),
        closed_time=parse_dt(raw.get("closedTime")),
        closed=_bool(raw.get("closed")),
        volume_usd=to_float(raw.get("volume")) or 0.0,
    )


def events_of(raw_market: Mapping[str, Any], market: Market) -> list[EventInfo]:
    return [parse_event(e, market.category, market.tags) for e in raw_market.get("events") or ()]


# --------------------------------------------------------------------------------------- books


def _levels(rows: Iterable[Mapping[str, Any]], descending: bool) -> tuple[BookLevel, ...]:
    out = []
    for r in rows or ():
        p, s = to_float(r.get("price")), to_float(r.get("size"))
        if p is not None and s is not None and s > 0:
            out.append(BookLevel(price=p, size=s))
    out.sort(key=lambda lvl: lvl.price, reverse=descending)
    return tuple(out)


def parse_book(raw: Mapping[str, Any]) -> OrderBook:
    return OrderBook(
        token_id=str(raw.get("asset_id") or ""),
        bids=_levels(raw.get("bids") or (), descending=True),
        asks=_levels(raw.get("asks") or (), descending=False),
        timestamp=parse_dt(raw.get("timestamp")) or datetime.now(UTC),
        tick_size=to_float(raw.get("tick_size")) or 0.01,
        min_order_size=to_float(raw.get("min_order_size")) or 5.0,
    )
