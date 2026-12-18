"""Data API v2 reads (https://data-api.polymarket.com/v2), returned as pmidas types.

Contract shared by every route (docs/polymarket-api/data-api-v2-openapi.json, `info`):
- Every response is `{data, pagination?}`; a miss is `data: null` or `[]`, never an error.
- Pagination is cursor-only: follow `pagination.next_cursor` until null. Cursors are signed and
  bind their query (boards, positions), so a stored cursor resumes a walk exactly. Sending
  `offset` is a 400. Fields are snake_case.
- 429 / 503 carry Retry-After; HttpClient waits and slows down.
- Units: bare `volume`/`size` are shares; `_usdc` fields are USD.

v1 routes, lb-api and the CLOB price history are retired (410): do not use them.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Iterator, Mapping, Sequence, TypeVar

from pmidas.models import (
    Holder,
    LeaderboardEntry,
    Page,
    PnlPoint,
    PricePoint,
    ResolutionState,
    TradeRecord,
    WalletPosition,
)
from pmidas.venue.http import DATA_URL, HttpClient
from pmidas.venue.parse import parse_dt, to_float

T = TypeVar("T")

BOARD_PERIODS = ("day", "week", "month", "all")
# Accepted `category` values of /v2/leaderboard, probed live on 2026-12-11 (others return empty).
BOARD_CATEGORIES = (
    "overall", "politics", "sports", "crypto", "finance", "economics", "culture",
    "tech", "weather", "mentions", "esports", "combos",
)
BOARD_SORTS = ("PNL", "VOLUME")
MAX_PAGE = 1000  # documented page maximum of the boards, positions and holders
PRICE_PAGE = 10_000  # documented page maximum of /v2/prices-history
BUCKET_3H = 10_800
BUCKET_12H = 43_200


def _int(value: Any) -> int | None:
    f = to_float(value)
    return None if f is None else int(f)


def _outcome_index(value: Any) -> int | None:
    i = _int(value)
    return None if i is None or i == 999 else i  # 999 = "could not be labeled"


def _rows(body: Any) -> list[Mapping[str, Any]]:
    data = (body or {}).get("data")
    return list(data) if isinstance(data, list) else []


def _cursor(body: Any) -> str | None:
    pag = (body or {}).get("pagination") or {}
    return pag.get("next_cursor") or None


# -------------------------------------------------------------------------------------- parse


def parse_price_point(token_id: str, row: Mapping[str, Any]) -> PricePoint | None:
    ts = parse_dt(row.get("timestamp"))
    price = to_float(row.get("price"))
    if ts is None or price is None:
        return None
    return PricePoint(token_id=token_id, ts=ts, price=price, bucket_seconds=_int(row.get("resolution_seconds")) or 0)


def parse_leaderboard_row(row: Mapping[str, Any], period: str, category: str, sort_by: str) -> LeaderboardEntry:
    return LeaderboardEntry(
        wallet=str(row.get("user_id") or row.get("proxy_wallet") or "").lower(),
        rank=_int(row.get("rank")) or 0,
        pnl_usd=to_float(row.get("pnl")) or 0.0,
        volume_shares=to_float(row.get("volume")) or 0.0,
        time_period=period,
        category=category,
        sort_by=sort_by,
        user_name=str(row.get("user_name") or ""),
        verified=bool(row.get("verified")),
    )


def parse_pnl_point(wallet: str, row: Mapping[str, Any]) -> PnlPoint | None:
    ts = parse_dt(row.get("timestamp"))
    if ts is None:
        return None
    return PnlPoint(
        wallet=wallet,
        ts=ts,
        realized_pnl=to_float(row.get("realized_pnl")),
        unrealized_pnl=to_float(row.get("unrealized_pnl")),
        position_pnl=to_float(row.get("position_pnl")),
        economic_pnl=to_float(row.get("economic_pnl")),
        fees=to_float(row.get("fees")),
        volume_shares=to_float(row.get("volume")),
        volume_usd=to_float(row.get("volume_usdc")),
        trade_count=_int(row.get("trade_count")),
        deposits=to_float(row.get("deposits")),
        withdrawals=to_float(row.get("withdrawals")),
    )


def parse_position(row: Mapping[str, Any]) -> WalletPosition:
    return WalletPosition(
        wallet=str(row.get("proxy_wallet") or "").lower(),
        token_id=str(row.get("token_id") or ""),
        condition_id=str(row.get("condition_id") or ""),
        status=str(row.get("status") or ""),
        outcome=str(row.get("outcome") or ""),
        outcome_index=_outcome_index(row.get("outcome_index")),
        avg_price=to_float(row.get("avg_price")),
        total_shares=to_float(row.get("total_size")),
        current_shares=to_float(row.get("current_size")),
        current_price=to_float(row.get("current_price")),
        realized_pnl=to_float(row.get("realized_pnl")),
        unrealized_pnl=to_float(row.get("unrealized_pnl")),
        total_pnl=to_float(row.get("total_pnl")),
        first_entry=parse_dt(row.get("first_entry_at")),
        last_event=parse_dt(row.get("last_event_at")),
        title=str(row.get("title") or ""),
        slug=str(row.get("slug") or ""),
        event_id=str(row["event_id"]) if row.get("event_id") not in (None, "") else None,
        end_date=str(row["end_date"]) if row.get("end_date") else None,
        neg_risk=bool(row.get("negative_risk")),
    )


def parse_trade(row: Mapping[str, Any]) -> TradeRecord | None:
    ts = parse_dt(row.get("timestamp"))
    side = str(row.get("side") or "").upper()
    price, size = to_float(row.get("price")), to_float(row.get("size"))
    if ts is None or side not in ("BUY", "SELL") or price is None or size is None:
        return None
    return TradeRecord(
        wallet=str(row.get("proxy_wallet") or "").lower(),
        token_id=str(row.get("token_id") or ""),
        condition_id=str(row.get("condition_id") or ""),
        side=side,  # type: ignore[arg-type]
        price=price,
        shares=size,
        ts=ts,
        outcome=str(row.get("outcome") or ""),
        outcome_index=_outcome_index(row.get("outcome_index")),
        tx_hash=str(row.get("transaction_hash") or ""),
    )


def parse_resolution(row: Mapping[str, Any]) -> ResolutionState | None:
    """Native V2 / CTF rows carry `payouts` (micro-USDC per share); UMA rows carry the YES
    settlement `price` instead ("0", "1", "0.5"; 1e18-scaled on some rows; "69" = unset)."""
    cid = row.get("condition_id")
    if not cid:
        return None
    status = str(row.get("status") or "")
    payouts = tuple(p / 1e6 for p in (to_float(x) for x in row.get("payouts") or ()) if p is not None)
    price = to_float(row.get("price"))
    if not payouts and status == "resolved" and price is not None and price != 69:
        yes = price / 1e18 if price > 1 else price
        payouts = (yes, 1.0 - yes)
    resolved_at = parse_dt(row.get("resolved_at"))
    if resolved_at is None and status == "resolved":
        resolved_at = parse_dt(row.get("last_update_timestamp"))
    return ResolutionState(
        condition_id=str(cid),
        status=status,
        payouts=payouts,
        resolved_at=resolved_at,
        was_disputed=bool(row.get("was_disputed")),
        expected_settlement=parse_dt(row.get("expected_settlement_time")),
    )


# ------------------------------------------------------------------------------------- client


class DataApiClient:
    def __init__(self, http: HttpClient, base_url: str = DATA_URL) -> None:
        self._http = http
        self._base = base_url.rstrip("/") + "/v2"

    def _get(self, path: str, params: Mapping[str, Any]) -> Any:
        return self._http.get_json(f"{self._base}{path}", dict(params))

    @staticmethod
    def walk(fetch: Callable[[str | None], Page[T]], cursor: str | None = None) -> Iterator[Page[T]]:
        """Follow cursors from `cursor` until the last page."""
        while True:
            page = fetch(cursor)
            yield page
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    # ----------------------------------------------------------------------- prices history

    def price_history(
        self,
        token_id: str,
        *,
        bucket_seconds: int = BUCKET_3H,
        interval: str | None = "max",
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[PricePoint]:
        """Whole series of one token (all pages). `interval="max"` = the market's whole life.

        The 3 h and 12 h series are permanent; finer grains only cover recent weeks, and an
        explicit start/end window is capped at 15 days, so long history needs interval="max".
        A resolved market's series ends with its settlement point (bucket_seconds 0).
        """
        params: dict[str, Any] = {"token_id": token_id, "bucket_seconds": bucket_seconds, "limit": PRICE_PAGE}
        if start is not None:
            params["start"] = int(start.timestamp())
            if end is not None:
                params["end"] = int(end.timestamp())
        else:
            params["interval"] = interval
        out: list[PricePoint] = []
        cursor: str | None = None
        while True:
            body = self._get("/prices-history", {"cursor": cursor, "token_id": token_id} if cursor else params)
            out.extend(p for p in (parse_price_point(token_id, r) for r in _rows(body)) if p is not None)
            cursor = _cursor(body)
            if not cursor:
                return out

    # ---------------------------------------------------------------------------- boards

    def leaderboard_page(
        self,
        *,
        time_period: str = "all",
        category: str = "overall",
        sort_by: str = "PNL",
        limit: int = MAX_PAGE,
        cursor: str | None = None,
    ) -> Page[LeaderboardEntry]:
        # A cursor pins its board: follow it with no other params (restating others risks a 400).
        params = {"cursor": cursor} if cursor else {
            "time_period": time_period, "category": category, "sort_by": sort_by, "limit": min(limit, MAX_PAGE)
        }
        body = self._get("/leaderboard", params)
        rows = tuple(parse_leaderboard_row(r, time_period, category, sort_by) for r in _rows(body))
        return Page(tuple(r for r in rows if r.wallet), _cursor(body))

    # --------------------------------------------------------------------------- wallets

    def user_pnl(self, wallet: str, *, interval: str = "all", fidelity: str = "1d") -> list[PnlPoint]:
        """Cumulative PnL series of a wallet (the person, when it owns several wallets)."""
        body = self._get("/user-pnl", {"user": wallet, "interval": interval, "fidelity": fidelity})
        data = (body or {}).get("data") or {}
        points = data.get("points") if isinstance(data, Mapping) else None
        w = wallet.lower()
        return [p for p in (parse_pnl_point(w, r) for r in points or ()) if p is not None]

    def positions_page(
        self,
        *,
        user: str | None = None,
        condition: str | None = None,
        status: str = "OPEN",
        sort_by: str | None = None,
        sort_direction: str | None = None,
        limit: int = MAX_PAGE,
        cursor: str | None = None,
    ) -> Page[WalletPosition]:
        """One page of positions of a wallet (or of a market's holders when only `condition`).

        The cursor binds status and sort; the anchor (`user`/`condition`) must be re-sent.
        """
        if cursor:
            params: dict[str, Any] = {"cursor": cursor, "user": user, "condition": condition}
        else:
            params = {
                "user": user, "condition": condition, "status": status, "sort_by": sort_by,
                "sort_direction": sort_direction, "limit": min(limit, MAX_PAGE),
            }
        body = self._get("/positions", params)
        return Page(tuple(parse_position(r) for r in _rows(body)), _cursor(body))

    def trades_page(
        self,
        *,
        user: str | None = None,
        condition: str | Sequence[str] | None = None,
        taker_only: bool | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = MAX_PAGE,
        cursor: str | None = None,
    ) -> Page[TradeRecord]:
        """One page of the trade feed. Feed cursors carry only the seek anchor: the same filters
        are re-sent on every page. `start`/`end` only apply with `user`; condition feeds serve a
        fixed three-year window."""
        cond = ",".join(condition) if isinstance(condition, (list, tuple)) else condition
        params: dict[str, Any] = {
            "user": user,
            "condition": cond,
            "taker_only": None if taker_only is None else str(taker_only).lower(),
            "start": int(start.timestamp()) if start else (1 if user else None),
            "end": int(end.timestamp()) if end else None,
            "limit": None if cursor else min(limit, MAX_PAGE),
            "cursor": cursor,
        }
        body = self._get("/trades", params)
        return Page(tuple(t for t in (parse_trade(r) for r in _rows(body)) if t is not None), _cursor(body))

    # --------------------------------------------------------------------------- markets

    def holders(self, condition_id: str, *, limit: int = 100) -> list[Holder]:
        """Top holders per outcome token of one market (first page: `limit` per token)."""
        body = self._get("/holders", {"condition": condition_id, "limit": min(limit, MAX_PAGE)})
        out: list[Holder] = []
        for group in _rows(body):
            # Rows are either flat holders or {token_id, holders: [...]} groups, depending on mode.
            members = group.get("holders") if isinstance(group.get("holders"), list) else [group]
            for h in members:
                shares = to_float(h.get("amount"))
                if shares is None:
                    continue
                out.append(
                    Holder(
                        wallet=str(h.get("proxy_wallet") or "").lower(),
                        token_id=str(h.get("token_id") or group.get("token_id") or ""),
                        shares=shares,
                        outcome_index=_outcome_index(h.get("outcome_index")),
                        name=str(h.get("name") or h.get("pseudonym") or ""),
                    )
                )
        return out

    def resolutions(self, condition_ids: Sequence[str]) -> list[ResolutionState]:
        """Resolution state of up to 20 markets per request (more are chunked)."""
        out: list[ResolutionState] = []
        ids = list(dict.fromkeys(c for c in condition_ids if c))
        for i in range(0, len(ids), 20):
            body = self._get("/resolutions", {"condition": ",".join(ids[i : i + 20])})
            out.extend(r for r in (parse_resolution(row) for row in _rows(body)) if r is not None)
        return out
