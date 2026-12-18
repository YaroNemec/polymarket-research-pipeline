"""Outside data for the US sports oracles: Kalshi prices and DraftKings odds (via ESPN), cached.

Read only, public, no keys. Every response is appended to a JSONL file under
data/oracles/deportes/ the first time it is read and served from there afterwards, so a
stopped download resumes where it stopped and nothing cached is fetched twice. Pacing: at most
two requests a second per site (RESEARCH_LIMITS), one request at a time.

- ESPN scoreboard (site.api.espn.com): the games of a league on a US date, with ids, teams and
  start times. Finished games carry no odds there; upcoming ones carry the current line.
- ESPN odds (sports.core.api.espn.com): per game, the sportsbook lines ESPN shows (DraftKings,
  provider 100, since late 2025; ESPN BET before), with `open` and `close` moneylines but no
  timestamps.
- Kalshi (api.elections.kalshi.com): one binary market per team and game, and hourly candles
  with the closing yes bid and ask of each hour: a true point-in-time record of the book.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

from pmidas.paths import DATA_DIR
from pmidas.venue.http import HttpClient, RateLimiter

__all__ = [
    "DEPORTES_DIR", "JsonlCache", "KALSHI_URL", "LEAGUES", "League", "american_to_prob", "espn_odds",
    "kalshi_candles", "kalshi_markets", "moneyline", "parse_scoreboard", "research_client", "scoreboard",
]

log = logging.getLogger(__name__)

DEPORTES_DIR = DATA_DIR / "oracles" / "deportes"
USER_AGENT = "pmidas-research/0.1"
SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard"
ODDS_URL = "https://sports.core.api.espn.com/v2/sports/{sport}/leagues/{league}/events/{id}/competitions/{id}/odds"
KALSHI_URL = "https://api.elections.kalshi.com/trade-api/v2"
# Requests per 10 s: two a second per site. Scoreboards and odds are read in separate phases, so
# ESPN as a whole stays near two a second too.
RESEARCH_LIMITS = (
    ("site.api.espn.com", "", 20),
    ("sports.core.api.espn.com", "", 20),
    ("api.elections.kalshi.com", "", 20),
)
PROVIDER_ORDER = ("100", "58")  # DraftKings, then ESPN BET (ESPN's book until late 2025)
SCOREBOARD_LIMIT = 300  # ESPN ignores larger values and falls back to 25 events
CANDLE_BATCH = 100  # tickers per batch candlestick request
MAX_CANDLES = 9_500  # Kalshi refuses a batch over 10,000 candles (tickers x hours)
GAME_SLUG = r"^(nba|nfl|mlb|nhl|cfb|cbb|wnba)-[a-z0-9]+-[a-z0-9]+-[0-9]{4}-[0-9]{2}-[0-9]{2}$"
GAMES_PATH = DEPORTES_DIR / "polymarket_games.parquet"


@dataclass(frozen=True)
class League:
    code: str  # Polymarket slug prefix
    label: str  # Spanish name for reports
    sport: str  # ESPN sport path
    espn: str  # ESPN league path
    groups: tuple[str | None, ...]  # ESPN scoreboard groups (college: all of Division I)
    kalshi: tuple[str, ...]  # Kalshi series tickers


LEAGUES: dict[str, League] = {
    "nba": League("nba", "NBA", "basketball", "nba", (None,), ("KXNBAGAME",)),
    "nfl": League("nfl", "NFL", "football", "nfl", (None,), ("KXNFLGAME",)),
    "mlb": League("mlb", "MLB", "baseball", "mlb", (None,), ("KXMLBGAME",)),
    "nhl": League("nhl", "NHL", "hockey", "nhl", (None,), ("KXNHLGAME",)),
    "cfb": League("cfb", "Fútbol universitario", "football", "college-football", ("80", "81"), ("KXNCAAFGAME",)),
    "cbb": League("cbb", "Básquet universitario", "basketball", "mens-college-basketball", ("50",),
                  ("KXNCAAMBGAME",)),
    "wnba": League("wnba", "WNBA", "basketball", "wnba", (None,), ("KXWNBAGAME",)),
}


def research_client() -> HttpClient:
    """An HttpClient for ESPN and Kalshi with a generic user agent and slow pacing."""
    return HttpClient(limiter=RateLimiter(limits=RESEARCH_LIMITS, safety=1.0), user_agent=USER_AGENT)


# ------------------------------------------------------------------------------------ cache


class JsonlCache:
    """Append-only JSONL file: one line per fetch, the newest line of a key wins. A line cut by
    a crash is skipped, so the file is always readable."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._rows: dict[str, dict] | None = None

    def rows(self) -> dict[str, dict]:
        if self._rows is None:
            self._rows = {}
            if self.path.exists():
                with self.path.open(encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            row = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(row, dict) and "key" in row:
                            self._rows[str(row["key"])] = row
        return self._rows

    def get(self, key: str, max_age: timedelta | None = None) -> dict | None:
        """The cached row, if final or younger than `max_age` (None = any age)."""
        row = self.rows().get(key)
        if row is None or row.get("final") or max_age is None:
            return row
        at = datetime.fromisoformat(row["at"])
        return row if datetime.now(UTC) - at <= max_age else None

    def put(self, key: str, value: dict, *, final: bool) -> dict:
        row = {"key": key, "at": datetime.now(UTC).isoformat(timespec="seconds"), "final": bool(final), **value}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.rows()[key] = row
        return row


def cache(name: str, root: Path | None = None) -> JsonlCache:
    return JsonlCache((root or DEPORTES_DIR) / f"{name}.jsonl")


def _final_day(day: date) -> bool:
    """Games of a US date are over (and their data settled) three days later."""
    return day <= (datetime.now(UTC) - timedelta(days=3)).date()


# ------------------------------------------------------------------------------------ ESPN


def _team(c: dict) -> dict:
    t = c.get("team") or {}
    return {"id": str(t.get("id", "")), "abbr": t.get("abbreviation", ""), "name": t.get("displayName", ""),
            "short": t.get("shortDisplayName", ""), "location": t.get("location", ""), "nick": t.get("name", ""),
            "home": c.get("homeAway") == "home", "winner": c.get("winner"), "score": c.get("score")}


def parse_scoreboard(body: Any) -> list[dict]:
    """Events of an ESPN scoreboard: id, start (UTC ISO), status, two teams, current odds."""
    out = []
    for e in (body or {}).get("events") or []:
        comps = e.get("competitions") or [{}]
        comp = comps[0]
        teams = [_team(c) for c in comp.get("competitors") or []]
        if len(teams) != 2:
            continue
        st = (comp.get("status") or e.get("status") or {}).get("type") or {}
        out.append({"id": str(e.get("id")), "start": comp.get("date") or e.get("date"), "name": e.get("name", ""),
                    "status": st.get("name", ""), "completed": bool(st.get("completed")),
                    "neutral": bool(comp.get("neutralSite")), "teams": teams,
                    "odds": [_trim(o) for o in comp.get("odds") or []]})
    return out


def scoreboard(http: HttpClient, lg: League, day: date, store: JsonlCache,
               max_age: timedelta = timedelta(minutes=30)) -> list[dict]:
    """ESPN games of `lg` on the US date `day` (every group), cached; past days never refetch."""
    key = f"{lg.code}|{day:%Y%m%d}"
    row = store.get(key, max_age)
    if row is not None:
        return row["events"]
    events: dict[str, dict] = {}
    for g in lg.groups:
        body = http.get_json(SCOREBOARD_URL.format(sport=lg.sport, league=lg.espn),
                             {"dates": f"{day:%Y%m%d}", "limit": SCOREBOARD_LIMIT, "groups": g})
        for ev in parse_scoreboard(body):
            events.setdefault(ev["id"], ev)
    return store.put(key, {"events": list(events.values())}, final=_final_day(day))["events"]


_DROP = frozenset({"$ref", "links", "team", "propBets", "provider"})


def _trim(x: Any) -> Any:
    """An ESPN odds object without links and references (a tenth of the size)."""
    if isinstance(x, dict):
        out = {k: _trim(v) for k, v in x.items() if k not in _DROP}
        if isinstance(x.get("provider"), dict):
            out["provider"] = {"id": str(x["provider"].get("id", "")), "name": x["provider"].get("name", "")}
        return out
    if isinstance(x, list):
        return [_trim(v) for v in x]
    return x


def espn_odds(http: HttpClient, lg: League, event_id: str, store: JsonlCache, *, final: bool,
              max_age: timedelta = timedelta(minutes=30)) -> list[dict]:
    """Sportsbook lines ESPN keeps for one game (open, close, current), cached."""
    key = f"{lg.code}|{event_id}"
    row = store.get(key, max_age)
    if row is not None:
        return row["items"]
    url = ODDS_URL.format(sport=lg.sport, league=lg.espn, id=event_id)
    body = http.get_json(url, {"limit": 50}, allow_404=True)
    items = [_trim(it) for it in (body or {}).get("items") or []]
    return store.put(key, {"items": items}, final=final)["items"]


def _american(x: Any) -> float | None:
    """American odds (number or text such as '+417', '-556', 'EVEN') as a number, or None."""
    if x is None:
        return None
    if isinstance(x, (int, float)):
        v = float(x)
    else:
        s = str(x).strip().upper()
        if s in ("EVEN", "EV", "PK"):
            return 100.0
        try:
            v = float(s.replace("+", ""))
        except ValueError:
            return None
    return v if abs(v) >= 100 else None


def american_to_prob(x: Any) -> float | None:
    """Implied probability (with the book's margin) of American odds."""
    v = _american(x)
    if v is None:
        return None
    return 100.0 / (v + 100.0) if v > 0 else -v / (-v + 100.0)


def moneyline(items: Sequence[dict], phase: str) -> dict | None:
    """(away, home) American moneylines of one phase ("open", "close", "current") from the
    first provider in PROVIDER_ORDER that has both, else any provider that has both."""
    def get(it: dict, side: str) -> float | None:
        o = it.get(f"{side}TeamOdds") or {}
        if phase == "current":
            v = _american(o.get("moneyLine"))
            if v is not None:
                return v
        return _american(((o.get(phase) or {}).get("moneyLine") or {}).get("american"))

    ranked = sorted(items, key=lambda it: (PROVIDER_ORDER.index(it.get("provider", {}).get("id"))
                                           if it.get("provider", {}).get("id") in PROVIDER_ORDER else 99))
    for it in ranked:
        away, home = get(it, "away"), get(it, "home")
        if away is not None and home is not None:
            return {"provider": it.get("provider", {}).get("name", ""), "away": away, "home": home}
    return None


# ----------------------------------------------------------------------------------- Kalshi

MARKET_FIELDS = ("ticker", "event_ticker", "yes_sub_title", "no_sub_title", "rules_primary", "open_time", "close_time",
                 "occurrence_datetime", "expected_expiration_time", "result", "status", "volume_fp",
                 "yes_bid_dollars", "yes_ask_dollars", "last_price_dollars")


def kalshi_markets(http: HttpClient, series: str, store: JsonlCache, *, status: str = "settled",
                   min_close: datetime | None = None, max_close: datetime | None = None,
                   max_age: timedelta | None = None, historical: bool = False) -> list[dict]:
    """Every market of a Kalshi series (trimmed), page by page; each page is cached under its
    cursor, so a stopped listing resumes and a finished one is read from disk. Markets settled
    before Kalshi's historical cutoff (GET /historical/cutoff) are only listed by
    /historical/markets (`historical=True`)."""
    lo = int(min_close.timestamp()) if min_close else None
    hi = int(max_close.timestamp()) if max_close else None
    out: list[dict] = []
    cursor = ""
    while True:
        key = f"{'hist' if historical else status}|{series}|{lo}|{hi}|{cursor}"
        row = store.get(key, max_age)
        if row is None:
            params = {"series_ticker": series, "limit": 1000, "cursor": cursor or None}
            if not historical:
                params.update(status=status, min_close_ts=lo, max_close_ts=hi)
            body = http.get_json(f"{KALSHI_URL}/{'historical/' if historical else ''}markets", params)
            markets = [{k: m.get(k) for k in MARKET_FIELDS} for m in (body or {}).get("markets") or []]
            nxt = (body or {}).get("cursor") or ""
            row = store.put(key, {"markets": markets, "next": nxt if markets else ""},
                            final=historical or (status == "settled" and hi is not None))
        out += row["markets"]
        cursor = row["next"]
        if not cursor:
            return out


def _num(x: Any) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _candle(c: dict) -> list[float | None]:
    """[end_ts, yes bid close, yes ask close, last price close, volume, open interest]. The live
    API names fields `close_dollars`/`volume_fp`, the historical one `close`/`volume`."""
    def close(side: str) -> float | None:
        d = c.get(side) or {}
        return _num(d.get("close_dollars", d.get("close")))

    return [c.get("end_period_ts"), close("yes_bid"), close("yes_ask"), close("price"),
            _num(c.get("volume_fp", c.get("volume"))), _num(c.get("open_interest_fp", c.get("open_interest")))]


def kalshi_candles(http: HttpClient, tickers: Iterable[str], start: datetime, end: datetime, store: JsonlCache,
                   *, final: bool, batch: int = CANDLE_BATCH, max_age: timedelta = timedelta(minutes=20)
                   ) -> dict[str, list[list]]:
    """Hourly candles of each ticker in [start, end], batch requests, cached per ticker."""
    out: dict[str, list[list]] = {}
    todo = []
    for t in dict.fromkeys(tickers):
        row = store.get(t, max_age)
        if row is not None:
            out[t] = row["candles"]
        else:
            todo.append(t)
    lo, hi = int(start.timestamp()), int(end.timestamp())
    batch = max(1, min(batch, MAX_CANDLES // ((hi - lo) // 3600 + 2)))  # the API serves 10,000 candles a call
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        body = http.get_json(f"{KALSHI_URL}/markets/candlesticks", {"market_tickers": ",".join(chunk), "start_ts": lo,
                                                                     "end_ts": hi, "period_interval": 60})
        got = {str(m.get("market_ticker") or m.get("ticker")): m.get("candlesticks") or []
               for m in (body or {}).get("markets") or []}
        for t in chunk:
            candles = [_candle(c) for c in got.get(t, [])]
            out[t] = store.put(t, {"start_ts": lo, "end_ts": hi, "candles": candles}, final=final)["candles"]
    return out


# ------------------------------------------------------------------------------- Polymarket

GAMES_SQL = """
    SELECT m.condition_id, m.question, m.slug, m.event_id, m.neg_risk_id, m.start_time, m.end_time, m.closed_time,
           m.game_start_time, m.volume_usd, m.fee_type, m.resolved,
           CASE WHEN m.fee_type IS NULL THEN 0.0 ELSE coalesce(m.taker_fee_rate, 0.0) END AS fee_rate,
           coalesce(m.fee_exponent, 1.0) AS fee_exponent,
           o0.token_id AS token_id, o0.label AS label0, o1.token_id AS token1, o1.label AS label1,
           coalesce(o0.payout, CASE WHEN o0.winner THEN 1.0 WHEN NOT o0.winner THEN 0.0 END) AS payout,
           EXISTS (SELECT 1 FROM prices p WHERE p.token_id = o0.token_id AND p.bucket_seconds > 0) AS explorer_prices
    FROM markets m
    JOIN outcomes o0 ON o0.condition_id = m.condition_id AND o0.outcome_index = 0
    JOIN outcomes o1 ON o1.condition_id = m.condition_id AND o1.outcome_index = 1
    WHERE m.n_outcomes = 2 AND regexp_matches(m.slug, ?) AND m.game_start_time >= ?
"""


def polymarket_games(*, since: datetime = datetime(2025, 10, 25, tzinfo=UTC), refresh: bool = False,
                     path: Path = GAMES_PATH):
    """Moneyline markets of US games (slug league-team-team-date, no suffix) from the explorer
    snapshot, cached as parquet. `explorer_prices`: the explorer holds the YES history."""
    import pandas as pd

    if path.exists() and not refresh:
        return pd.read_parquet(path)
    from pmidas.explorer.snapshot import open_for_reading

    store = open_for_reading()
    try:
        df = store.con.execute(GAMES_SQL, [GAME_SLUG, since]).df()
    finally:
        store.close()
    for c in ("start_time", "end_time", "closed_time", "game_start_time"):
        df[c] = pd.to_datetime(df[c], utc=True)
    df["league"] = df["slug"].str.split("-").str[0]
    df["slug_date"] = pd.to_datetime(df["slug"].str[-10:]).dt.date
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)
    return df


def kalshi_history_candles(http: HttpClient, ticker: str, start: datetime, end: datetime, store: JsonlCache
                           ) -> list[list]:
    """Hourly candles of one market settled before Kalshi's historical cutoff (no batch call
    exists for those), cached."""
    row = store.get(ticker)
    if row is not None:
        return row["candles"]
    lo, hi = int(start.timestamp()), int(end.timestamp())
    body = http.get_json(f"{KALSHI_URL}/historical/markets/{ticker}/candlesticks",
                         {"start_ts": lo, "end_ts": hi, "period_interval": 60}, allow_404=True)
    candles = [_candle(c) for c in (body or {}).get("candlesticks") or []]
    return store.put(ticker, {"start_ts": lo, "end_ts": hi, "candles": candles}, final=True)["candles"]
