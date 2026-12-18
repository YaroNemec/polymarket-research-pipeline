"""Lens "eeuu": where the money is in US sports and US politics, and whether those prices are
wrong in a way a patient trader can use.

1. Volume map: resolved binary markets since `since`, by league and market type (sports) or by
   political kind (`pmidas.explorer.us_markets`), with the share that has a price history.
2. Bias scan with the calibration lens's method (point-in-time price, modelled ask + taker fee,
   discovery before the cutoff with Benjamini-Hochberg, confirmation after) on cells
   "league · type" at horizons before GAME START and "political kind" at horizons before the
   scheduled end.

Two traps handled here:
- No filter on final volume: it is look-ahead. Alternate spread and total lines that come into
  play during the game collect their volume then, so filtering on it keeps exactly the lines
  whose cheap side won (it produced a fake +20-point edge).
- Spreads and totals: one line per game and horizon, the one priced closest to 50c AT the
  decision time (within 15 points), never chosen by volume.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import numpy as np
import pandas as pd

from pmidas.explorer.evaluation import parse_horizons, side_returns
from pmidas.explorer.history import cluster_ids, prices_at
from pmidas.explorer.lenses.base import LensResult
from pmidas.explorer.lenses.calibration import bucket_labels, cutoff_time, resolve_params, scan
from pmidas.explorer.us_markets import LEAGUES, SPREAD, TOTAL, game_key, politics_kind, sport_kind

NAME = "eeuu"
QUESTION = ("¿Dónde está el volumen en deportes y política de EE. UU., y se equivocan esos precios de una forma "
            "aprovechable sin velocidad?")

DEFAULTS: dict[str, Any] = {
    "since": "2025-11-01",
    "cutoff": "2026-07-01",
    "game_horizons": "24h,6h,2h",
    "horizons": "30d,7d,1d",
    "game_max_age_hours": 12.0,
    "max_age_hours": 24.0,
    "half_spreads": (0.005, 0.01, 0.02),
    "half_spread": 0.01,
    "q": 0.10,
    "min_events": 30,
    "n_boot": 600,
    "capital": 1000.0,
    "max_fraction": 0.05,
    "participation": 0.05,
}
SPORTS, POLITICS = "deportes EE. UU.", "política EE. UU."
_DROP_TYPES = ("otro del partido", "spread (1T/2T)", "total (1T/2T)")
MAIN_LINE_MAX_DIST = 0.15

CAVEATS = (
    "Sin filtro de volumen final: es información posterior a la decisión. Sí hace falta el historial de precios, "
    "y la recolección bajó primero los mercados con más volumen; en los partidos de la NBA, la NFL, la MLB y la "
    "NHL hay historial para el 83–90 %, en los universitarios para el 57–67 %.",
    "Spreads y totales: una sola línea por partido y horizonte, la más cercana a 50¢ en ese momento.",
    "Comisión taker por mercado y fecha: nada hasta febrero de 2026 en deportes; luego 1,75 %, 3 % y 5 % "
    "(tasa × p × (1 − p) por acción). Las órdenes límite no pagan, pero se llenan más cuando conviene al otro.",
    "El ask se modela como precio + medio spread: en los partidos chicos el libro real puede ser más ancho.",
    "Intervalos al 95 % remuestreando eventos enteros (un partido cuenta una vez).",
)


def load_markets(store, since: Any) -> pd.DataFrame:
    """Resolved binary US sports and politics markets closed since `since`, classified."""
    df = store.con.execute("""
        SELECT m.condition_id, m.question, m.slug, m.category, m.tags, m.event_id, m.neg_risk_id,
               m.start_time, m.end_time, m.closed_time, m.game_start_time, m.volume_usd,
               CASE WHEN m.fee_type IS NULL THEN 0.0 ELSE coalesce(m.taker_fee_rate, 0.0) END AS taker_rate,
               coalesce(m.fee_exponent, 1.0) AS fee_exponent, o.token_id,
               coalesce(o.payout, CASE WHEN o.winner THEN 1.0 WHEN NOT o.winner THEN 0.0 END) AS payout_yes,
               o.token_id IN (SELECT DISTINCT token_id FROM prices WHERE bucket_seconds > 0) AS has_prices
        FROM markets m JOIN outcomes o ON o.condition_id = m.condition_id AND o.outcome_index = 0
        WHERE m.resolved AND m.n_outcomes = 2 AND m.end_time IS NOT NULL AND m.closed_time >= ?
          AND m.category IN ('sports', 'politics', 'economics', 'mentions')
    """, [cutoff_time(since)]).df()
    rows = []
    for slug, tags, question, cat in zip(df["slug"], df["tags"], df["question"], df["category"]):
        tags = [] if tags is None else list(tags)
        sk = sport_kind(slug, tags) if cat == "sports" else None
        if sk:
            rows.append((SPORTS, LEAGUES[sk[0]], sk[1]))
            continue
        pk = politics_kind(question, tags, cat)
        rows.append((POLITICS, pk, pk) if pk else (None, None, None))
    df[["grupo", "subgrupo", "tipo"]] = pd.DataFrame(rows, index=df.index, columns=["grupo", "subgrupo", "tipo"])
    df = df[df["grupo"].notna()].copy()
    for c in ("start_time", "end_time", "closed_time", "game_start_time"):
        df[c] = pd.to_datetime(df[c], utc=True)
    df["has_prices"] = df["has_prices"].fillna(False).astype(bool)
    return df.reset_index(drop=True)


def volume_map(us: pd.DataFrame) -> pd.DataFrame:
    t = (us.groupby(["grupo", "subgrupo", "tipo"])
         .agg(mercados=("condition_id", "size"), volumen_musd=("volume_usd", lambda v: v.sum() / 1e6),
              volumen_mediano_kusd=("volume_usd", lambda v: v.median() / 1e3), con_precios=("has_prices", "mean"))
         .reset_index().sort_values("volumen_musd", ascending=False))
    return t.reset_index(drop=True)


def decision_rows(store, us: pd.DataFrame, P: dict) -> pd.DataFrame:
    """One row per (market, horizon) with the point-in-time price, main lines only."""
    us = us[us["has_prices"] & us["payout_yes"].between(0, 1) & ~us["tipo"].isin(_DROP_TYPES)]
    games, other = us[us["game_start_time"].notna()], us[us["game_start_time"].isna()]
    parts = []
    for label, h in parse_horizons(P["game_horizons"]).items():
        parts.append(games.assign(horizon=label, t=games["game_start_time"] - h, _age=P["game_max_age_hours"]))
    for label, h in parse_horizons(P["horizons"]).items():
        parts.append(other.assign(horizon=label, t=other["end_time"] - h, _age=P["max_age_hours"]))
    dec = pd.concat(parts, ignore_index=True)
    dec = dec[(dec["t"] < dec["closed_time"]) & (dec["start_time"].isna() | (dec["t"] > dec["start_time"]))]
    if dec.empty:
        return dec
    dec = prices_at(store, dec.reset_index(drop=True), max_age=timedelta(hours=max(P["game_max_age_hours"],
                                                                                 P["max_age_hours"])))
    dec = dec[dec["price"].notna() & (dec["age_hours"] <= dec["_age"]) & dec["price"].between(0.005, 0.995)]
    dec = dec.assign(game=[game_key(s) for s in dec["slug"]])
    is_line = dec["tipo"].isin([SPREAD, TOTAL])
    lines = dec[is_line].assign(_dist=(dec.loc[is_line, "price"] - 0.5).abs())
    main = lines.sort_values(["_dist", "condition_id"]).groupby(["game", "tipo", "horizon"]).head(1)
    main = main[main["_dist"] <= MAIN_LINE_MAX_DIST].drop(columns="_dist")
    main = main.assign(tipo=main["tipo"] + " principal")
    df = pd.concat([dec[~is_line], main], ignore_index=True).drop(columns="_age")
    df["category"] = np.where(df["grupo"] == SPORTS, df["subgrupo"] + " · " + df["tipo"], df["subgrupo"])
    df["cluster"] = cluster_ids(df["event_id"], df["neg_risk_id"], df["condition_id"])
    df["bucket"] = bucket_labels(df["price"].to_numpy())
    price, pay = df["price"].to_numpy(), df["payout_yes"].to_numpy()
    rate, expo = df["taker_rate"].to_numpy(), df["fee_exponent"].to_numpy()
    df["ret_si"] = side_returns(price, pay, P["half_spread"], rate, expo)
    df["ret_no"] = side_returns(1 - price, 1 - pay, P["half_spread"], rate, expo)
    return df


def calibration_summary(df: pd.DataFrame) -> pd.DataFrame:
    out = []
    for (cat, h), g in df.groupby(["category", "horizon"]):
        gap = g.assign(gap=g["payout_yes"] - g["price"]).groupby("bucket")["gap"].agg(["size", "mean"])
        out.append({"categoria": cat, "horizonte": h, "filas": len(g), "eventos": int(g["cluster"].nunique()),
                    "brier": float(np.mean((g["price"] - g["payout_yes"]) ** 2)),
                    "error_medio_puntos": float(100 * np.average(np.abs(gap["mean"]), weights=gap["size"]))})
    return pd.DataFrame(out).sort_values(["categoria", "horizonte"]).reset_index(drop=True)


_SPORTS_WORDING = (
    ("Comprar SÍ", "Comprar al primer equipo"), ("Comprar NO", "Comprar al segundo equipo"),
    ("comprar SÍ", "comprar al primer equipo"), ("comprar NO", "comprar al segundo equipo"),
    ("el Sí cotiza", "el primer equipo cotiza"), (" del final", " del inicio del partido"),
    ("antes de la fecha de fin programada", "antes del inicio programado del partido"),
    ("del primer resultado («Sí»)", "del primer equipo"), ("Precio medio del Sí", "Precio medio del primer equipo"),
)


def _relabel(card, sports_categories: set[str]):
    """Calibration cards renamed for this lens; game markets talk about teams and game start."""
    title, desc = card.title, card.description
    if card.details.get("categoria", "") in sports_categories:
        for old, new in _SPORTS_WORDING:
            title, desc = title.replace(old, new), desc.replace(old, new)
    return replace(card, lens=NAME, name=NAME + card.name[card.name.index("."):], title=title, description=desc)


class UsMarketsLens:
    name = NAME
    question = QUESTION

    def run(self, store, **params: Any) -> LensResult:
        P = resolve_params(params, DEFAULTS)
        us = load_markets(store, P["since"])
        vmap = volume_map(us) if len(us) else pd.DataFrame()
        df = decision_rows(store, us, P) if len(us) else pd.DataFrame()
        if df.empty:
            return LensResult(NAME, QUESTION, "No hay mercados de deportes o política de EE. UU. con precios en el "
                              "almacén para medir.", tables={"mapa_volumen": vmap}, caveats=CAVEATS)
        calib = calibration_summary(df)
        cells, cards = scan(df, P)
        sports_cats = set(df.loc[df["grupo"] == SPORTS, "category"])
        cards = [_relabel(c, sports_cats) for c in cards]
        answer = _answer(us, vmap, calib, cells, cards)
        return LensResult(NAME, QUESTION, answer, cards=tuple(sorted(cards, key=lambda c: -c.edge_per_dollar.ci_low)),
                          tables={"mapa_volumen": vmap, "calibracion": calib, "celdas_probadas": cells},
                          caveats=CAVEATS)


def _answer(us, vmap, calib, cells, cards) -> str:
    parts = []
    for g in (SPORTS, POLITICS):
        part = us[us["grupo"] == g]
        if len(part):
            top = vmap[vmap["grupo"] == g].head(3)
            bits = ", ".join(f"{r.subgrupo if g == POLITICS else r.subgrupo + ' ' + r.tipo} {r.volumen_musd:,.0f} M"
                             for r in top.itertuples())
            parts.append(f"{g[0].upper() + g[1:]}: {len(part):,} mercados resueltos y {part['volume_usd'].sum() / 1e6:,.0f} M "
                         f"USD; lo más grande: {bits}.")
    winners = calib[calib["categoria"].str.endswith("ganador del partido")]
    if len(winners):
        parts.append(f"El ganador del partido está calibrado dentro de {winners['error_medio_puntos'].median():.1f} "
                     "puntos (mediana por liga y horizonte).")
    n_bh = int(cells["sobrevive_bh"].sum()) if len(cells) else 0
    prom = sum(c.verdict == "prometedora" for c in cards)
    parts.append(f"Se probaron {len(cells)} combinaciones; {n_bh} pasan Benjamini-Hochberg en el descubrimiento y "
                 f"{prom} quedan prometedoras en la confirmación.")
    if not prom:
        parts.append("Con los precios solos no hay regla simple que gane después de costos: hace falta información "
                     "de afuera (oráculos).")
    return " ".join(parts)


LENS = UsMarketsLens()
