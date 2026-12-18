"""Oracle `cripto.umbral`: Polymarket crypto price-threshold markets from Binance spot and
volatility (Deribit DVOL for BTC and ETH, realized volatility otherwise).

Covers "above $X on <date>" (and the "less than" / "between" range buckets), resolved by the
Binance 1-minute close at 12:00 ET, and the "reach / dip to $X" touch markets (a day, a week,
a month, or until a date), resolved by any 1-minute high or low in the window. "Up or Down"
markets are not covered, nor decisions under 12 hours from the end: that is a latency game.

Point in time, and why the forecast is dated at the market price's own timestamp: a history
point's price is the market at its timestamp ts (checked against Binance spot: changes agree
best at lag 0), but the explorer's rule treats it as known only at the end of its bucket (3 h,
12 h in older histories). Forecasting with spot at the decision time t would compare fresh spot
with a price hours old and invent an edge no one could trade. So each row uses only spot,
volatility and running extremes known at ts (as_of = ts <= t): oracle and market see the same
moment, and p_market is still the one rule's price (history.prices_at at t).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd

from pmidas.explorer import history
from pmidas.fsutil import write_json_atomic
from pmidas.models import Forecast, Market
from pmidas.oracles import cripto_data as D
from pmidas.oracles import cripto_model as M
from pmidas.oracles.base import FRAME_COLUMNS
from pmidas.oracles.cripto_specs import COINS, ET, kind_family, spec_for
from pmidas.oracles.prices import FetchedHistory

__all__ = ["HORIZONS", "ORACLE", "CriptoOracle", "build_frame", "fit_and_save", "load_params", "market_points"]

log = logging.getLogger(__name__)

NAME, VERSION = "cripto.umbral", "1"
HORIZONS: dict[str, timedelta] = {"21d": timedelta(days=21), "7d": timedelta(days=7), "3d": timedelta(days=3),
                                  "1d": timedelta(days=1), "12h": timedelta(hours=12)}
MIN_LEFT = timedelta(hours=6)  # never closer to the end: latency game
PARAMS_FILE = "params.json"
# Market-price quality (quality_flags): set from how the midpoint histories behave (phantom
# 0.50 points of one-sided books), never tuned on oracle results.
MAX_JUMP, MAX_SUM, MONO_TOL = 0.20, 1.10, 0.03
PHANTOM_BAND = (0.40, 0.60)  # where the midpoint of a book with one empty side lands


# ------------------------------------------------------------------------------------ inputs


def _vol_inputs(code: str, cache: Path) -> tuple[pd.DataFrame, dict[str, pd.Series]]:
    """Hourly candles of a coin and its volatility series by source, indexed by known_at."""
    kl = D.klines(code, cache)
    vols = {"rv": M.realized_vol(kl)}
    cur = COINS[code].dvol
    if cur:
        dv = D.dvol_series(cur, cache)
        if len(dv):
            vols["dvol"] = pd.Series(dv["vol"].to_numpy(), index=dv["known_at"])
    return kl, vols


def _at(series: pd.Series, when: pd.Series) -> np.ndarray:
    """series value known at each time (last index <= time)."""
    s = series.dropna()
    return M._asof(pd.Series(s.index), s.to_numpy(), when)


def fit_and_save(until: datetime, *, cache: Path = D.CACHE_DIR, codes: tuple[str, ...] | None = None) -> M.Params:
    """Fit the hour-of-week profile and (k, nu) on Binance data and windows that end before
    `until`, and store them in params.json."""
    codes = codes or tuple(COINS)
    series = {}
    for code in codes:
        kl, vols = _vol_inputs(code, cache)
        if len(kl) < 1000:
            continue
        known = kl["known_at"]
        series[code] = (kl, {src: _at(v, known) for src, v in vols.items()})
    params = M.fit_params(series, pd.Timestamp(until))
    path = cache / PARAMS_FILE
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data = {**old, "modelo": params.to_json()}
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, data)
    return params


def load_params(cache: Path = D.CACHE_DIR) -> tuple[M.Params, dict[str, str]]:
    """(fitted model, volatility source per coin chosen on the discovery period)."""
    path = cache / PARAMS_FILE
    if not path.exists():
        raise FileNotFoundError(f"falta {path}: corre `python -m pmidas.oracles.cripto_run ajustar`")
    data = json.loads(path.read_text(encoding="utf-8"))
    return M.Params.from_json(data["modelo"]), dict(data.get("fuente", {}))


def save_source_choice(choice: Mapping[str, str], cache: Path = D.CACHE_DIR) -> None:
    path = cache / PARAMS_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    data["fuente"] = dict(choice)
    write_json_atomic(path, data)


def market_points(markets: pd.DataFrame, explorer_points: pd.DataFrame, cache: Path = D.CACHE_DIR) -> pd.DataFrame:
    """History points of the markets' Yes tokens: the explorer's copy, else our PriceCache.
    One source per token, so the availability rule never sees duplicated buckets."""
    have = set(explorer_points["token_id"].astype(str))
    own = pd.DataFrame(columns=["token_id", "ts", "price", "bucket_seconds"])
    path = cache / "prices.duckdb"
    if path.exists():
        import duckdb

        try:
            con = duckdb.connect(str(path), read_only=True)
        except duckdb.IOException:  # a download (cripto_run precios) holds it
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


# ------------------------------------------------------------------------------------- frame


def decisions(markets: pd.DataFrame, horizons: Mapping[str, timedelta] = HORIZONS) -> pd.DataFrame:
    """One row per (market, horizon) at t = end_time - horizon, only while the market is open."""
    rows = []
    for h, dt in horizons.items():
        if dt < MIN_LEFT:
            continue
        d = markets.assign(h=h, t=markets["end_time"] - pd.Timedelta(dt))
        rows.append(d[(d["t"] < d["closed_time"]) & (d["start_time"].isna() | (d["start_time"] < d["t"]))])
    return pd.concat(rows, ignore_index=True) if rows else markets.iloc[:0].assign(h="", t=pd.NaT)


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


def quality_flags(df: pd.DataFrame, points: pd.DataFrame, *, max_jump: float = MAX_JUMP, max_sum: float = MAX_SUM,
                  tol: float = MONO_TOL) -> pd.DataFrame:
    """Flags on the market's own prices, known at t and blind to the oracle.

    History points are book midpoints: when one side of a thin book is empty the point jumps to
    about 0.50 and back (a phantom no one could trade). `stable`: the price is within
    `max_jump` of the token's previous point (itself at most a day older) and the token did
    not flicker in the day up to it: no jump above `max_jump` each way (a side of the book
    appearing and vanishing), and no such leap into PHANTOM_BAND while the price is still
    there (a run of phantom points). `coherent`: the event's prices at this decision hang
    together: range buckets sum to at most `max_sum` (a subset of the buckets, so only the
    upper bound can be checked) and nested strikes are monotone within `tol` (above and reach
    fall with the strike, dip rises)."""
    pts = points[points["bucket_seconds"] > 0].drop_duplicates(["token_id", "ts"]).sort_values(["token_id", "ts"])
    g = pts.groupby("token_id")
    pts = pts.assign(prev_price=g["price"].shift(), prev_ts=g["ts"].shift())
    jump = (pts["price"] - pts["prev_price"]).fillna(0.0)
    mid = pts["price"].between(*PHANTOM_BAND)
    pts["_up"], pts["_down"] = (jump > max_jump).astype(float), (jump < -max_jump).astype(float)
    pts["_into"] = ((jump.abs() > max_jump) & mid).astype(float)  # a leap into the empty-book band
    roll = (pts.set_index("ts").groupby("token_id")[["_up", "_down", "_into"]].rolling("24h").max()
            .reset_index().rename(columns={"_up": "up24", "_down": "down24", "_into": "into24"}))
    pts = pts.merge(roll, on=["token_id", "ts"], how="left")
    pts["flicker"] = ((pts["up24"] > 0) & (pts["down24"] > 0)) | ((pts["into24"] > 0) & mid)
    out = df.merge(pts[["token_id", "ts", "prev_price", "prev_ts", "flicker"]].rename(columns={"ts": "price_ts"}),
                   on=["token_id", "price_ts"], how="left")
    near = (out["price_ts"] - out["prev_ts"]) <= pd.Timedelta(days=1)
    small = (out["p_market"] - out["prev_price"]).abs() <= max_jump
    out["stable"] = (near & small & ~out["flicker"].fillna(True).astype(bool)).to_numpy()

    def coherent(g: pd.DataFrame) -> bool:
        kinds = set(g["kind"])
        if kinds & {"range", "below"}:
            return bool(g["p_market"].sum() <= max_sum)
        for kind, sign in (("above", -1.0), ("touch_up", -1.0), ("touch_down", 1.0)):
            s = g[(g["kind"] == kind) & (g["verb"] != "hit")].sort_values("lo")
            if len(s) > 1 and (sign * np.diff(s["p_market"].to_numpy()) < -tol).any():
                return False
        return True

    ev = out["event_id"].astype(object).where(out["event_id"].notna(), out["condition_id"]).astype(str)
    out["_ev"] = ev.to_numpy()
    ok = {key: coherent(g) for key, g in out.groupby(["_ev", "h"], sort=False)}
    out["coherent"] = [ok[k] for k in zip(out["_ev"], out["h"])]
    return out.drop(columns=["prev_price", "prev_ts", "flicker", "_ev"])


def oracle_inputs(rows: pd.DataFrame, cache: Path = D.CACHE_DIR) -> pd.DataFrame:
    """Spot, running extremes since the window opened, spot when it opened, and volatility by
    source, all as known at `as_of`."""
    parts = []
    for code, g in rows.groupby("coin", sort=False):
        kl, vols = _vol_inputs(str(code), cache)
        g = g.copy()
        if kl.empty:
            g["spot"] = np.nan
            parts.append(g)
            continue
        spot, hi, lo = M.spot_and_extremes(kl, g["as_of"], g["window_start"])
        g["spot"], g["run_high"], g["run_low"] = spot, hi, lo
        g["spot_open"] = M._asof(kl["known_at"], kl["close"].to_numpy(), g["window_start"])
        for src, v in vols.items():
            g[f"vol_{src}"] = _at(v, g["as_of"])
        parts.append(g)
    return pd.concat(parts, ignore_index=True)


def build_frame(markets: pd.DataFrame, points: pd.DataFrame, params: M.Params, *,
                horizons: Mapping[str, timedelta] = HORIZONS, cache: Path = D.CACHE_DIR,
                as_of_rule: str = "price_ts", quality: bool = True) -> pd.DataFrame:
    """Backtest rows with p_oracle for every volatility source (p_rv, p_dvol). `as_of_rule`
    "price_ts" (the honest one) dates the forecast at the market price's timestamp; "t" uses
    spot at the decision time and exists only to show the stale-price artifact. `quality`
    keeps only stable, coherent market prices (quality_flags); counts go to frame.attrs."""
    dec = decisions(markets, horizons)
    if dec.empty:
        return dec
    df = _prices(dec, points, markets)
    df = df[np.isfinite(df["p_market"].to_numpy(dtype=float)) & df["price_ts"].notna()].copy()
    df = quality_flags(df, points)
    counts = {"decisiones_con_precio": int(len(df)), "inestables": int((~df["stable"]).sum()),
              "incoherentes": int((~df["coherent"]).sum()),
              "descartadas_calidad": int((~(df["stable"] & df["coherent"])).sum()) if quality else 0}
    if quality:
        df = df[df["stable"] & df["coherent"]].copy()
    df["as_of"] = df["price_ts"] if as_of_rule == "price_ts" else df["t"]
    df = oracle_inputs(df, cache)
    # "hit $X" names no direction: below the price when the window opened means a dip.
    flip = (df["verb"] == "hit") & (df["lo"] < df["spot_open"])
    df.loc[flip, "kind"] = "touch_down"
    df["tau_h"] = (df["end_time"] - df["as_of"]).dt.total_seconds() / 3600.0
    up, down = df["kind"] == "touch_up", df["kind"] == "touch_down"
    decided = (up & (df["run_high"] >= df["lo"])) | (down & (df["run_low"] <= df["lo"]))
    n_dec = int(decided.sum())
    df = df[~decided & df["spot"].notna() & (df["tau_h"] > 0)].copy()
    df["var_factor"] = M.variance_factor(df["as_of"], df["end_time"], params.season)
    for src in ("rv", "dvol"):
        col = f"vol_{src}"
        if col not in df:
            df[f"p_{src}"] = np.nan
            continue
        ok = df[col].notna().to_numpy()
        p = np.full(len(df), np.nan)
        p[ok] = M.prob(df["kind"].to_numpy()[ok], df["lo"].to_numpy()[ok], df["hi"].to_numpy()[ok],
                       df["spot"].to_numpy()[ok], df[col].to_numpy()[ok], df["tau_h"].to_numpy()[ok],
                       np.full(ok.sum(), src, dtype=object), params, df["var_factor"].to_numpy()[ok])
        df[f"p_{src}"] = p
    df["cluster"] = history.cluster_ids(df["event_id"], df["neg_risk_id"], df["condition_id"])
    df["date_cluster"] = df["end_time"].dt.tz_convert(ET).dt.strftime("%Y-%m-%d")
    df["family"] = [kind_family(k, v) for k, v in zip(df["kind"], df["verb"])]
    df["oracle"], df["payout"] = NAME, df["payout_yes"].astype(float)
    df["fee_rate"] = df["taker_rate"].astype(float)
    df["price_age_h"] = (df["t"] - df["as_of"]).dt.total_seconds() / 3600.0
    counts["ya_decididas"] = n_dec
    log.info("Filas: %d; %s", len(df), counts)
    extra = ["h", "coin", "kind", "family", "window", "lo", "hi", "end_time", "spot", "tau_h", "var_factor", "vol_rv",
             "vol_dvol",
             "p_rv", "p_dvol", "date_cluster", "price_age_h", "event_slug", "event_id"]
    for c in extra:
        if c not in df:
            df[c] = np.nan
    df["p_oracle"] = df["p_rv"]
    out = df[[*FRAME_COLUMNS, *extra]].sort_values(["t", "condition_id"]).reset_index(drop=True)
    out.attrs["conteos"] = counts
    return out


def apply_source(frame: pd.DataFrame, choice: Mapping[str, str]) -> pd.DataFrame:
    """p_oracle from the source chosen per coin (default rv); rows without it are dropped."""
    src = frame["coin"].map(lambda c: choice.get(str(c), "rv"))
    p = np.where(src == "dvol", frame["p_dvol"], frame["p_rv"])
    out = frame.assign(p_oracle=p, source=src.to_numpy())
    return out[np.isfinite(out["p_oracle"].to_numpy(dtype=float))].reset_index(drop=True)


# ------------------------------------------------------------------------------------ oracle


class CriptoOracle:
    """Probabilities for Polymarket crypto price thresholds (above, ranges, touch)."""

    name = NAME
    version = VERSION
    description = ("Umbrales de precio cripto (BTC, ETH, SOL, XRP y otras): «por encima de $X», rangos y «toca "
                   "$X», con spot de Binance y volatilidad de Deribit DVOL o realizada; cola gruesa ajustada antes "
                   "del corte.")

    def __init__(self, cache: Path = D.CACHE_DIR) -> None:
        self.cache = cache

    def applies(self, market: Market) -> bool:
        q = market.question or ""
        if market.end_time is None or spec_for(q, market.end_time, market.start_time) is None:
            return False
        return len(market.outcomes) == 2

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        """Live forecast from the newest closed Binance candle and volatility known at `as_of`."""
        if not self.applies(market) or market.end_time is None:
            return []
        spec, w0 = spec_for(market.question, market.end_time, market.start_time)  # type: ignore[misc]
        end = pd.Timestamp(market.end_time).tz_convert("UTC")
        now = pd.Timestamp(as_of).tz_convert("UTC")
        if end - now < pd.Timedelta(MIN_LEFT):
            return []
        params, choice = load_params(self.cache)
        with D.research_client() as http:
            D.ensure_klines(spec.coin, (min(w0, now) - pd.Timedelta(days=35)).to_pydatetime(), now.to_pydatetime(),
                            http=http, cache=self.cache)
            if COINS[spec.coin].dvol:
                D.ensure_dvol(COINS[spec.coin].dvol, (now - pd.Timedelta(days=2)).to_pydatetime(),
                              now.to_pydatetime(), http=http, cache=self.cache)
        row = pd.DataFrame({"coin": [spec.coin], "as_of": [now], "window_start": [w0]})
        x = oracle_inputs(row, self.cache).iloc[0]
        kind = spec.kind
        if spec.verb == "hit" and spec.lo < x["spot_open"]:
            kind = "touch_down"
        if (kind == "touch_up" and x["run_high"] >= spec.lo) or (kind == "touch_down" and x["run_low"] <= spec.lo):
            return []  # already decided: nothing to forecast
        src = choice.get(spec.coin, "rv")
        sigma = x.get(f"vol_{src}", np.nan)
        if not np.isfinite(sigma) or not np.isfinite(x["spot"]):
            return []
        tau_h = (end - now).total_seconds() / 3600.0
        f = M.variance_factor(pd.Series([now]), pd.Series([end]), params.season)
        p = float(M.prob(np.array([kind], dtype=object), np.array([spec.lo]), np.array([spec.hi]), np.array([x["spot"]]),
                         np.array([sigma]), np.array([tau_h]), np.array([src], dtype=object), params, f)[0])
        yes, no = market.outcomes[0].token_id, market.outcomes[1].token_id
        note = f"spot {x['spot']:.6g}, vol {sigma:.0%} ({src}), quedan {tau_h:.0f} h"
        return [Forecast(NAME, market.condition_id, yes, p, now.to_pydatetime(), (now + pd.Timedelta(hours=1)).to_pydatetime(),
                         version=VERSION, note=note),
                Forecast(NAME, market.condition_id, no, 1.0 - p, now.to_pydatetime(),
                         (now + pd.Timedelta(hours=1)).to_pydatetime(), version=VERSION, note=note)]

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        """Rows for markets ending in [since, until), from cached data (see cripto_run).
        params: horizons (dict label -> timedelta), as_of_rule ("price_ts")."""
        model, choice = load_params(self.cache)
        mk, pts = D.load_universe(cache=self.cache)
        mk = mk[(mk["end_time"] >= pd.Timestamp(since)) & (mk["end_time"] < pd.Timestamp(until))]
        frame = build_frame(mk, market_points(mk, pts, self.cache), model, cache=self.cache,
                            horizons=params.get("horizons", HORIZONS), as_of_rule=params.get("as_of_rule", "price_ts"))
        return apply_source(frame, choice) if len(frame) else frame


ORACLE = CriptoOracle()
