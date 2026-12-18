"""The football oracle's backtest frame, point in time.

Steps: pair football-data matches with Polymarket events (futbol_names), give each of the
three markets of a matched event its outcome (H, D, A), place one decision per label `h`
("previa": when the pre-closing odds were collected; "cierre": at kickoff, with closing odds),
and read the market price known at that moment with the explorer's one availability rule
(history.prices_at on the explorer snapshot, or on our own PriceCache for the rest).
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from pmidas.explorer import history
from pmidas.oracles import futbol_data as D
from pmidas.oracles import futbol_model as M
from pmidas.oracles import futbol_names as N
from pmidas.oracles.base import FRAME_COLUMNS
from pmidas.oracles.prices import FetchedHistory

__all__ = ["LABELS", "MatchResult", "attach_prices", "decisions", "event_share_ok", "match_all", "outcome_rows"]

log = logging.getLogger(__name__)

POLY_START = pd.Timestamp("2025-11-30")  # first Polymarket match events in the store: 2025-12-01
LABELS = ("previa", "cierre")
PHASE = {"previa": "pre", "cierre": "cierre"}
MAX_KICKOFF_GAP = pd.Timedelta(minutes=30)


@dataclass(frozen=True)
class MatchResult:
    matches: pd.DataFrame  # football-data rows since POLY_START, event_id NaN when unmatched
    teams: pd.DataFrame  # learnt name table, one row per Polymarket name
    events: pd.DataFrame  # Polymarket events with `matched`


def match_all(odds: pd.DataFrame, markets: pd.DataFrame,
              aliases: dict[str, dict[str, str]] | None = None) -> MatchResult:
    aliases = N.ALIASES if aliases is None else aliases
    events = N.polymarket_events(markets)
    events["league"] = events["prefix"].map(D.prefix_to_league())
    events = events[events["league"].notna()].reset_index(drop=True)
    fd = odds[pd.to_datetime(odds["date"]) >= POLY_START]
    out, tabs = [], []
    for code in D.LEAGUES:
        f, e = fd[fd["league"] == code], events[events["league"] == code]
        if f.empty:
            continue
        tab = N.team_table(f, e, aliases=aliases.get(code))
        out.append(N.match_events(f, e, tab))
        tabs.append(tab.assign(league=code))
    matches = pd.concat(out, ignore_index=True) if out else pd.DataFrame()
    teams = pd.concat(tabs, ignore_index=True) if tabs else pd.DataFrame(columns=N.TABLE_COLUMNS)
    ev = events.drop(columns=["league"])
    matches = matches.merge(ev, on="event_id", how="left")
    events["matched"] = events["event_id"].isin(set(matches["event_id"].dropna()))
    return MatchResult(matches, teams, events)


def outcome_rows(matches: pd.DataFrame, markets: pd.DataFrame) -> pd.DataFrame:
    """One row per (matched match, outcome H/D/A) with its Polymarket market. `result_ok`:
    the market's payout agrees with football-data's result (a check of the pairing)."""
    m = matches[matches["event_id"].notna()]
    parts = []
    for o in M.OUTCOMES:
        pm_side = {"H": "A", "A": "H", "D": "D"}[o]
        cid = np.where(m["swapped"].astype(bool), m[f"cid_{pm_side}"], m[f"cid_{o}"])
        parts.append(m.assign(outcome=o, condition_id=cid))
    rows = pd.concat(parts, ignore_index=True)
    rows = rows[rows["condition_id"].notna()]
    cols = ["condition_id", "token_id", "question", "payout", "fee_rate", "fee_exponent", "start_time", "closed_time",
            "volume_usd", "neg_risk_id", "game_start_time", "explorer_prices", "fee_type"]
    rows = rows.merge(markets[cols], on="condition_id", how="inner")
    won = rows["result"] == rows["outcome"]
    rows["result_ok"] = np.where(rows["result"].isin(M.OUTCOMES), (rows["payout"] >= 0.5) == won, True)
    rows["group"] = rows["league"].map(lambda c: D.LEAGUES[c].group)
    return rows.reset_index(drop=True)


def event_share_ok(event_id: object, share: float) -> bool:
    """Deterministic sample of events by a hash of their id (never by outcome or price)."""
    h = int(hashlib.md5(str(event_id).encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return h < share


def decisions(rows: pd.DataFrame, label: str, source: str, method: str) -> pd.DataFrame:
    """Decision rows for one label with as_of, t and p_oracle (plus p_pinnacle as a diagnostic).
    Kept only when the market was open at t: start_time < t < closed_time, and for "previa"
    t before kickoff."""
    phase = PHASE[label]
    kickoff = pd.to_datetime(rows["game_start_time"], utc=True)
    if label == "previa":
        as_of = M.collection_times(rows["date"]).set_axis(rows.index)
    else:
        as_of = kickoff
    out = rows.assign(h=label, as_of=as_of, t=as_of, kickoff=kickoff)
    probs, used = M.probabilities(out, source, method, phase)
    pin = M.devig(M.odds_matrix(out, "PS", phase), method)
    idx = out["outcome"].map({o: i for i, o in enumerate(M.OUTCOMES)}).to_numpy()
    out["p_oracle"] = probs[np.arange(len(out)), idx]
    out["p_pinnacle"] = pin[np.arange(len(out)), idx]
    out["fuente"] = used
    start = pd.to_datetime(out["start_time"], utc=True)
    keep = np.isfinite(out["p_oracle"].to_numpy(dtype=float))
    # Both sources must agree on the kickoff (0.4% do not: rescheduled games), or neither the
    # collection rule nor "closing = at kickoff" can be trusted.
    gap = (out["kickoff"] - pd.to_datetime(out["kickoff_fd"], utc=True)).abs()
    keep &= (gap <= MAX_KICKOFF_GAP).to_numpy()
    keep &= (out["t"] < pd.to_datetime(out["closed_time"], utc=True)).to_numpy()
    keep &= (start.isna() | (start < out["t"])).to_numpy()
    if label == "previa":
        keep &= (out["t"] < out["kickoff"]).to_numpy()
    return out[keep].reset_index(drop=True)


def attach_prices(dec: pd.DataFrame, cache_path: Path | None = None, store=None) -> pd.DataFrame:
    """p_market = last tradable price known at t (history.prices_at), from the explorer store
    for tokens it holds and from our PriceCache for the rest. Rows without one get NaN."""
    dec = dec.reset_index(drop=True)
    price, age = np.full(len(dec), np.nan), np.full(len(dec), np.nan)
    avail = pd.Series(pd.NaT, index=dec.index, dtype="datetime64[ns, UTC]")
    exp = dec["explorer_prices"].astype(bool).to_numpy()

    def put(mask: np.ndarray, got: pd.DataFrame) -> None:
        price[mask] = got["price"].to_numpy(dtype=float)
        age[mask] = got["age_hours"].to_numpy(dtype=float)
        avail[mask] = pd.to_datetime(got["available_at"], utc=True).to_numpy()

    if exp.any() and store is not None:
        put(exp, history.prices_at(store, dec.loc[exp, ["token_id", "t"]]))
    rest = ~exp
    if rest.any():
        pts = cached_points(cache_path or D.FUTBOL_DIR / "prices.duckdb", dec.loc[rest, "token_id"])
        mk = dec.loc[rest, ["condition_id", "token_id", "closed_time"]].drop_duplicates("token_id")
        with FetchedHistory(pts, mk) as h:
            put(rest, h.prices_at(dec.loc[rest, ["token_id", "t"]]))
    return dec.assign(p_market=price, price_available_at=avail, price_age_h=age)


def cached_points(path: Path, token_ids: pd.Series) -> pd.DataFrame:
    """Price points of these tokens from a PriceCache file, read only (a fetch job may own the
    file for a while: retry)."""
    import time

    import duckdb

    empty = pd.DataFrame({"token_id": pd.Series(dtype=str), "ts": pd.Series(dtype="datetime64[ns, UTC]"),
                          "price": pd.Series(dtype=float), "bucket_seconds": pd.Series(dtype=int)})
    if not Path(path).exists():
        return empty
    ids = pd.DataFrame({"token_id": pd.unique(token_ids.astype(str))})
    for attempt in range(60):
        try:
            con = duckdb.connect(str(path), read_only=True)
            break
        except duckdb.IOException:
            time.sleep(5)
    else:
        raise RuntimeError(f"{path} sigue ocupado por otro proceso")
    try:
        con.register("_ids", ids)
        df = con.execute("SELECT token_id, ts, price, bucket_seconds FROM prices "
                         "WHERE token_id IN (SELECT token_id FROM _ids) ORDER BY token_id, ts").df()
    finally:
        con.close()
    if len(df):
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
    return df if len(df) else empty


def to_frame(dec: pd.DataFrame, oracle_name: str) -> pd.DataFrame:
    """FRAME_COLUMNS (+ extras) for rows that have a market price, with event clusters."""
    df = dec[np.isfinite(dec["p_market"].to_numpy(dtype=float))].copy()
    df["oracle"] = oracle_name
    df["cluster"] = history.cluster_ids(df["event_id"], df["neg_risk_id"], df["condition_id"])
    df["p_oracle"] = df["p_oracle"].clip(0.0, 1.0)
    extras = ["h", "league", "group", "outcome", "fuente", "p_pinnacle", "kickoff", "price_age_h", "swapped",
              "event_id", "result_ok", "fee_type", "home_fd", "away_fd"]
    cols = list(FRAME_COLUMNS) + [c for c in extras if c in df.columns]
    for c in ("as_of", "t", "start_time", "closed_time", "kickoff"):
        df[c] = pd.to_datetime(df[c], utc=True)
    return df[cols].sort_values(["h", "t", "condition_id"]).reset_index(drop=True)

