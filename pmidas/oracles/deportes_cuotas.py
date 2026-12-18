"""Oracle deportes.cuotas: US game winners on Polymarket priced by the DraftKings moneyline.

ESPN keeps, for every game, the sportsbook's `open` and `close` moneylines (DraftKings since late
2025, ESPN BET before) but no timestamps. The forecast is the OPEN moneyline without the
book's margin; the method (multiplicativo, potencia or shin) is the one with the lowest log
loss on games played before the cutoff (`choose_method`), saved in data/oracles/deportes/
modelo.json.

Timing (docs/oraculos/deportes_eeuu.md). The open line is assumed public OPEN_LEAD_H hours
before the start (per league; checked against Kalshi's book, diagnostic `apertura_vs_kalshi`),
so as_of = game_start_time - lead. The market price we compare with carries the news of its
point's start (`price_ts`, see deportes_frame), often a day before t in 2025-26. A line newer
than that price would know news the price does not: a fake edge. So a row is kept only when
as_of <= price_ts (the line is no newer than the market price). `lead=None` drops this control
(as_of = t, every row): reported only as the optimistic bound. The `close` line is the price at
the start of the game: never tradable at t, used only for the separate "cierre" diagnostic.

Live (`forecast`): the open moneyline from ESPN's odds endpoint for the game (cached half an
hour), the same number the backtest measured.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from pmidas.models import Forecast, Market
from pmidas.oracles import deportes_data as D
from pmidas.oracles import deportes_frame as F
from pmidas.oracles import deportes_match as M

__all__ = ["CuotasOracle", "OPEN_LEAD_H", "ORACLE", "build", "choose_method", "game_lines", "line_known"]

log = logging.getLogger(__name__)

NAME = "deportes.cuotas"
VERSION = "1"
CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)
MODEL_PATH = D.DEPORTES_DIR / "modelo.json"
FALLBACK_METHOD = "multiplicativo"
# hours before the start at which the open line is surely public: daily leagues post it the
# evening before (agreement with Kalshi's book peaks 12-24 h out), football days before (the NFL
# open agrees best with Kalshi at 72 h, the earliest hour measured; college football at 36-48 h)
OPEN_LEAD_H = {"nba": 12.0, "nhl": 12.0, "mlb": 12.0, "wnba": 12.0, "cbb": 12.0, "nfl": 72.0, "cfb": 48.0}


def game_lines(pairs: pd.DataFrame, odds: dict[str, dict] | None = None) -> pd.DataFrame:
    """Per paired game: implied probabilities (with margin) of team 0 and team 1 for the open
    and close moneylines, and the provider."""
    odds = D.cache("espn_odds").rows() if odds is None else odds
    rows = []
    for r in pairs[pairs["espn_id"].notna()].itertuples(index=False):
        row = odds.get(f"{r.league}|{r.espn_id}")
        rec = {"condition_id": r.condition_id, "provider": "", "q0_open": np.nan, "q1_open": np.nan,
               "q0_close": np.nan, "q1_close": np.nan, "odds_cached": row is not None}
        for phase in ("open", "close"):
            ml = D.moneyline(row["items"], phase) if row else None
            if ml is None:
                continue
            q_home, q_away = D.american_to_prob(ml["home"]), D.american_to_prob(ml["away"])
            rec[f"q0_{phase}"], rec[f"q1_{phase}"] = (q_home, q_away) if r.home0 else (q_away, q_home)
            rec["provider"] = rec["provider"] or ml["provider"]
        rows.append(rec)
    return pd.DataFrame(rows, columns=["condition_id", "provider", "q0_open", "q1_open", "q0_close", "q1_close",
                                       "odds_cached"])


def choose_method(lines: pd.DataFrame, pairs: pd.DataFrame, cutoff: datetime = CUTOFF) -> dict:
    """De-vig method with the lowest mean log loss of the open line on games started before
    `cutoff` (the discovery period only)."""
    g = lines.merge(pairs[["condition_id", "game_start_time", "payout"]], on="condition_id")
    g = g[(pd.to_datetime(g["game_start_time"], utc=True) < pd.Timestamp(cutoff)) & g["payout"].isin([0.0, 1.0])]
    table = []
    for m in F.METHODS:
        p = F.devig2(g["q0_open"].to_numpy(), g["q1_open"].to_numpy(), m)
        ok = np.isfinite(p)
        ll = F.log_loss(p[ok], g["payout"].to_numpy()[ok])
        table.append({"metodo": m, "log_loss": float(ll.mean()) if len(ll) else math.nan, "partidos": int(ok.sum())})
    good = [r for r in table if math.isfinite(r["log_loss"])]
    best = min(good, key=lambda r: r["log_loss"])["metodo"] if good else FALLBACK_METHOD
    return {"metodo": best, "corte": cutoff.date().isoformat(), "tabla": table}


def _load_method() -> str:
    if MODEL_PATH.exists():
        return json.loads(MODEL_PATH.read_text(encoding="utf-8")).get("metodo", FALLBACK_METHOD)
    return FALLBACK_METHOD


def line_known(dec: pd.DataFrame, lead: dict[str, float] | float | None) -> tuple[pd.Series, np.ndarray]:
    """(as_of, keep): when the open line is assumed public and whether the row is usable, i.e.
    the line is no newer than the market price's information (as_of <= price_ts < t). With
    lead None: as_of = t and every row is kept (no timing control: optimistic)."""
    t = pd.to_datetime(dec["t"], utc=True)
    if lead is None:
        return t, np.ones(len(dec), dtype=bool)
    hrs = dec["league"].map(lead) if isinstance(lead, dict) else pd.Series(float(lead), index=dec.index)
    as_of = pd.to_datetime(dec["game_start_time"], utc=True) - pd.to_timedelta(hrs.astype(float), unit="h")
    ts = pd.to_datetime(dec["price_ts"], utc=True)
    keep = (hrs.notna() & ts.notna() & (as_of <= ts) & (as_of <= t)).to_numpy()
    return as_of.where(keep, t), keep


def build(pairs: pd.DataFrame, *, hours: dict[str, float] = F.HOURS, cutoff: datetime = CUTOFF,
          save_model: bool = True, lead: dict[str, float] | float | None = OPEN_LEAD_H) -> tuple[pd.DataFrame, dict]:
    """Priced decisions with p_oracle (open line, de-vigged; NaN where the timing rule fails),
    p_open, p_close (diagnostic), the provider, and the method choice."""
    from pmidas.oracles.deportes_run import PRICES_PATH

    lines = game_lines(pairs)
    choice = choose_method(lines, pairs, cutoff)
    if save_model:
        MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        MODEL_PATH.write_text(json.dumps(choice, ensure_ascii=False, indent=2), encoding="utf-8")
    m = choice["metodo"]
    lines = lines.assign(p_open=F.devig2(lines["q0_open"].to_numpy(), lines["q1_open"].to_numpy(), m),
                         p_close=F.devig2(lines["q0_close"].to_numpy(), lines["q1_close"].to_numpy(), m))
    have = lines.loc[np.isfinite(lines["p_open"]) | np.isfinite(lines["p_close"]), "condition_id"]
    dec = F.priced(pairs[pairs["condition_id"].isin(set(have))], PRICES_PATH, hours)
    dec = dec.merge(lines[["condition_id", "provider", "p_open", "p_close"]], on="condition_id", how="left")
    as_of, keep = line_known(dec, lead)
    return dec.assign(as_of=as_of, p_oracle=np.where(keep, dec["p_open"], np.nan)), choice


def live_probability(market: Market, http=None) -> tuple[float, str] | None:
    lg = D.LEAGUES.get((market.slug or "").split("-", 1)[0])
    if lg is None or market.game_start_time is None or len(market.outcomes) != 2:
        return None
    day = pd.Timestamp((market.slug or "")[-10:]).date()
    own = http is None
    http = http or D.research_client()
    try:
        espn = M.espn_frame({(lg.code, day): D.scoreboard(http, lg, day, D.cache("espn_scoreboard"))})
        game = pd.DataFrame([{"condition_id": market.condition_id, "league": lg.code, "slug": market.slug,
                              "slug_date": day, "label0": market.outcomes[0].label, "label1": market.outcomes[1].label,
                              "game_start_time": pd.Timestamp(market.game_start_time).tz_convert("UTC")}])
        paired = M.match_polymarket(game, espn)
        if paired["espn_id"].isna().all():
            return None
        eid = str(paired.loc[0, "espn_id"])
        items = D.espn_odds(http, lg, eid, D.cache("espn_odds"), final=False)
    finally:
        if own:
            http.close()
    lines = game_lines(paired.assign(espn_id=eid), {f"{lg.code}|{eid}": {"items": items}})
    p = F.devig2(lines["q0_open"].to_numpy(), lines["q1_open"].to_numpy(), _load_method())[0]
    if not np.isfinite(p):
        return None
    return float(p), f"{lines.loc[0, 'provider']} apertura sin margen ({_load_method()}): {p:.3f}"


class CuotasOracle:
    name = NAME
    version = VERSION
    description = ("Ganador de partidos de EE. UU. con la línea de apertura de DraftKings (vía ESPN) sin margen; "
                   "la de cierre solo como diagnóstico.")

    def applies(self, market: Market) -> bool:
        import re

        return bool(re.match(D.GAME_SLUG, market.slug or "")) and len(market.outcomes) == 2

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        if not self.applies(market) or market.game_start_time is None or as_of >= market.game_start_time:
            return []
        got = live_probability(market)
        if got is None:
            return []
        p, note = got
        until, stamp = market.game_start_time, as_of.astimezone(UTC)
        return [Forecast(NAME, market.condition_id, market.outcomes[0].token_id, p, stamp, until, version=VERSION,
                         note=note),
                Forecast(NAME, market.condition_id, market.outcomes[1].token_id, 1.0 - p, stamp, until,
                         version=VERSION, note=note)]

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        """Rows with t in [since, until) from the caches. params: ligas, horas (as in
        deportes.kalshi), corte (ISO date for the de-vig choice), apertura_h (hours before the
        start the open line is assumed public, for every league; "t" = no timing control)."""
        from pmidas.oracles.deportes_run import paired_games

        pairs = paired_games()
        if params.get("ligas"):
            pairs = pairs[pairs["league"].isin(str(params["ligas"]).split(","))]
        hours = {h: F.HOURS[h] for h in str(params.get("horas", ",".join(F.HOURS))).split(",")}
        cutoff = datetime.fromisoformat(params["corte"]).replace(tzinfo=UTC) if params.get("corte") else CUTOFF
        lead: Any = OPEN_LEAD_H
        if params.get("apertura_h"):
            lead = None if str(params["apertura_h"]) == "t" else float(params["apertura_h"])
        dec, _ = build(pairs, hours=hours, cutoff=cutoff, lead=lead)
        return F.to_frame(F.window(dec, since, until), NAME, extras=("p_close", "provider"))


ORACLE = CuotasOracle()
