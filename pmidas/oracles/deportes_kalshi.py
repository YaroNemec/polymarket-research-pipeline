"""Oracle deportes.kalshi: US game winners on Polymarket priced by Kalshi's book for the same game.

Kalshi lists one binary market per team and game (KXNBAGAME-26DEC11SASBOS-SAS, ...). Its hourly
candles record the closing yes bid and ask of each hour, so "what Kalshi said at t" is a true
point-in-time number, with the book's width attached. The forecast for the first-named
Polymarket team is the mean of its own Kalshi mid and one minus the rival's mid, when the books
quote both sides at most 6 cents apart (KALSHI_MAX_SPREAD); otherwise there is no forecast.

Information time (see deportes_frame): the Kalshi mid is read at the time the Polymarket price
used at t really refers to (`price_ts`, the start of its history bucket, before t), so both
prices carry the same news. The mid at t itself is kept as `p_kalshi_t` for the diagnostic of
what the fresher read would have looked like. Leagues: NBA, NFL, MLB, NHL, WNBA, college
football (FBS and FCS) and men's college basketball (Division I).

Live (`forecast`): the open Kalshi markets of the league (current yes bid and ask in the
listing, cached ten minutes) and ESPN's scoreboard of the game's date to pair the teams.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from pmidas.models import Forecast, Market
from pmidas.oracles import deportes_data as D
from pmidas.oracles import deportes_frame as F
from pmidas.oracles import deportes_match as M

__all__ = ["KalshiOracle", "ORACLE", "build", "live_probability"]

log = logging.getLogger(__name__)

NAME = "deportes.kalshi"
VERSION = "1"
LIVE_TTL = timedelta(minutes=10)


def build(pairs: pd.DataFrame, *, hours: dict[str, float] = F.HOURS) -> pd.DataFrame:
    """Priced decisions of paired games with p_oracle (synchronised mid), p_kalshi_t (mid at
    t), kalshi_spread and as_of."""
    from pmidas.oracles.deportes_run import PRICES_PATH

    dec = F.priced(pairs[pairs["k0"].notna()], PRICES_PATH, hours)
    candles = {k: r["candles"] for k, r in D.cache("kalshi_velas").rows().items()}
    t = pd.to_datetime(dec["t"], utc=True)
    start = pd.to_datetime(dec["price_ts"], utc=True)
    as_of = start.where(start.notna() & (start < t), t)
    p, spread, p_t = (np.full(len(dec), np.nan) for _ in range(3))
    for i, (k0, k1, a, tt) in enumerate(zip(dec["k0"], dec["k1"], as_of, t)):
        c0, c1 = candles.get(k0), candles.get(k1)
        p[i], spread[i] = F.kalshi_pair_mid(c0, c1, a)
        p_t[i], _ = F.kalshi_pair_mid(c0, c1, tt)
    return dec.assign(as_of=as_of, p_oracle=p, p_kalshi_t=p_t, kalshi_spread=spread)


def live_probability(market: Market, as_of: datetime, http=None) -> tuple[float, str] | None:
    """(probability that the first-named team wins, note) from Kalshi's current book, or None."""
    lg = D.LEAGUES.get((market.slug or "").split("-", 1)[0])
    if lg is None or market.game_start_time is None or len(market.outcomes) != 2:
        return None
    day = pd.Timestamp((market.slug or "")[-10:]).date()
    own = http is None
    http = http or D.research_client()
    try:
        events = D.scoreboard(http, lg, day, D.cache("espn_scoreboard"))
        espn = M.espn_frame({(lg.code, day): events})
        game = pd.DataFrame([{"condition_id": market.condition_id, "league": lg.code, "slug": market.slug,
                              "slug_date": day, "label0": market.outcomes[0].label, "label1": market.outcomes[1].label,
                              "game_start_time": pd.Timestamp(market.game_start_time).tz_convert("UTC")}])
        paired = M.match_polymarket(game, espn)
        if paired["espn_id"].isna().all():
            return None
        markets = [m for s in lg.kalshi for m in D.kalshi_markets(http, s, D.cache("kalshi_abiertos"), status="open",
                                                                    max_age=LIVE_TTL)]
        paired = M.match_kalshi(paired, espn, M.kalshi_events(markets, lg.code))
    finally:
        if own:
            http.close()
    k0, k1 = paired.loc[0, "k0"], paired.loc[0, "k1"]
    if k0 is None or pd.isna(k0):
        return None
    quotes = {m["ticker"]: m for m in markets}
    now = pd.Timestamp(as_of).timestamp()
    c0 = [[now, D._num(quotes[k0].get("yes_bid_dollars")), D._num(quotes[k0].get("yes_ask_dollars"))]]
    c1 = [[now, D._num(quotes[k1].get("yes_bid_dollars")), D._num(quotes[k1].get("yes_ask_dollars"))]]
    p, spread = F.kalshi_pair_mid(c0, c1, pd.Timestamp(as_of))
    if not np.isfinite(p):
        return None
    return p, f"Kalshi {k0}/{k1}: medio {p:.3f}, spread {spread * 100:.0f}¢"


class KalshiOracle:
    name = NAME
    version = VERSION
    description = ("Ganador de partidos de EE. UU. (NBA, NFL, MLB, NHL, WNBA, universitarios) con el libro de Kalshi "
                   "del mismo partido: punto medio con ambos lados y spread de hasta 6¢.")

    def applies(self, market: Market) -> bool:
        import re

        return bool(re.match(D.GAME_SLUG, market.slug or "")) and len(market.outcomes) == 2

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        """Kalshi's current mid for both tokens; empty once the game has started or without a
        two-sided Kalshi book."""
        if not self.applies(market) or market.game_start_time is None or as_of >= market.game_start_time:
            return []
        got = live_probability(market, as_of)
        if got is None:
            return []
        p, note = got
        until = market.game_start_time
        stamp = as_of.astimezone(UTC)
        return [Forecast(NAME, market.condition_id, market.outcomes[0].token_id, p, stamp, until, version=VERSION,
                         note=note),
                Forecast(NAME, market.condition_id, market.outcomes[1].token_id, 1.0 - p, stamp, until,
                         version=VERSION, note=note)]

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        """Rows with t in [since, until) from the caches (deportes_run kalshi / espn / precios).
        params: ligas (comma separated codes), horas (comma separated labels of F.HOURS)."""
        from pmidas.oracles.deportes_run import paired_games

        pairs = paired_games()
        if params.get("ligas"):
            pairs = pairs[pairs["league"].isin(str(params["ligas"]).split(","))]
        hours = {h: F.HOURS[h] for h in str(params.get("horas", ",".join(F.HOURS))).split(",")}
        dec = F.window(build(pairs, hours=hours), since, until)
        return F.to_frame(dec, NAME, extras=("p_kalshi_t", "kalshi_spread", "k0", "k1"))


ORACLE = KalshiOracle()
