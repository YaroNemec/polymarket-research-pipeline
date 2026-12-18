"""Offline fakes for the Polymarket read layer: canned API responses through httpx.MockTransport.

Fixtures in tests/fixtures/api/ are real public responses (2026-12-11), trimmed by hand:
images, bios and long descriptions removed, lists cut to a few rows.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx

from pmidas.venue.http import HttpClient, RateLimiter

FIXTURES = Path(__file__).parent / "fixtures" / "api"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def market_raw(slug: str) -> dict[str, Any]:
    """One raw Gamma market from the keyset fixture, as a fresh mutable copy."""
    for m in load("gamma_markets_keyset.json")["markets"]:
        if m["slug"] == slug:
            return copy.deepcopy(m)
    raise KeyError(slug)


HAWKS = "will-the-atlanta-hawks-win-the-2025-nba-finals"  # V1, resolved, neg-risk, sports, 2025
ZEC_5M = "polyv2zec-updown-5m-1791927000"  # V2 crypto up/down every 5 minutes, resolved
ETH_1H = "ethereum-up-or-down-september-9-7pm-et"  # V1 hourly up/down from 2025
V2_OPEN = "cheng-li-wun-announced-resignation-or-removal-by-december-31-2026"  # V2, open
FEE_OPEN = "xi-jinping-out-before-2027"  # V1, open, fees enabled


class Seq:
    """Responses served in order for one route; the last one repeats."""

    def __init__(self, *items: Any) -> None:
        self.items = items
        self.i = 0

    def next(self) -> Any:
        item = self.items[min(self.i, len(self.items) - 1)]
        self.i += 1
        return item


class FakeApi:
    """Routes (METHOD, path) to canned responses and records every request.

    A route value is a JSON-able body (served with 200), an httpx.Response, a Seq of those, or a
    callable(request) returning either.
    """

    def __init__(self, routes: dict[tuple[str, str], Any] | None = None) -> None:
        self.routes: dict[tuple[str, str], Any] = dict(routes or {})
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        if key not in self.routes:
            return httpx.Response(404, json={"error": f"no fake route for {key}"})
        value = self.routes[key]
        if isinstance(value, Seq):
            value = value.next()
        if callable(value) and not isinstance(value, httpx.Response):
            value = value(request)
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    def calls(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == path]


class Sleeps(list):
    """Records sleeps instead of sleeping."""

    def __call__(self, seconds: float) -> None:
        self.append(seconds)


def make_http(api: FakeApi, sleeps: Sleeps | None = None, safety: float = 1000.0) -> HttpClient:
    return HttpClient(
        transport=httpx.MockTransport(api),
        limiter=RateLimiter(safety=safety),
        sleep=sleeps if sleeps is not None else Sleeps(),
        backoff=0.01,
    )
