"""HTTP transport for Polymarket's public read APIs: TLS, identity, pacing and retries in one place.

Why it exists
- This network sometimes inspects HTTPS, so certificates come from the OS store (truststore).
- Cloudflare answers 403 to anonymous user agents: every request carries a descriptive one.
- Limits are per IP and per endpoint family (docs: api-reference/rate-limits). A shared,
  thread-safe token bucket per family keeps every reader under them, and slows down by
  itself when the server still answers 429.
- 429 and 5xx are retried with backoff (honouring Retry-After); other 4xx raise `ApiError`.

Tests pass an `httpx.MockTransport` (and fake `sleep`/`clock`), so no network is needed.
"""

from __future__ import annotations

import logging
import random
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)

GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"
DATA_URL = "https://data-api.polymarket.com"

USER_AGENT = "pmidas/0.1 (Midas for Polymarket; read-only research client; public market data)"

# Documented Cloudflare limits, requests per 10 s (docs.polymarket.com/api-reference/rate-limits,
# read 2026-12-11). A request is charged against every rule whose host and path prefix match.
DOCUMENTED_LIMITS: tuple[tuple[str, str, int], ...] = (
    ("gamma-api.polymarket.com", "", 4000),
    ("gamma-api.polymarket.com", "/events", 500),
    ("gamma-api.polymarket.com", "/markets", 300),
    ("data-api.polymarket.com", "", 800),  # "General (all /v2 endpoints)"
    ("data-api.polymarket.com", "/v2/trades", 300),
    ("data-api.polymarket.com", "/v2/positions", 200),
    ("data-api.polymarket.com", "/v2/activity", 200),
    ("data-api.polymarket.com", "/v2/prices-history", 200),
    ("data-api.polymarket.com", "/v2/user-pnl", 200),  # "User PNL API"
    ("clob.polymarket.com", "", 9000),
    ("clob.polymarket.com", "/book", 1500),
    ("clob.polymarket.com", "/books", 500),
)
# We use only this share of each documented limit: the Data API also has an undocumented
# per-client allowance, and research jobs are never in a hurry.
DEFAULT_SAFETY = 0.5

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504, 520, 522, 524})


class ApiError(RuntimeError):
    """A request that failed for good: a 4xx other than 429, or retries exhausted."""

    def __init__(self, status: int | None, url: str, message: str, code: str = "") -> None:
        super().__init__(f"HTTP {status} {url}: {message}")
        self.status = status
        self.url = url
        self.message = message
        self.code = code


# --------------------------------------------------------------------------------- rate limits


class TokenBucket:
    """Reservation-style token bucket: callers get the wait they must sleep, outside the lock."""

    def __init__(self, rate: float, capacity: float, clock: Callable[[], float]) -> None:
        self.base_rate = rate
        self.rate = rate
        self.capacity = max(1.0, capacity)
        self._tokens = self.capacity
        self._stamp = clock()
        self._clock = clock
        self._lock = threading.Lock()
        self._last_penalty = -1e18  # last rate change (halving or recovery step)
        self._last_halving = -1e18

    def reserve(self) -> float:
        with self._lock:
            now = self._clock()
            self._tokens = min(self.capacity, self._tokens + (now - self._stamp) * self.rate)
            self._stamp = now
            # Recover slowly after a penalty: +10% of the base rate per quiet minute.
            if self.rate < self.base_rate and now - self._last_penalty > 60.0:
                self.rate = min(self.base_rate, self.rate + 0.1 * self.base_rate)
                self._last_penalty = now
            self._tokens -= 1.0
            return 0.0 if self._tokens >= 0 else -self._tokens / self.rate

    def penalize(self) -> None:
        """Halve the rate after a 429 (floor: one request every 4 s). Several workers hitting
        the same 429 burst count once: a second halving needs 2 s since the last one."""
        with self._lock:
            now = self._clock()
            if now - self._last_halving < 2.0:
                return
            self.rate = max(0.25, self.rate / 2.0)
            self._last_penalty = self._last_halving = now


@dataclass(frozen=True, slots=True)
class _Rule:
    host: str
    prefix: str
    bucket: TokenBucket

    def matches(self, host: str, path: str) -> bool:
        if host != self.host:
            return False
        return not self.prefix or path == self.prefix or path.startswith(self.prefix + "/")


class RateLimiter:
    """Per host and endpoint family pacing, shared by every thread that uses one HttpClient."""

    def __init__(
        self,
        limits: Sequence[tuple[str, str, int]] = DOCUMENTED_LIMITS,
        safety: float = DEFAULT_SAFETY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rules = [
            _Rule(host, prefix, TokenBucket(per10 / 10.0 * safety, per10 / 10.0 * safety, clock))
            for host, prefix, per10 in limits
        ]

    def _matching(self, url: str) -> list[_Rule]:
        parts = urlsplit(url)
        return [r for r in self._rules if r.matches(parts.hostname or "", parts.path)]

    def wait_time(self, url: str) -> float:
        """Reserve one request on every matching rule; return how long to sleep first."""
        return max((r.bucket.reserve() for r in self._matching(url)), default=0.0)

    def penalize(self, url: str) -> None:
        for r in self._matching(url):
            r.bucket.penalize()

    def rate_for(self, url: str) -> float:
        """Effective requests per second for `url` (the slowest matching rule)."""
        return min((r.bucket.rate for r in self._matching(url)), default=float("inf"))


# ------------------------------------------------------------------------------------- client


def _ssl_context() -> ssl.SSLContext | bool:
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:  # pragma: no cover - truststore is a declared dependency
        return True


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _error_message(response: httpx.Response) -> tuple[str, str]:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300], ""
    if isinstance(body, dict):
        msg = body.get("error") or body.get("message") or body.get("detail") or str(body)[:300]
        return str(msg)[:300], str(body.get("code") or "")
    return str(body)[:300], ""


class HttpClient:
    """Synchronous JSON client with pacing and retries. Thread-safe (httpx.Client is)."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        limiter: RateLimiter | None = None,
        timeout: float = 30.0,
        max_retries: int = 6,
        backoff: float = 1.0,
        max_backoff: float = 60.0,
        user_agent: str = USER_AGENT,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.limiter = limiter or RateLimiter()
        self._max_retries = max_retries
        self._backoff = backoff
        self._max_backoff = max_backoff
        self._sleep = sleep
        self._client = httpx.Client(
            transport=transport,
            verify=_ssl_context() if transport is None else True,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
            timeout=httpx.Timeout(timeout, connect=10.0),
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def get_json(self, url: str, params: Mapping[str, Any] | None = None, *, allow_404: bool = False) -> Any:
        return self._request("GET", url, params=params, allow_404=allow_404)

    def post_json(self, url: str, body: Any) -> Any:
        return self._request("POST", url, json=body)

    def _delay(self, attempt: int, hint: float | None) -> float:
        if hint is not None:
            return min(hint + random.uniform(0, 0.5), self._max_backoff)
        return min(self._backoff * 2**attempt, self._max_backoff) * random.uniform(0.75, 1.25)

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        allow_404: bool = False,
    ) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        last = ""
        for attempt in range(self._max_retries + 1):
            wait = self.limiter.wait_time(url)
            if wait > 0:
                self._sleep(wait)
            try:
                response = self._client.request(method, url, params=clean or None, json=json)
            except httpx.TransportError as exc:  # timeouts, resets, DNS: worth a retry
                last = f"{type(exc).__name__}: {exc}"
                delay = self._delay(attempt, None)
                log.warning("Fallo de red en %s (%s); reintento %d en %.1f s", url, last, attempt + 1, delay)
                self._sleep(delay)
                continue
            status = response.status_code
            if status < 300:
                if not response.content:
                    return None
                try:
                    return response.json()
                except ValueError:  # a proxy or a cut connection served something else: retry
                    last = f"HTTP {status} sin JSON válido: {response.text[:80]!r}"
                    delay = self._delay(attempt, None)
                    log.warning("Respuesta no JSON de %s; reintento %d en %.1f s", url, attempt + 1, delay)
                    self._sleep(delay)
                    continue
            if status == 404 and allow_404:
                return None
            message, code = _error_message(response)
            if status in RETRY_STATUSES:
                if status == 429:
                    self.limiter.penalize(url)
                last = f"HTTP {status}: {message}"
                delay = self._delay(attempt, _retry_after(response))
                log.warning(
                    "%s respondió %d (%s); reintento %d en %.1f s (ritmo ahora %.2f/s)",
                    urlsplit(url).netloc, status, message[:80], attempt + 1, delay, self.limiter.rate_for(url),
                )
                self._sleep(delay)
                continue
            raise ApiError(status, str(response.url), message, code)
        raise ApiError(None, url, f"sin respuesta útil tras {self._max_retries + 1} intentos: {last}")
