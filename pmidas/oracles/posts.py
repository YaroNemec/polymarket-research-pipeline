"""Oracle `posts.conteo`: Polymarket's post-count range markets ("Will Elon Musk post 400-419
tweets from December 5 to December 12, 2026?", "Donald Trump # Truth Social posts ...") from
XTracker, the tracker they resolve on.

At a decision the oracle counts the posts the tracker had imported by then and adds a negative
binomial for the rest of the window (posts_model). Point in time, as in the crypto oracle: a
history point's price is the market at its timestamp ts but is known only at the end of its
bucket, so each row uses the count known at ts (as_of = ts <= t) and p_market is still the one
rule's price at t (history.prices_at). Comparing a fresh count with a price hours old would
invent an edge nobody could trade.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from pmidas.explorer import history
from pmidas.fsutil import write_json_atomic
from pmidas.models import Forecast, Market
from pmidas.oracles import posts_data as D
from pmidas.oracles import posts_model as M
from pmidas.oracles.base import FRAME_COLUMNS
from pmidas.oracles.politica_data import Fetcher
from pmidas.oracles.prices import FetchedHistory

__all__ = ["ORACLE", "PostsOracle", "build_frame", "decisions", "load_config", "market_points", "user_models"]

log = logging.getLogger(__name__)

NAME, VERSION = "posts.conteo", "1"
CONFIG_FILE = "modelo.json"
MIN_LEFT_H = 2.0  # nothing in the last two hours: that is a latency game
STALE_H = 24.0  # live: no forecast when the account's last import or sync is older than this
EXTRA = ["h", "user", "window_id", "window_kind", "window_start", "window_end", "low", "high", "partial", "mu", "alpha", "tau_h", "price_age_h",
         "zpos", "leg_pos", "leg_role", "dark_h", "stable", "coherent", "event_slug"]


def load_config(cache: Path = D.CACHE_DIR) -> M.RateConfig:
    """The rate rule chosen on the discovery period (posts_report), or the simplest default."""
    path = cache / CONFIG_FILE
    if not path.exists():
        return M.RateConfig(7.0, "flat")
    data = json.loads(path.read_text(encoding="utf-8"))
    return M.RateConfig(float(data["k_days"]), str(data["profile"]), short_days=float(data.get("short_days", 0.0)),
                        short_w=float(data.get("short_w", 0.0)))


def save_config(cfg: M.RateConfig, extra: dict[str, Any], cache: Path = D.CACHE_DIR) -> None:
    write_json_atomic(cache / CONFIG_FILE, {"k_days": cfg.k_days, "profile": cfg.profile, "short_days": cfg.short_days,
                                            "short_w": cfg.short_w, "regla": cfg.label, **extra})


def _hours(series: pd.Series) -> np.ndarray:
    return ((pd.to_datetime(series, utc=True) - pd.Timestamp(0, tz="UTC")) / pd.Timedelta(hours=1)).to_numpy(dtype=float)


def user_models(posts: dict[str, pd.DataFrame], info: dict[str, dict[str, Any]]) -> dict[str, M.UserPosts]:
    """UserPosts per account, with the platform's import times as the tracker's sign of life."""
    by_platform: dict[str, list[np.ndarray]] = {}
    for u, p in posts.items():
        by_platform.setdefault(D.PLATFORM.get(u, "X"), []).append(_hours(p["imported_at"]))
    out = {}
    for u, p in posts.items():
        reg = (info.get(u) or {}).get("registered")
        frontier = np.concatenate(by_platform[D.PLATFORM.get(u, "X")])
        out[u] = M.UserPosts(p, frontier=frontier, live_since=M.hours(reg) if reg is not None else None)
    return out


def market_points(markets: pd.DataFrame, explorer_points: pd.DataFrame, path: Path | None) -> pd.DataFrame:
    """Yes-token history points: the explorer's copy, else our PriceCache (one source per token,
    so the availability rule never sees duplicated buckets). A busy cache is skipped."""
    have = set(explorer_points["token_id"].astype(str))
    own = pd.DataFrame(columns=["token_id", "ts", "price", "bucket_seconds"])
    if path is not None and path.exists():
        import time

        import duckdb

        con = None
        for _ in range(600):  # a download opens the file a chunk at a time: catch a gap
            try:
                con = duckdb.connect(str(path), read_only=True)
                break
            except duckdb.IOException:
                time.sleep(0.1)
        if con is None:
            log.warning("La caché de precios está en uso; uso solo las historias del explorador.")
        else:
            try:
                own = con.execute("SELECT token_id, ts, price, bucket_seconds FROM prices").df()
            finally:
                con.close()
            own = own[~own["token_id"].astype(str).isin(have)]
    pts = pd.concat([explorer_points, own], ignore_index=True)
    pts["ts"] = pd.to_datetime(pts["ts"], utc=True)
    return pts[pts["token_id"].astype(str).isin(set(markets["token_id"].astype(str)))].reset_index(drop=True)


def decisions(markets: pd.DataFrame) -> pd.DataFrame:
    """One row per (leg, decision time) at fixed fractions of its window, only while the leg is
    open at t and at least MIN_LEFT_H before the window's end."""
    parts = []
    for wid, g in markets.groupby("window_id", sort=False):
        ws, we, kind = g["window_start"].iloc[0], g["window_end"].iloc[0], g["window_kind"].iloc[0]
        for lab, th in M.decision_offsets(M.hours(ws), M.hours(we), kind):
            t = pd.Timestamp(th * 3600.0, unit="s", tz="UTC").round("s")
            if (we - t) < pd.Timedelta(hours=MIN_LEFT_H):
                continue
            parts.append(g.assign(h=lab, t=t))
    if not parts:
        return markets.iloc[:0].assign(h="", t=pd.NaT)
    d = pd.concat(parts, ignore_index=True)
    return d[(d["t"] < d["closed_time"]) & (d["start_time"].isna() | (d["start_time"] < d["t"]))].reset_index(drop=True)


def _prices(dec: pd.DataFrame, points: pd.DataFrame, markets: pd.DataFrame) -> pd.DataFrame:
    """p_market by the one rule (prices_at at t) and the timestamp ts of that point."""
    with FetchedHistory(points, markets[["condition_id", "token_id", "closed_time"]]) as fh:
        got = fh.prices_at(dec[["token_id", "t"]])
        tp = history.tradable_points(fh, dec["token_id"].astype(str).unique().tolist())  # type: ignore[arg-type]
    out = dec.assign(p_market=got["price"].to_numpy(), available_at=got["available_at"].to_numpy())
    out["available_at"] = pd.to_datetime(out["available_at"], utc=True)
    tp = tp[["token_id", "available_at", "ts"]].drop_duplicates(["token_id", "available_at"])
    out = out.merge(tp, on=["token_id", "available_at"], how="left")
    return out.rename(columns={"ts": "price_ts"})


def _oracle_columns(df: pd.DataFrame, models: dict[str, M.UserPosts], fits: dict[str, M.DispersionFit],
                    cfg: M.RateConfig) -> pd.DataFrame:
    """partial, mu, alpha and p_oracle per row, computed once per (window, as_of)."""
    cols: dict[str, list[float]] = {k: [] for k in ("partial", "mu", "alpha", "p_oracle", "sd", "dark_h")}
    cache: dict[tuple[str, float], tuple[int, float, float, float]] = {}
    for u, wid, ws, we, at, lo, hi in zip(df["user"], df["window_id"], df["window_start"], df["window_end"],
                                          df["as_of"], df["low"], df["high"]):
        key = (wid, at.value)
        if key not in cache:
            up, a, e = models[u], M.hours(at), M.hours(we)
            partial = up.count(M.hours(ws), e, a)
            mu = M.expected_remaining(up, a, e, cfg)
            c0, c1 = fits[u].at(a)
            cache[key] = (partial, mu, float(M.alpha_of(e - a, c0, c1)), a - up.seen_until(a))
        partial, mu, alpha, dark = cache[key]
        p = math.nan if not math.isfinite(mu) else float(M.range_probs(partial, mu, alpha, [lo], [hi])[0])
        for k, v in (("partial", partial), ("mu", mu), ("alpha", alpha), ("p_oracle", p),
                     ("sd", math.sqrt(mu + alpha * mu * mu) if math.isfinite(mu) else math.nan), ("dark_h", dark)):
            cols[k].append(v)
    return df.assign(**cols)


def build_frame(markets: pd.DataFrame, points: pd.DataFrame, models: dict[str, M.UserPosts], cfg: M.RateConfig,
                *, quality: bool = True, as_of_rule: str = "price_ts") -> pd.DataFrame:
    """Backtest rows (FRAME_COLUMNS plus EXTRA). Legs already decided at as_of (the count is past
    their top) are dropped and counted; `quality` keeps only stable, coherent market prices
    (cripto.quality_flags: set from the market's own histories, blind to the oracle).
    `as_of_rule` "price_ts" (the honest one) counts posts at the price's own timestamp; "t"
    counts them at the decision time and exists only to show the stale-price artifact."""
    from pmidas.oracles.cripto import quality_flags

    dec = decisions(markets)
    counts: dict[str, int] = {"decisiones": int(len(dec))}
    if dec.empty:
        return dec
    df = _prices(dec, points, markets)
    df = df[np.isfinite(df["p_market"].to_numpy(dtype=float)) & df["price_ts"].notna()].copy()
    counts["con_precio"] = int(len(df))
    df["as_of"] = df["price_ts"] if as_of_rule == "price_ts" else df["t"]
    fits = {u: M.DispersionFit(M.samples(up, cfg)) for u, up in models.items() if u in set(df["user"])}
    df = _oracle_columns(df, models, fits, cfg)
    df = df[np.isfinite(df["p_oracle"].to_numpy(dtype=float))].copy()
    decided = df["partial"] > df["high"]
    counts["ya_decididas"] = int(decided.sum())
    df = df[~decided].copy()
    df = quality_flags(df.assign(kind="range", verb="", lo=df["low"], event_id=df["window_id"]), points)
    counts["inestables"], counts["incoherentes"] = int((~df["stable"]).sum()), int((~df["coherent"]).sum())
    if quality:
        df = df[df["stable"] & df["coherent"]].copy()
    counts["filas"] = int(len(df))
    mid = np.where(df["high"] >= D.INF, df["low"], np.where(df["low"] <= 0, df["high"], (df["low"] + df["high"]) / 2))
    df["zpos"] = (mid - (df["partial"] + df["mu"])) / np.maximum(df["sd"], 1.0)
    df["leg_pos"] = pd.cut(df["zpos"], [-np.inf, -1.5, -0.5, 0.5, 1.5, np.inf],
                           labels=["cola_baja", "hombro_bajo", "centro", "hombro_alto", "cola_alta"]).astype(str)
    # role of the leg at this decision: holds the current count, the oracle's mode, the open top
    key = [df["window_id"], df["as_of"]]
    modal = df["p_oracle"] == df.groupby(key)["p_oracle"].transform("max")
    df["leg_role"] = np.select([(df["low"] <= df["partial"]) & (df["partial"] <= df["high"]), modal,
                                df["high"] >= D.INF], ["contiene_conteo", "modal", "techo_abierto"], "otra")
    df["tau_h"] = (df["window_end"] - df["as_of"]).dt.total_seconds() / 3600.0
    df["price_age_h"] = (df["t"] - df["as_of"]).dt.total_seconds() / 3600.0
    df["cluster"] = pd.factorize(df["window_id"])[0].astype(np.int64)
    df["oracle"], df["payout"] = NAME, df["payout_yes"].astype(float)
    df["fee_rate"], df["fee_exponent"] = df["taker_rate"].astype(float), df["fee_exponent"].fillna(1.0).astype(float)
    out = df[[*FRAME_COLUMNS, *EXTRA]].sort_values(["t", "condition_id"]).reset_index(drop=True)
    out.attrs["conteos"] = counts
    log.info("Marco: %s", counts)
    return out


# ------------------------------------------------------------------------------------ oracle


class PostsOracle:
    """Probabilities for XTracker post-count ranges (Elon Musk, Trump and the other tracked accounts)."""

    name = NAME
    version = VERSION
    description = ("Rangos de conteo de publicaciones (Elon Musk en X, Trump en Truth Social y las otras cuentas de "
                   "XTracker): conteo parcial del rastreador (por hora de registro) más una binomial negativa para "
                   "el resto de la ventana.")

    def __init__(self, cache: Path = D.CACHE_DIR) -> None:
        self.cache = cache
        self._memo: dict[tuple, tuple[M.UserPosts, M.DispersionFit]] = {}

    def applies(self, market: Market) -> bool:
        return len(market.outcomes) == 2 and D.parse_question(market.question, market.end_time) is not None

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        """Live forecast: one posts call per account and run (cached 15 min), the tracker's last
        sync as its sign of life, dispersion fitted on the account's settled synthetic windows."""
        spec = D.parse_question(market.question, market.end_time)
        if spec is None or len(market.outcomes) != 2:
            return []
        now = pd.Timestamp(as_of).tz_convert("UTC")
        if spec["window_end"] - now < pd.Timedelta(hours=MIN_LEFT_H) or now < spec["window_start"] - pd.Timedelta(days=14):
            return []
        cfg = load_config(self.cache)
        u = spec["user"]
        key = (u, now.floor("min"), cfg)
        if key not in self._memo:  # every leg of a window shares the account's data and fit
            self._memo = {key: self._live_model(u, now, cfg)}
        up, fit = self._memo[key]
        if up.seen_until(M.hours(now)) < M.hours(now) - STALE_H:
            return []  # the tracker stopped syncing this account: no partial count to lean on
        a, e = M.hours(now), M.hours(spec["window_end"])
        partial = up.count(M.hours(spec["window_start"]), e, a)
        mu = M.expected_remaining(up, a, e, cfg)
        if not math.isfinite(mu):
            return []
        c0, c1 = fit.at(a)
        alpha = float(M.alpha_of(e - a, c0, c1))
        p = float(M.range_probs(partial, mu, alpha, [spec["low"]], [spec["high"]])[0])
        note = f"{u}: {partial} contadas, faltan ~{mu:.0f} (alfa {alpha:.3f}), quedan {(e - a):.0f} h"
        until = (now + pd.Timedelta(hours=1)).to_pydatetime()
        yes, no = market.outcomes[0].token_id, market.outcomes[1].token_id
        return [Forecast(NAME, market.condition_id, yes, p, now.to_pydatetime(), until, version=VERSION, note=note),
                Forecast(NAME, market.condition_id, no, 1.0 - p, now.to_pydatetime(), until, version=VERSION, note=note)]

    def _live_model(self, u: str, now: pd.Timestamp, cfg: M.RateConfig) -> tuple[M.UserPosts, M.DispersionFit]:
        """The account's posts (cached full history plus one live call covering the last 45 days,
        or back to the end of the cached history if that is older) and its dispersion fit."""
        with Fetcher(self.cache) as f:
            info = D.users(f, max_age_hours=1.0)
            full = D.load_posts(f, u)
            since = min(now - pd.Timedelta(days=45), full["created_at"].max() if len(full) else now)
            posts = D.load_posts(f, u, since=since.to_pydatetime(), max_age_hours=0.25)
        posts = posts[posts["imported_at"] <= now]
        meta = info.get(u) or {}
        frontier = _hours(posts["imported_at"])
        if meta.get("last_sync") is not None and not meta.get("last_sync_error"):
            frontier = np.append(frontier, min(M.hours(meta["last_sync"]), M.hours(now)))
        reg = meta.get("registered")
        up = M.UserPosts(posts, frontier=frontier, live_since=M.hours(reg) if reg is not None else None)
        return up, M.DispersionFit(M.samples(up, cfg, until=M.hours(now)))

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        """Rows for windows ending in [since, until), from cached data (see posts_run).
        params: calidad ("1"/"0": keep only stable, coherent market prices; default 1)."""
        mk, pts = D.load_universe(cache=self.cache)
        with Fetcher(self.cache, offline=True) as f:
            info = D.users(f, max_age_hours=None)
            posts = {u: D.load_posts(f, u) for u in D.USERS}
        mk = mk[D.covered(mk, D.live_since(info)) & D.settled(mk)]
        mk = mk[(mk["window_end"] >= pd.Timestamp(since)) & (mk["window_end"] < pd.Timestamp(until))]
        quality = str(params.get("calidad", "1")) not in ("0", "false", "no")
        points = market_points(mk, pts, self.cache / "prices.duckdb")
        return build_frame(mk, points, user_models(posts, info), load_config(self.cache), quality=quality)


ORACLE = PostsOracle()
