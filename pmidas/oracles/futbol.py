"""Oracle futbol.cuotas: Polymarket match markets priced from bookmaker odds without margin.

Markets: "Will <team> win on <date>?" and "Will <home> vs. <away> end in a draw?", the three
binary markets of a league match event, for the leagues football-data.co.uk covers
(futbol_data.LEAGUES). The probability of each outcome is the 1X2 price of a bookmaker column
with its margin removed (futbol_model); which column and which method is chosen on matches
played before the cutoff only.

Two decision labels (`h`):
- "previa": football-data's pre-closing odds, public when collected (Friday 18:00 UK for
  Friday-Monday games, Tuesday 18:00 UK for Tuesday-Thursday games); decided then.
- "cierre": closing odds, public at kickoff; decided at kickoff if the market is still open.

Live use (`forecast`): football-data publishes results files after the fact, but also
https://www.football-data.co.uk/fixtures.csv with the pre-closing odds of the coming round,
collected at the same moments; that is the "previa" source live. Closing odds have no free
live source: live "cierre" forecasts would need an odds feed read a few minutes before kickoff
(Betfair Exchange API, or a paid aggregator such as The Odds API), recorded with its time.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from pmidas.models import Forecast, Market
from pmidas.oracles import futbol_data as D
from pmidas.oracles import futbol_frame as F
from pmidas.oracles import futbol_model as M
from pmidas.oracles import futbol_names as N

__all__ = ["Built", "FutbolOracle", "ORACLE", "build"]

log = logging.getLogger(__name__)

NAME = "futbol.cuotas"
VERSION = "1"
CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)
CHOICE_SINCE = datetime(2024, 7, 1, tzinfo=UTC)  # matches used to pick the de-vig method
MODEL_PATH = D.FUTBOL_DIR / "modelo.json"
TEAMS_PATH = D.FUTBOL_DIR / "equipos.csv"
FIXTURES_URL = f"{D.BASE_URL}/fixtures.csv"


@dataclass(frozen=True)
class Built:
    frame: pd.DataFrame  # FRAME_COLUMNS + extras, every label
    decisions: pd.DataFrame  # decision rows before the price filter (coverage)
    matches: F.MatchResult
    rows: pd.DataFrame  # matched (match, outcome) rows
    choices: dict[str, dict]  # per label: chosen source and method, with the race table


def choose(odds: pd.DataFrame, cutoff: datetime = CUTOFF) -> dict[str, dict]:
    """De-vig choice per label from matches in [CHOICE_SINCE, cutoff)."""
    recent = odds[pd.to_datetime(odds["kickoff_fd"], utc=True) >= pd.Timestamp(CHOICE_SINCE)]
    return {label: M.choose_method(recent, F.PHASE[label], cutoff) for label in F.LABELS}


def build(*, cutoff: datetime = CUTOFF, labels: tuple[str, ...] = F.LABELS, use_store: bool = True,
          save_model: bool = True) -> Built:
    """Everything the backtest needs, from the caches (futbol_run datos / precios)."""
    odds = D.load_odds()
    if odds.empty:
        raise RuntimeError("no hay CSV de football-data en caché: corre `futbol_run datos` primero")
    choices = choose(odds, cutoff)
    if save_model:
        D.FUTBOL_DIR.mkdir(parents=True, exist_ok=True)
        MODEL_PATH.write_text(json.dumps({k: {"fuente": v["fuente"], "metodo": v["metodo"], "corte": v["corte"]}
                                          for k, v in choices.items()}, indent=2), encoding="utf-8")
    markets = D.load_market_cache()
    res = F.match_all(odds, markets)
    if save_model:
        res.teams.to_csv(TEAMS_PATH, index=False, encoding="utf-8")
    rows = F.outcome_rows(res.matches, markets)
    dec = pd.concat([F.decisions(rows, lb, choices[lb]["fuente"], choices[lb]["metodo"]) for lb in labels],
                    ignore_index=True)
    store = None
    if use_store and dec["explorer_prices"].astype(bool).any():
        from pmidas.explorer.snapshot import open_for_reading

        store = open_for_reading()
    try:
        dec = F.attach_prices(dec, store=store)
    finally:
        if store is not None:
            store.close()
    return Built(F.to_frame(dec, NAME), dec, res, rows, choices)


def _load_model() -> dict[str, dict]:
    if MODEL_PATH.exists():
        return json.loads(MODEL_PATH.read_text(encoding="utf-8"))
    return {lb: {"fuente": M.FALLBACK_SOURCE, "metodo": "proporcional"} for lb in F.LABELS}


class FutbolOracle:
    name = NAME
    version = VERSION
    description = ("Fútbol (gana local, empate, gana visitante) con cuotas de casas de apuestas sin margen "
                   "(football-data.co.uk): cuotas previas y de cierre.")

    def applies(self, market: Market) -> bool:
        prefix = (market.event_slug or "").split("-", 1)[0]
        return prefix in D.prefix_to_league() and D.parse_question(market.question) is not None

    def forecast(self, market: Market, as_of: datetime) -> list[Forecast]:
        """"previa" forecast from football-data's fixtures.csv (pre-closing odds of the coming
        round). Empty when the match is not there, the odds were not yet public at `as_of`, or
        the game has started."""
        if not self.applies(market) or market.game_start_time is None:
            return []
        now = pd.Timestamp(as_of).tz_convert("UTC")
        kickoff = pd.Timestamp(market.game_start_time).tz_convert("UTC")
        if now >= kickoff:
            return []
        league = D.prefix_to_league()[(market.event_slug or "").split("-", 1)[0]]
        path = D.download(FIXTURES_URL, D.FUTBOL_DIR / "csv" / "fixtures.csv", max_age_hours=6.0)
        fx = D.parse_odds_file(path, None)
        fx = fx[fx["league"] == league] if len(fx) else fx
        row = _find_fixture(fx, market, kickoff)
        if row is None or M.collection_time(row["date"]) > now:
            return []
        choice = _load_model().get("previa", {"fuente": M.FALLBACK_SOURCE, "metodo": "proporcional"})
        probs, used = M.probabilities(row.to_frame().T, choice["fuente"], choice["metodo"], "pre")
        q = D.parse_question(market.question) or {}
        side = "D" if q.get("kind") == "draw" else row["_side"]
        p = float(probs[0, M.OUTCOMES.index(side)])
        if not np.isfinite(p):
            return []
        yes, no = market.outcomes[0].token_id, market.outcomes[1].token_id
        note = f"{row['home_fd']} – {row['away_fd']}: {used[0]} sin margen ({choice['metodo']}), lado {side}"
        stamp = M.collection_time(row["date"])
        until = kickoff.to_pydatetime()
        return [Forecast(NAME, market.condition_id, yes, p, stamp, until, version=VERSION, note=note),
                Forecast(NAME, market.condition_id, no, 1.0 - p, stamp, until, version=VERSION, note=note)]

    def backtest_frame(self, since: datetime, until: datetime, **params: Any) -> pd.DataFrame:
        """Rows with t in [since, until), from cached data (see futbol_run). params: cutoff
        (datetime, for the de-vig choice), labels (tuple of "previa", "cierre")."""
        built = build(cutoff=params.get("cutoff", CUTOFF), labels=tuple(params.get("labels", F.LABELS)))
        df = built.frame
        return df[(df["t"] >= pd.Timestamp(since)) & (df["t"] < pd.Timestamp(until))].reset_index(drop=True)


def _find_fixture(fx: pd.DataFrame, market: Market, kickoff: pd.Timestamp) -> pd.Series | None:
    """The fixture of this market: same date (± 1 day) and a team whose name matches the
    question, through the learnt team table first and name similarity otherwise."""
    q = D.parse_question(market.question)
    if q is None or fx.empty:
        return None
    names = [q["team"]] if q["kind"] == "win" else [q["home"], q["away"]]
    table = pd.read_csv(TEAMS_PATH, encoding="utf-8") if TEAMS_PATH.exists() else pd.DataFrame(columns=N.TABLE_COLUMNS)
    known = dict(zip(table["team_pm"], table["team_fd"]))
    near = fx[(pd.to_datetime(fx["date"]) - kickoff.tz_localize(None).normalize()).abs() <= pd.Timedelta(days=1)]
    best, best_score = None, 0.0
    for _, r in near.iterrows():
        for side, col in (("H", "home_fd"), ("A", "away_fd")):
            score = 1.0 if known.get(names[0]) == r[col] else N.name_similarity(names[0], r[col])
            if q["kind"] == "draw":
                other = r["away_fd"] if side == "H" else r["home_fd"]
                score = (score + (1.0 if known.get(names[1]) == other else N.name_similarity(names[1], other))) / 2
            if score > best_score:
                best, best_score = r.copy(), score
                best["_side"] = side
    return best if best is not None and best_score >= 0.75 else None


ORACLE = FutbolOracle()
