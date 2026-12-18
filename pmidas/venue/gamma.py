"""Gamma API reads (markets and events metadata), returned as pmidas types.

Endpoint: GET /markets/keyset (docs/polymarket-api/gamma-openapi.yaml). Keyset pagination: each
page carries `next_cursor`, sent back as `after_cursor`; `offset` is rejected. Pages hold at most
100 markets and include the nested events (with their series). Tags only with include_tag=true.

Quirks checked live on 2026-12-11:
- `order` takes the JSON field names (`volumeNum`, `endDate`), not the snake_case the spec shows.
- `closed` defaults to false (open markets only); `closed=any` needs an identifier filter.
- About 80,000 markets are open at once (mostly sports props), ~8 KB each with tags: listing the
  whole open universe takes minutes, so callers should filter (liquidity, volume, dates).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Iterator, Sequence

from pmidas.models import EventInfo, Market
from pmidas.venue.http import GAMMA_URL, HttpClient
from pmidas.venue.parse import events_of, parse_market

PAGE_LIMIT = 100  # documented maximum for /markets/keyset
IDS_PER_REQUEST = 50  # identifier filters accept up to 100 values; stay well under URL limits


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(x: float | None) -> str | None:
    return None if x is None else f"{x:g}"


@dataclass(frozen=True, slots=True)
class MarketFilter:
    """Server-side filters for /markets/keyset. None = not sent."""

    closed: bool | None = False  # True: closed only; False: open only
    end_date_min: datetime | None = None
    end_date_max: datetime | None = None
    volume_min: float | None = None
    liquidity_min: float | None = None
    include_tag: bool = True
    order: str | None = None  # JSON field name, e.g. "volumeNum"
    ascending: bool | None = None

    def params(self) -> dict[str, Any]:
        p: dict[str, Any] = {
            "closed": None if self.closed is None else str(self.closed).lower(),
            "end_date_min": _iso(self.end_date_min),
            "end_date_max": _iso(self.end_date_max),
            "volume_num_min": _num(self.volume_min),
            "liquidity_num_min": _num(self.liquidity_min),
            "include_tag": "true" if self.include_tag else None,
            "order": self.order,
        }
        if self.order and self.ascending is not None:
            p["ascending"] = str(self.ascending).lower()
        return p


@dataclass(frozen=True, slots=True)
class MarketPage:
    """One keyset page: its markets, the events they belong to, and the cursor to continue."""

    markets: tuple[Market, ...]
    events: tuple[EventInfo, ...]
    next_cursor: str | None


class GammaClient:
    def __init__(self, http: HttpClient, base_url: str = GAMMA_URL) -> None:
        self._http = http
        self._base = base_url.rstrip("/")

    def _parse_page(self, body: Any) -> MarketPage:
        raws = (body or {}).get("markets") or []
        markets: list[Market] = []
        events: dict[str, EventInfo] = {}
        for raw in raws:
            m = parse_market(raw)
            if not m.condition_id or not m.outcomes:
                continue  # not deployed yet: no condition or no token ids
            markets.append(m)
            for ev in events_of(raw, m):
                events.setdefault(ev.event_id, ev)
        return MarketPage(tuple(markets), tuple(events.values()), (body or {}).get("next_cursor") or None)

    def markets_page(self, flt: MarketFilter, cursor: str | None = None, limit: int = PAGE_LIMIT) -> MarketPage:
        params = flt.params()
        params["limit"] = min(limit, PAGE_LIMIT)
        params["after_cursor"] = cursor
        return self._parse_page(self._http.get_json(f"{self._base}/markets/keyset", params))

    def iter_market_pages(
        self, flt: MarketFilter, cursor: str | None = None, limit: int = PAGE_LIMIT
    ) -> Iterator[MarketPage]:
        """Walk every page from `cursor` (None = start). Persist `page.next_cursor` to resume."""
        while True:
            page = self.markets_page(flt, cursor, limit)
            yield page
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    def markets_by_condition(self, condition_ids: Sequence[str], include_tag: bool = True) -> list[Market]:
        """Markets by condition id, open or closed (closed=any)."""
        out: list[Market] = []
        ids = list(dict.fromkeys(c for c in condition_ids if c))
        for i in range(0, len(ids), IDS_PER_REQUEST):
            chunk = ids[i : i + IDS_PER_REQUEST]
            params: dict[str, Any] = {
                "condition_ids": chunk,
                "closed": "any",
                "limit": PAGE_LIMIT,
                "include_tag": "true" if include_tag else None,
            }
            cursor = None
            while True:
                params["after_cursor"] = cursor
                page = self._parse_page(self._http.get_json(f"{self._base}/markets/keyset", params))
                out.extend(page.markets)
                cursor = page.next_cursor
                if not cursor:
                    break
        return out
