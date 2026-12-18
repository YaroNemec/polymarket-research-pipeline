"""Data for the post-count oracle: XTracker posts and trackings, Polymarket's post-count range
markets, their windows and their price histories. Read only, public endpoints, no keys.

The markets ("Will Elon Musk post 400-419 tweets from December 5 to December 12, 2026?") resolve
on XTracker's 'Post Counter'. Its public API (xtracker.polymarket.com) returns every post of a
tracked account with `createdAt` (published) and `importedAt` (seen by the tracker):

- point in time, the count known at t is the number of posts created in the window and imported
  by t (`importedAt <= t`). Imports lag 2-5 minutes but a few arrive days late (bulk loads).
- `/api/trackings` lists only the active windows, so past windows come from the question and
  the market's end time, checked against Gamma's rules text (`window_from_rules`).

Every response is cached under data/oracles/posts/ (JSON, atomic, via politica_data.Fetcher at
about one request a second per host) and never fetched twice; only live calls pass a max age.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from pmidas.oracles.politica_data import Fetcher
from pmidas.paths import DATA_DIR

__all__ = [
    "CACHE_DIR", "ET", "INF", "PLATFORM", "USERS", "XTRACKER", "covered", "known_count", "live_since", "load_posts",
    "load_universe", "parse_question", "parse_range", "posts_frame", "tiling_report", "trackings", "users",
    "window_from_rules", "with_specs",
]

log = logging.getLogger(__name__)

CACHE_DIR = DATA_DIR / "oracles" / "posts"
XTRACKER = "https://xtracker.polymarket.com"
GAMMA_EVENTS = "https://gamma-api.polymarket.com/events"
ET = ZoneInfo("America/New_York")
INF = 10**9  # upper bound of an open-ended range ("500+")

# XTracker handle -> how Polymarket names the account at the start of the question.
USERS: dict[str, str] = {
    "elonmusk": r"Elon(?: Musk)?",
    "realDonaldTrump": r"(?:Donald )?Trump",
    "WhiteHouse": r"White House",
    "tedcruz": r"Ted Cruz",
    "ZelenskyyUa": r"Zelenskyy?",
    "NYCMayor": r"NYC Mayor",
    "cz_binance": r"CZ",
    "khamenei_ir": r"Khamenei",
    "Cobratate": r"Andrew Tate",
}
PLATFORM = {h: ("TRUTH_SOCIAL" if h == "realDonaldTrump" else "X") for h in USERS}
_MONTHS = {m: i for i, m in enumerate(
    ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
     "december"), 1)}
_MONTHS.update({k[:3]: v for k, v in list(_MONTHS.items())})
_MONTHS["sept"] = 9
_MON = r"(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)"
_DASH = r"\s*[-–—]\s*"
_USER_RE = re.compile(r"^Will (" + "|".join(f"(?P<u{i}>{p})" for i, p in enumerate(USERS.values())) + r") (?:post|tweet)\s+")
_SPEC_RE = re.compile(r"^(?P<spec>.+?)\s+(?:tweets|times|posts|Truth Social posts)\b(?P<rest>.*)$")
_IN_MONTH = re.compile(r"\bin " + _MON + r" (\d{4})\??$", re.I)
_FROM_TO = re.compile(r"\bfrom " + _MON + r" (\d{1,2}) to " + _MON + r" (\d{1,2}),? ?(\d{4})?\??$", re.I)
# 2025 wording: "March 14-21", "Feb 28 - March 7", "July 25–August 1", "Jan 3-Jan 10"
_SHORT = re.compile(r"\b" + _MON + r" (\d{1,2})" + _DASH + r"(?:" + _MON + r"\s*)?(\d{1,2}),? ?(\d{4})?\??$", re.I)


# ------------------------------------------------------------------------------------- parsing


def parse_range(spec: str) -> tuple[int, int] | None:
    """(low, high) inclusive from "400-419", "less than 100", "<100", "500 or more", "500+".
    An open top is INF. None when the text is not a count range."""
    s = spec.strip().replace(",", "").lower()
    s = re.sub(r"^between (\d+) and (\d+)$", r"\1-\2", s)
    if m := re.fullmatch(r"(?:less than|fewer than|under|<)\s*(\d+)", s):
        return (0, int(m.group(1)) - 1)
    if m := re.fullmatch(r"(\d+)\s*(?:\+|or more|or greater|or above)", s):
        return (int(m.group(1)), INF)
    if m := re.fullmatch(r"(\d+)" + _DASH + r"(\d+)", s):
        lo, hi = int(m.group(1)), int(m.group(2))
        return (lo, hi) if lo <= hi else None
    return None


def _noon_et(year: int, month: int, day: int) -> pd.Timestamp:
    return pd.Timestamp(datetime(year, month, day, 12, tzinfo=ET)).tz_convert(UTC)


def _midnight_et(year: int, month: int) -> pd.Timestamp:
    return pd.Timestamp(datetime(year, month, 1, tzinfo=ET)).tz_convert(UTC)


def parse_question(question: str, end_time: Any) -> dict[str, Any] | None:
    """user, low, high and the window [start, end) of a post-count range question.

    Windows: "in <Month> <Year>" is the calendar month in US Eastern time; "from <Month> <D> to
    <Month> <D>, <Year>" runs noon ET to noon ET (the rules' "12:00 PM ET"; XTracker's trackings
    say 17:00Z-16:59:59Z in winter). The year of a from/to window comes from the question or,
    if absent, from the market's end time."""
    q = (question or "").strip()
    m = _USER_RE.match(q)
    if not m:
        return None
    handle = next(h for i, h in enumerate(USERS) if m.group(f"u{i}"))
    m2 = _SPEC_RE.match(q[m.end():])
    if not m2:
        return None
    rng = parse_range(m2.group("spec"))
    if rng is None:
        return None
    rest = m2.group("rest").strip()
    if mm := _IN_MONTH.search(rest):
        mon, year = _MONTHS[mm.group(1).lower()], int(mm.group(2))
        start = _midnight_et(year, mon)
        end = _midnight_et(year + (mon == 12), mon % 12 + 1)
        kind = "month"
    elif (mm := _FROM_TO.search(rest)) or (mm := _SHORT.search(rest)):
        m1, d1 = _MONTHS[mm.group(1).lower()], int(mm.group(2))
        m2_, d2 = (_MONTHS[mm.group(3).lower()] if mm.group(3) else m1), int(mm.group(4))
        if mm.group(5):
            y2 = int(mm.group(5))
        elif end_time is not None and not pd.isna(end_time):
            y2 = pd.Timestamp(end_time).tz_convert(ET).year
        else:
            return None
        y1 = y2 if (m1, d1) <= (m2_, d2) else y2 - 1
        try:
            start, end = _noon_et(y1, m1, d1), _noon_et(y2, m2_, d2)
        except ValueError:
            return None
        days = (end - start).total_seconds() / 86400
        kind = "week" if days >= 6.5 else "short"
    else:
        return None
    if end <= start:
        return None
    return {"user": handle, "low": rng[0], "high": rng[1], "window_start": start, "window_end": end, "window_kind": kind}


_RULES_BETWEEN = re.compile(r"(?:between|from) (\w+ \d{1,2})(?:, (\d{4}))?,? (\d{1,2}:\d{2} ?[AP]M) ET (?:and|to) "
                            r"(\w+ \d{1,2}),? (\d{4}),? (\d{1,2}:\d{2} ?[AP]M) ET", re.I)
_RULES_MONTH = re.compile(r"during the month of " + _MON + r",? (\d{4})", re.I)


def window_from_rules(description: str) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """The window stated in a market's rules text (Gamma `description`), when it states one."""
    text = description or ""
    if m := _RULES_BETWEEN.search(text):
        def at(day: str, year: str, clock: str) -> pd.Timestamp:
            naive = pd.Timestamp(f"{day}, {year} {clock.replace(' ', '')}")
            return pd.Timestamp(naive.to_pydatetime().replace(tzinfo=ET)).tz_convert(UTC)
        y2 = m.group(5)
        start = at(m.group(1), m.group(2) or y2, m.group(3))
        end = at(m.group(4), y2, m.group(6))
        if start > end:  # "between December 29, ... and January 5, 2027": the start is a year earlier
            start = at(m.group(1), str(int(y2) - 1), m.group(3))
        return start, end
    if m := _RULES_MONTH.search(text):
        mon, year = _MONTHS[m.group(1).lower()], int(m.group(2))
        return _midnight_et(year, mon), _midnight_et(year + (mon == 12), mon % 12 + 1)
    return None


def with_specs(markets: pd.DataFrame) -> pd.DataFrame:
    """Add user, low, high, window_start/end/kind and `window_id` (user + window: one event,
    whatever negRisk sets Polymarket split it into); drop questions that do not parse."""
    specs = [parse_question(q, e) for q, e in zip(markets["question"], markets["end_time"])]
    keep = np.array([s is not None for s in specs], dtype=bool)
    out = markets.loc[keep].copy()
    sp = pd.DataFrame([s for s in specs if s is not None], index=out.index)
    for c in sp.columns:
        out[c] = sp[c]
    out["window_id"] = (out["user"] + "|" + out["window_start"].dt.strftime("%Y-%m-%dT%H:%MZ") + "|"
                        + out["window_end"].dt.strftime("%Y-%m-%dT%H:%MZ"))
    # The scheduled end should sit on the window's end (noon ET or midnight ET, give or take
    # the minute Polymarket sometimes takes off); keep the gap for the report.
    out["end_gap_h"] = (out["end_time"] - out["window_end"]).dt.total_seconds() / 3600.0
    return out


def tiling_report(markets: pd.DataFrame, key: str = "event_slug") -> pd.DataFrame:
    """Per group (an event, or a window): do the ranges tile 0..infinity without gaps or overlaps?
    Columns: key, legs, ok, problem."""
    rows = []
    for k, g in markets.groupby(key, sort=False):
        r = g.drop_duplicates(["low", "high"]).sort_values(["low", "high"])
        lo, hi = r["low"].to_numpy(), r["high"].to_numpy()
        probs = []
        if lo[0] != 0:
            probs.append(f"empieza en {lo[0]}")
        if hi[-1] != INF:
            probs.append(f"termina en {hi[-1]}")
        gaps = [f"{a}->{b}" for a, b in zip(hi[:-1], lo[1:]) if b > a + 1]
        over = [f"{a}->{b}" for a, b in zip(hi[:-1], lo[1:]) if b <= a]
        if gaps:
            probs.append("huecos " + ", ".join(gaps[:3]))
        if over:
            probs.append("solapes " + ", ".join(over[:3]))
        rows.append({key: k, "legs": len(g), "ok": not probs, "problem": "; ".join(probs)})
    return pd.DataFrame(rows, columns=[key, "legs", "ok", "problem"])


# ------------------------------------------------------------------------------------ XTracker


def trackings(f: Fetcher, *, max_age_hours: float | None = 6.0) -> list[dict]:
    """Active trackings (XTracker lists no past ones). Each fetch is also kept by date, so the
    windows seen over time accumulate in the cache."""
    body = f.get(f"{XTRACKER}/api/trackings", {}, "xtracker/trackings.json", max_age_hours=max_age_hours) or {}
    data = list(body.get("data") or [])
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    f.get(f"{XTRACKER}/api/trackings", {}, f"xtracker/trackings_{stamp}.json", max_age_hours=None)
    return data


def _posts_body(f: Fetcher, handle: str, *, since: datetime | None, max_age_hours: float | None) -> list[dict]:
    if since is None:
        body = f.get(f"{XTRACKER}/api/users/{handle}/posts", {}, f"xtracker/posts_{handle}.json",
                     max_age_hours=max_age_hours)
    else:
        params = {"startDate": pd.Timestamp(since).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
        body = f.get(f"{XTRACKER}/api/users/{handle}/posts", params, f"xtracker/live/posts_{handle}.json",
                     max_age_hours=max_age_hours)
    return list((body or {}).get("data") or [])


def posts_frame(items: Iterable[dict], handle: str) -> pd.DataFrame:
    """Posts as a frame: platform_id, created_at, imported_at (UTC), kind (post, repost, reply)."""
    rows = [(str(p.get("platformId") or p.get("id")), p.get("createdAt"), p.get("importedAt"), str(p.get("content") or ""))
            for p in items]
    df = pd.DataFrame(rows, columns=["platform_id", "created_at", "imported_at", "content"])
    df["created_at"] = pd.to_datetime(df["created_at"], utc=True, format="ISO8601")
    df["imported_at"] = pd.to_datetime(df["imported_at"], utc=True, format="ISO8601")
    df["kind"] = np.where(df["content"].str.startswith("RT @"), "repost",
                          np.where(df["content"].str.startswith("@"), "reply", "post"))
    df["user"] = handle
    df = df.drop(columns="content").drop_duplicates("platform_id")
    return df.sort_values("created_at").reset_index(drop=True)


def load_posts(f: Fetcher, handle: str, *, since: datetime | None = None,
               max_age_hours: float | None = None) -> pd.DataFrame:
    """Every post of `handle` (one cached call for the whole history), or, with `since`, a live
    call for the posts from then on merged over the cached history."""
    full = posts_frame(_posts_body(f, handle, since=None, max_age_hours=None), handle)
    if since is None:
        return full
    live = posts_frame(_posts_body(f, handle, since=since, max_age_hours=max_age_hours), handle)
    both = pd.concat([full[~full["platform_id"].isin(set(live["platform_id"]))], live], ignore_index=True)
    return both.sort_values("created_at").reset_index(drop=True)


def known_count(posts: pd.DataFrame, start: Any, end: Any, at: Any) -> int:
    """Posts created in [start, min(end, at)) and imported by `at`: what the tracker showed at `at`."""
    at = pd.Timestamp(at)
    stop = min(pd.Timestamp(end), at)
    c, i = posts["created_at"], posts["imported_at"]
    return int(((c >= pd.Timestamp(start)) & (c < stop) & (i <= at)).sum())


def gamma_event(f: Fetcher, slug: str) -> dict | None:
    """Gamma's event (rules text, legs) by slug; closed events are cached for good."""
    body = f.get(GAMMA_EVENTS, {"slug": slug}, f"gamma/{slug}.json", allow_404=True)
    if isinstance(body, list):
        return body[0] if body else None
    return body or None


# ------------------------------------------------------------------------------------ markets


_QUESTION_FILTER = ("(list_contains(m.tags, 'tweets-markets') OR m.question ILIKE '%tweets%' "
                    "OR m.question ILIKE '%Truth Social posts%' OR m.question ILIKE '% posts from %')")


def universe_from_store(store, *, min_volume: float = 0.0) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(markets, explorer price points) for the post-count range markets in an explorer store:
    the explorer's universe (resolved, binary, known Yes payout; recurring included) with
    slugs, parsed into specs. Points: every stored history point of their Yes tokens."""
    from pmidas.explorer import history

    sql = f"""
        WITH u AS ({history.universe(store, min_volume=min_volume, include_recurring=True, with_prices_only=False)})
        SELECT u.*, m.event_slug, m.series_slug, m.recurring_kind
        FROM u JOIN markets m ON m.condition_id = u.condition_id
        WHERE {_QUESTION_FILTER}
    """
    raw = store.con.execute(sql).df()
    for c in ("start_time", "end_time", "closed_time"):
        raw[c] = pd.to_datetime(raw[c], utc=True)
    mk = with_specs(raw)
    unmatched = raw[~raw["condition_id"].isin(set(mk["condition_id"]))].copy()
    unmatched["motivo"] = [unmatched_reason(q) for q in unmatched["question"]]
    mk.attrs["sin_emparejar"] = unmatched[["condition_id", "question", "event_slug", "end_time", "volume_usd", "motivo"]]
    ids = pd.DataFrame({"token_id": mk["token_id"].astype(str)})
    store.con.register("_posts_tokens", ids)
    try:
        pts = store.con.execute("SELECT token_id, ts, price, bucket_seconds FROM prices "
                                "WHERE token_id IN (SELECT token_id FROM _posts_tokens)").df()
    finally:
        store.con.unregister("_posts_tokens")
    pts["ts"] = pd.to_datetime(pts["ts"], utc=True)
    return mk, pts


def unmatched_reason(question: str) -> str:
    """Why a market the tag or text filter caught is not a post-count range of a tracked account."""
    q = question or ""
    if not re.match(r"^Will ", q):
        return "otro formato"
    if _USER_RE.match(q) is None:
        return "cuenta que XTracker no sigue" if re.search(r" (?:post|tweet) ", q) else "otro formato"
    if '"' in q or "“" in q:
        return "mención de una palabra, no un conteo"
    return "rango o ventana sin leer"


def load_universe(*, refresh: bool = False, cache: Path = CACHE_DIR) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Markets and explorer price points, from the cache or (refresh) from a read-only snapshot
    of the explorer store, closed again at once."""
    mpath, ppath = cache / "universe.parquet", cache / "explorer_prices.parquet"
    if not refresh and mpath.exists() and ppath.exists():
        mk, pts = pd.read_parquet(mpath), pd.read_parquet(ppath)
        for c in ("start_time", "end_time", "closed_time", "window_start", "window_end"):
            mk[c] = pd.to_datetime(mk[c], utc=True)
        pts["ts"] = pd.to_datetime(pts["ts"], utc=True)
        return mk, pts
    from pmidas.explorer.snapshot import open_for_reading

    store = open_for_reading()
    try:
        mk, pts = universe_from_store(store)
        mk["snapshot_time"] = store.snapshot_time
    finally:
        store.close()
    cache.mkdir(parents=True, exist_ok=True)
    unmatched = mk.attrs.pop("sin_emparejar", None)
    if unmatched is not None:
        unmatched.to_csv(cache / "sin_emparejar.csv", index=False, encoding="utf-8")
    for df, path in ((mk, mpath), (pts, ppath)):
        tmp = path.with_name(path.name + ".tmp")
        df.to_parquet(tmp, index=False)
        tmp.replace(path)
    log.info("Universo de conteos: %d mercados, %d puntos de precio del explorador", len(mk), len(pts))
    return mk, pts


def users(f: Fetcher, *, max_age_hours: float | None = 24.0) -> dict[str, dict[str, Any]]:
    """Tracked accounts: platform, when the tracker started following them (`registered`), its
    last sync and sync error. Earlier posts in the API were backfilled, not seen live."""
    body = f.get(f"{XTRACKER}/api/users", {}, "xtracker/users.json", max_age_hours=max_age_hours) or {}
    out = {}
    for u in body.get("data") or []:
        out[str(u.get("handle"))] = {
            "platform": u.get("platform"), "registered": pd.Timestamp(u.get("createdAt")),
            "last_sync": pd.Timestamp(u["lastSync"]) if u.get("lastSync") else None,
            "last_sync_error": u.get("lastSyncError"), "posts": (u.get("_count") or {}).get("posts"),
        }
    return out


def live_since(info: dict[str, dict[str, Any]], margin: timedelta = timedelta(days=7)) -> dict[str, pd.Timestamp]:
    """First time each account has a week of live tracking behind it."""
    return {h: v["registered"] + margin for h, v in info.items() if v.get("registered") is not None}


def covered(markets: pd.DataFrame, since: dict[str, pd.Timestamp]) -> np.ndarray:
    """Markets whose whole window lies in the tracker's live period of the account (and a week
    after it began): before that the API holds backfilled posts with no point-in-time import."""
    first = markets["user"].map(lambda u: since.get(u))
    ok = first.notna().to_numpy()
    out = np.zeros(len(markets), dtype=bool)
    ws = markets["window_start"].to_numpy()
    out[ok] = ws[ok] >= pd.to_datetime(first[ok], utc=True).to_numpy()
    return out


def settled(markets: pd.DataFrame, margin: timedelta = timedelta(hours=24)) -> np.ndarray:
    """Windows that ended a day before the copy was taken (its newest close). In a window still
    open then, the copy holds only the legs resolved early, i.e. the ones the count had already
    passed: keeping them would pick rows by their outcome."""
    asof = pd.to_datetime(markets["closed_time"], utc=True).max()
    return (markets["window_end"] <= asof - margin).to_numpy()
