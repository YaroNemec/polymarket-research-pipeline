"""Data for the football oracle: bookmaker odds from football-data.co.uk and the Polymarket
match markets they price.

football-data.co.uk publishes, per league and season, every match with its result and the 1X2
odds of several bookmakers at two moments (notes.txt): "pre-closing" odds, collected on Friday
afternoons for weekend games and on Tuesday afternoons for midweek games, and closing odds (the
last price before kickoff). The files are rewritten after each round, but a given odd is a quote
that was public at its collection time, so a forecast "as of" that time may use it. The "new
leagues" files (Brazil, MLS...) carry closing odds only.

Polymarket lists each match as an event with three binary markets of one negRisk set:
"Will <home> win on <YYYY-MM-DD>?", "Will <away> win on <YYYY-MM-DD>?" and "Will <home> vs.
<away> end in a draw?". `polymarket_markets` reads them from the explorer store (or its
snapshot); prices come later, through the explorer's one availability rule.

Network and caches live here: every download is kept under data/oracles/futbol/.
"""

from __future__ import annotations

import io
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
import pandas as pd

from pmidas.paths import DATA_DIR

__all__ = [
    "FUTBOL_DIR", "LEAGUES", "League", "SEASONS", "download", "load_odds", "parse_question",
    "polymarket_markets", "prefix_to_league",
]

log = logging.getLogger(__name__)

FUTBOL_DIR = DATA_DIR / "oracles" / "futbol"
BASE_URL = "https://www.football-data.co.uk"
USER_AGENT = "pmidas-research/0.1"
SEASONS = ("2526", "2627")
OUTCOMES = ("H", "D", "A")


@dataclass(frozen=True)
class League:
    code: str  # football-data code (file name)
    name: str  # Spanish, for reports
    prefixes: tuple[str, ...]  # Polymarket event slug prefixes (first token of event_slug)
    group: str  # "top5", "europa" or "nuevas" (report groups)
    new_format: bool = False  # one file for all seasons, closing odds only


LEAGUES: dict[str, League] = {lg.code: lg for lg in (
    League("E0", "Inglaterra Premier League", ("epl",), "top5"),
    League("SP1", "España LaLiga", ("lal",), "top5"),
    League("I1", "Italia Serie A", ("sea",), "top5"),
    League("D1", "Alemania Bundesliga", ("bun",), "top5"),
    League("F1", "Francia Ligue 1", ("fl1",), "top5"),
    League("E1", "Inglaterra Championship", ("elc",), "europa"),
    League("E2", "Inglaterra League One", ("el1",), "europa"),
    League("E3", "Inglaterra League Two", ("el2",), "europa"),
    League("EC", "Inglaterra National League", ("enl",), "europa"),
    League("SC0", "Escocia Premiership", ("scop",), "europa"),
    League("SC1", "Escocia Championship", (), "europa"),  # not on Polymarket ("scoc" is the Scottish Cup)
    League("D2", "Alemania 2. Bundesliga", ("bl2",), "europa"),
    League("I2", "Italia Serie B", ("itsb",), "europa"),
    League("SP2", "España Segunda", ("es2",), "europa"),
    League("F2", "Francia Ligue 2", ("fr2",), "europa"),
    League("N1", "Países Bajos Eredivisie", ("ere",), "europa"),
    League("B1", "Bélgica Pro League", ("bel1",), "europa"),
    League("P1", "Portugal Primeira Liga", ("por",), "europa"),
    League("T1", "Turquía Süper Lig", ("tur",), "europa"),
    League("G1", "Grecia Super League", ("gre1",), "europa"),
    League("ARG", "Argentina Liga Profesional", ("arg",), "nuevas", True),
    League("AUT", "Austria Bundesliga", ("aut",), "nuevas", True),
    League("BRA", "Brasil Serie A", ("bra",), "nuevas", True),
    League("CHN", "China Super League", ("chi",), "nuevas", True),
    League("DNK", "Dinamarca Superliga", ("den",), "nuevas", True),
    League("FIN", "Finlandia Veikkausliiga", ("fin1",), "nuevas", True),
    League("IRL", "Irlanda Premier Division", ("irl1",), "nuevas", True),
    League("JPN", "Japón J1 League", ("jap",), "nuevas", True),  # "j1100" (special 2026 half season) is not in the file
    League("MEX", "México Liga MX", ("mex",), "nuevas", True),
    League("NOR", "Noruega Eliteserien", ("nor",), "nuevas", True),
    League("POL", "Polonia Ekstraklasa", ("pol",), "nuevas", True),
    League("ROU", "Rumanía Liga I", ("rou1",), "nuevas", True),
    League("RUS", "Rusia Premier League", ("rus",), "nuevas", True),
    League("SWE", "Suecia Allsvenskan", ("swe",), "nuevas", True),
    League("SWZ", "Suiza Super League", ("sui",), "nuevas", True),
    League("USA", "Estados Unidos MLS", ("mls",), "nuevas", True),
)}


def prefix_to_league() -> dict[str, str]:
    """Polymarket slug prefix -> football-data code."""
    return {p: lg.code for lg in LEAGUES.values() for p in lg.prefixes}


# ------------------------------------------------------------------------------- downloads


def _http_client():  # pragma: no cover - network
    import ssl

    import httpx
    import truststore

    ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return httpx.Client(headers={"User-Agent": USER_AGENT}, verify=ctx, timeout=60.0, follow_redirects=True)


def download(url: str, dest: Path, *, max_age_hours: float | None = 24.0, client=None) -> Path:
    """Fetch `url` into `dest` unless a copy younger than `max_age_hours` exists (None: keep any
    copy). Atomic write; one polite second between requests."""
    if dest.exists() and (max_age_hours is None or time.time() - dest.stat().st_mtime < max_age_hours * 3600):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    own = client is None
    http = client or _http_client()
    try:
        resp = http.get(url)
        resp.raise_for_status()
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(resp.content)
        tmp.replace(dest)
        log.info("Descargado %s (%d bytes).", url, len(resp.content))
        time.sleep(1.0)
    finally:
        if own:
            http.close()
    return dest


def csv_path(code: str, season: str | None) -> Path:
    lg = LEAGUES[code]
    return FUTBOL_DIR / "csv" / ("new" if lg.new_format else str(season)) / f"{code}.csv"


def csv_url(code: str, season: str | None) -> str:
    lg = LEAGUES[code]
    return f"{BASE_URL}/new/{code}.csv" if lg.new_format else f"{BASE_URL}/mmz4281/{season}/{code}.csv"


def fetch_all(codes: Iterable[str] | None = None, seasons: Sequence[str] = SEASONS, *,
              max_age_hours: float | None = 24.0) -> list[Path]:  # pragma: no cover - network
    """Download (or reuse) every file for these leagues and seasons."""
    out: list[Path] = []
    client = _http_client()
    try:
        for code in codes or LEAGUES:
            targets = [None] if LEAGUES[code].new_format else list(seasons)
            for season in targets:
                try:
                    out.append(download(csv_url(code, season), csv_path(code, season), max_age_hours=max_age_hours,
                                        client=client))
                except Exception as exc:  # noqa: BLE001 - one missing league must not stop the rest
                    log.warning("No pude bajar %s %s: %s", code, season or "", exc)
    finally:
        client.close()
    return out


# --------------------------------------------------------------------------------- parsing

# Bookmaker column stems (pre-closing; closing adds "C"): Pinnacle, Betfair Exchange, market
# average and maximum, Bet365.
SOURCES = ("PS", "BFE", "Avg", "Max", "B365")


def _read_csv(path: Path) -> pd.DataFrame:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    return df.loc[:, [c for c in df.columns if c and not c.startswith("Unnamed")]]


def _num(s: pd.Series | None, n: int) -> np.ndarray:
    if s is None:
        return np.full(n, np.nan)
    v = pd.to_numeric(s, errors="coerce").to_numpy(dtype=float)
    return np.where(v > 1.0, v, np.nan)  # decimal odds must exceed 1


def parse_odds_file(path: Path, code: str | None) -> pd.DataFrame:
    """One football-data file -> one row per match: league, date, kickoff (UK time as UTC),
    home, away, result and odds_<source>_<pre|cierre>_<H|D|A> columns. `code` None: take the
    league from the file's Div column (fixtures.csv mixes leagues)."""
    df = _read_csv(path)
    if df.empty:
        return pd.DataFrame()
    home = df.get("HomeTeam", df.get("Home"))
    away = df.get("AwayTeam", df.get("Away"))
    res = df.get("FTR", df.get("Res"))
    if home is None or away is None:
        return pd.DataFrame()
    date = pd.to_datetime(df["Date"], dayfirst=True, errors="coerce", format="mixed")
    tm = df.get("Time", pd.Series([""] * len(df)))
    local = pd.to_datetime(date.dt.strftime("%Y-%m-%d") + " " + tm.where(tm.str.len() > 0, "12:00"),
                           errors="coerce")
    kickoff = local.dt.tz_localize("Europe/London", ambiguous="NaT", nonexistent="NaT").dt.tz_convert(UTC)
    league = df["Div"].str.strip() if code is None and "Div" in df.columns else code
    out = pd.DataFrame({
        "league": league, "season": df.get("Season", pd.Series([path.parent.name] * len(df))).astype(str),
        "date": date.dt.date, "kickoff_fd": kickoff, "has_time": (tm.str.len() > 0).to_numpy(),
        "home_fd": home.str.strip(), "away_fd": away.str.strip(), "result": res.str.strip() if res is not None else "",
    })
    n = len(df)
    for src in SOURCES:
        for phase, suffix in (("pre", ""), ("cierre", "C")):
            for o in OUTCOMES:
                out[f"odds_{src}_{phase}_{o}"] = _num(df.get(f"{src}{suffix}{o}"), n)
    return out[out["date"].notna() & (out["home_fd"] != "")].reset_index(drop=True)


def load_odds(codes: Iterable[str] | None = None, seasons: Sequence[str] = SEASONS, *,
              since: datetime | None = None) -> pd.DataFrame:
    """Every cached file for these leagues as one frame (download first with fetch_all)."""
    frames = []
    for code in codes or LEAGUES:
        targets = [None] if LEAGUES[code].new_format else list(seasons)
        for season in targets:
            path = csv_path(code, season)
            if not path.exists():
                continue
            frames.append(parse_odds_file(path, code))
    frames = [f for f in frames if len(f)]
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    if since is not None:
        df = df[pd.to_datetime(df["date"]) >= pd.Timestamp(since.date())]
    return df.reset_index(drop=True)


# ---------------------------------------------------------------------------- questions

_WIN = re.compile(r"^Will (?P<team>.+?) win on (?P<date>\d{4}-\d{2}-\d{2})\?$")
_DRAW = re.compile(r"^Will (?P<home>.+?) vs\.? (?P<away>.+?) end in a draw\?$")


def parse_question(question: str) -> dict[str, str] | None:
    """{"kind": "win", "team", "date"} or {"kind": "draw", "home", "away"}; None otherwise."""
    q = (question or "").strip()
    m = _WIN.match(q)
    if m:
        return {"kind": "win", "team": m["team"].strip(), "date": m["date"]}
    m = _DRAW.match(q)
    if m:
        return {"kind": "draw", "home": m["home"].strip(), "away": m["away"].strip()}
    return None


# ------------------------------------------------------------------------- polymarket side


def polymarket_markets(store, prefixes: Iterable[str] | None = None) -> pd.DataFrame:
    """Resolved binary soccer match markets (win / draw) of the given slug prefixes, one row per
    market with its YES token, fees as history.universe reads them (fee_type NULL = no fee),
    payout and whether the explorer already holds its price history."""
    pre = sorted(set(prefixes or prefix_to_league()))
    store.con.register("_prefixes", pd.DataFrame({"prefix": pre}))
    try:
        df = store.con.execute("""
            WITH m AS (
                SELECT *, split_part(event_slug, '-', 1) AS prefix FROM markets
                WHERE list_contains(tags, 'soccer') AND resolved AND n_outcomes = 2
                  AND (question LIKE 'Will % win on %' OR question LIKE '% end in a draw?')
            ), withprices AS (SELECT DISTINCT token_id FROM prices WHERE bucket_seconds > 0)
            SELECT m.condition_id, m.question, m.slug, m.event_id, m.event_slug, m.prefix, m.series_slug,
                   e.title AS event_title, m.neg_risk_id, m.game_start_time, m.start_time, m.end_time, m.closed_time,
                   m.volume_usd,
                   CASE WHEN m.fee_type IS NULL THEN 0.0 ELSE coalesce(m.taker_fee_rate, 0.0) END AS fee_rate,
                   coalesce(m.fee_exponent, 1.0) AS fee_exponent, m.fee_type, o.token_id,
                   coalesce(o.payout, CASE WHEN o.winner THEN 1.0 WHEN NOT o.winner THEN 0.0 END) AS payout,
                   o.token_id IN (SELECT token_id FROM withprices) AS explorer_prices
            FROM m JOIN outcomes o ON o.condition_id = m.condition_id AND o.outcome_index = 0
            LEFT JOIN events e ON e.event_id = m.event_id
            WHERE m.prefix IN (SELECT prefix FROM _prefixes) AND m.closed_time IS NOT NULL
        """).df()
    finally:
        store.con.unregister("_prefixes")
    for c in ("game_start_time", "start_time", "end_time", "closed_time"):
        df[c] = pd.to_datetime(df[c], utc=True)
    parsed = [parse_question(q) or {} for q in df["question"]]
    df["kind"] = [p.get("kind") for p in parsed]
    df["team"] = [p.get("team") for p in parsed]
    df["q_date"] = pd.to_datetime([p.get("date") for p in parsed], errors="coerce").date
    df["draw_home"] = [p.get("home") for p in parsed]
    df["draw_away"] = [p.get("away") for p in parsed]
    return df[df["kind"].notna() & df["payout"].between(0, 1)].reset_index(drop=True)


def market_cache_path() -> Path:
    return FUTBOL_DIR / "polymarket_markets.parquet"


def refresh_market_cache(prefixes: Iterable[str] | None = None) -> pd.DataFrame:  # pragma: no cover - store
    """Read the markets once from the explorer (snapshot while a collector runs) and keep them
    in a parquet file, so the backtest holds the snapshot for seconds, not hours."""
    from pmidas.explorer.snapshot import open_for_reading

    store = open_for_reading()
    try:
        df = polymarket_markets(store, prefixes)
        snap = store.snapshot_time
    finally:
        store.close()
    df["snapshot_time"] = pd.Timestamp(snap) if snap is not None else pd.Timestamp(datetime.now(UTC))
    path = market_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)
    log.info("Mercados de fútbol guardados: %d filas en %s.", len(df), path)
    return df


def load_market_cache(max_age: timedelta | None = None) -> pd.DataFrame:
    path = market_cache_path()
    if not path.exists() or (max_age is not None and time.time() - path.stat().st_mtime > max_age.total_seconds()):
        return refresh_market_cache()
    return pd.read_parquet(path)
