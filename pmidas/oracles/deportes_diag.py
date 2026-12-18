"""Diagnostics of the US sports oracles (reported next to the scores, never used to pick rows).

- brechas: how often |oracle - market| exceeds 3 and 5 points;
- hora de la informacion: hours before the game the compared market price refers to;
- lados: which side the gaps favour (favourite or underdog, home or away, popular teams) and
  how that side did before costs;
- frescura (Kalshi): the same rows with Kalshi read at t, i.e. fresher than the market price
  it is compared with: the size of the look-ahead the synchronised read avoids;
- sincronia (Kalshi): when a history point's price "happened", from its gap to Kalshi's book;
- cierre (cuotas): the DraftKings close vs Polymarket's and Kalshi's last pre-game prices; not
  tradable, a check of which price is better informed at the start;
- apertura: when the open line agrees best with Kalshi's book, a check of its timing;
- control del emparejado: ESPN's and Kalshi's results agree with Polymarket's payout.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from pmidas.explorer.stats import tail_aware_estimate
from pmidas.oracles import deportes_data as D
from pmidas.oracles import deportes_frame as F
from pmidas.oracles import scoring

CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)


def est(e) -> dict | None:
    return None if e is None else {"valor": e.value, "ic_bajo": e.ci_low, "ic_alto": e.ci_high, "eventos": e.n}


def summary(s: scoring.OracleScore, scope: str, hs: float) -> dict[str, Any]:
    g, c = s.brier_all["ganancia"], s.confirmation
    best = next((x for x in s.grid if x["min_edge"] == s.chosen_edge), None)
    return {"ambito": scope, "medio_spread": hs, "filas": s.rows, "partidos": s.events,
            "brier_oraculo": s.brier_all["brier_oraculo"], "brier_mercado": s.brier_all["brier_mercado"],
            "ganancia": est(g), "brier_conf_oraculo": s.brier_confirmation.get("brier_oraculo"),
            "brier_conf_mercado": s.brier_confirmation.get("brier_mercado"),
            "ganancia_conf": est(s.brier_confirmation.get("ganancia")), "peso": est(s.weight),
            "umbral": s.chosen_edge, "desc_ops": best["operaciones"] if best else 0,
            "desc_ventaja": est(best["ventaja"]) if best else None, "desc_p": best["p_una_cola"] if best else None,
            "sobrevive": s.survived_discovery, "conf_ops": c["trades"] if c else 0,
            "conf_ventaja": est(c["edge"]) if c else None, "veredicto": s.card.verdict if s.card else None}


def mean_ci(ret: np.ndarray, clusters: np.ndarray, boot: int) -> dict | None:
    if len(ret) < 2:
        return None
    e = tail_aware_estimate(ret, clusters, n_boot=boot)
    return {"n": int(len(ret)), **est(e)}


def brier(p: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2)) if len(y) else math.nan


def _candles() -> dict[str, list]:
    return {k: r["candles"] for k, r in D.cache("kalshi_velas").rows().items()}


def gaps(frame: pd.DataFrame) -> dict[str, Any]:
    out = {}
    for key, part in [("todas", frame)] + list(frame.groupby("league")) + list(frame.groupby("h")):
        d = (part["p_oracle"] - part["p_market"]).abs()
        out[str(key)] = {"filas": int(len(d)), "mayor_3pts": float((d > 0.03).mean()),
                         "mayor_5pts": float((d > 0.05).mean()), "mediana_pts": float(d.median() * 100)}
    return out


def info_time(frame: pd.DataFrame) -> dict[str, Any]:
    """Hours before the game the market price really refers to (price_ts), per label and era:
    the label says when we decide, this says how old the news in the compared prices is."""
    hrs = (pd.to_datetime(frame["game_start_time"], utc=True) - pd.to_datetime(frame["price_ts"], utc=True))
    hrs = hrs / pd.Timedelta(hours=1)
    era = np.where(pd.to_datetime(frame["t"], utc=True) < pd.Timestamp(CUTOFF), "antes_jul", "desde_jul")
    out = {}
    for (h, e), part in hrs.groupby([frame["h"].to_numpy(), era]):
        out[f"{h} {e}"] = {"filas": int(len(part)), "mediana_h": float(part.median()),
                           "p10_h": float(part.quantile(0.1)), "p90_h": float(part.quantile(0.9))}
    return out


def popular(frame: pd.DataFrame, k: int = 5) -> dict[str, set[str]]:
    """Top-k teams per league by Polymarket volume of discovery-period games (known before the
    confirmation period; used to describe, never to select)."""
    disc = frame[frame["closed_time"] < CUTOFF].drop_duplicates("condition_id")
    out = {}
    for lg, part in disc.groupby("league"):
        vol = pd.concat([part[["label0", "volume_usd"]].rename(columns={"label0": "team"}),
                         part[["label1", "volume_usd"]].rename(columns={"label1": "team"})])
        out[lg] = set(vol.groupby("team")["volume_usd"].sum().nlargest(k).index)
    return out


def sides(frame: pd.DataFrame, boot: int, min_gap: float = 0.03) -> dict[str, Any]:
    """Rows where the oracle departs from the market by more than `min_gap`: which team it
    favours and what buying that team at the market price returned (before costs)."""
    f = frame[(frame["p_oracle"] - frame["p_market"]).abs() > min_gap].copy()
    if f.empty:
        return {}
    up = (f["p_oracle"] > f["p_market"]).to_numpy()  # the oracle likes team 0 more than the market
    price = np.where(up, f["p_market"], 1 - f["p_market"])
    paid = np.where(up, f["payout"], 1 - f["payout"])
    home = np.where(up, f["home0"].astype(bool), ~f["home0"].astype(bool))
    team = np.where(up, f["label0"], f["label1"])
    pop = popular(frame)
    is_pop = np.array([t in pop.get(lg, set()) for t, lg in zip(team, f["league"])])
    ret = paid / np.clip(price, 0.01, None) - 1.0
    cl = f["cluster"].to_numpy()
    groups = {"favorito": price >= 0.5, "no_favorito": price < 0.5, "local": home, "visitante": ~home,
              "equipo_popular": is_pop, "otro_equipo": ~is_pop}
    return {"filas": int(len(f)), "umbral_pts": min_gap * 100,
            **{k: {"parte": float(m.mean()), "retorno_sin_costos": mean_ci(ret[m], cl[m], boot)}
               for k, m in groups.items()}}


def fresh(frame: pd.DataFrame, boot: int) -> dict[str, Any]:
    """Kalshi at t (fresher than the market price) vs the synchronised read, same rows."""
    f = frame[np.isfinite(frame["p_kalshi_t"].to_numpy(dtype=float))]
    y = f["payout"].to_numpy(dtype=float)
    out = {"filas": int(len(f)), "brier_mercado": brier(f["p_market"].to_numpy(), y),
           "brier_kalshi_sincronizado": brier(f["p_oracle"].to_numpy(), y),
           "brier_kalshi_en_t": brier(f["p_kalshi_t"].to_numpy(), y)}
    era = np.where(pd.to_datetime(f["t"], utc=True) < pd.Timestamp(CUTOFF), "antes_jul", "desde_jul")
    for name in ("antes_jul", "desde_jul"):
        p, yy = f[era == name], y[era == name]
        out[name] = {"filas": int(len(p)), "brier_mercado": brier(p["p_market"].to_numpy(), yy),
                     "brier_kalshi_sincronizado": brier(p["p_oracle"].to_numpy(), yy),
                     "brier_kalshi_en_t": brier(p["p_kalshi_t"].to_numpy(), yy)}
    if len(f) >= 30:
        s = scoring.evaluate(f.assign(p_oracle=f["p_kalshi_t"]), cutoff=CUTOFF, half_spread=0.01, label="en_t",
                             n_boot=boot)
        out["ficha_en_t_NO_OPERABLE"] = summary(s, "kalshi en t (mira el futuro)", 0.01)
    return out


def by_moves(frame: pd.DataFrame) -> dict[str, Any]:
    """Brier of oracle and market per league, era and how often the market price had moved
    before the decision: a price that barely moved is a thin book, where the modelled 1-2 cent
    half spread is least believable."""
    f = frame.assign(_era=np.where(pd.to_datetime(frame["t"], utc=True) < pd.Timestamp(CUTOFF), "antes_jul", "desde_jul"),
                     _mv=pd.cut(frame["price_moves"], [-1, 0, 2, 5, 10, np.inf], labels=["0", "1-2", "3-5", "6-10", ">10"]))
    out: dict[str, Any] = {}
    for (lg, era, mv), part in f.groupby(["league", "_era", "_mv"], observed=True):
        y = part["payout"].to_numpy(dtype=float)
        out[f"{lg} {era} {mv}"] = {"filas": int(len(part)), "brier_oraculo": brier(part["p_oracle"].to_numpy(), y),
                                   "brier_mercado": brier(part["p_market"].to_numpy(), y),
                                   "brecha_media_pts": float((part["p_oracle"] - part["p_market"]).abs().mean() * 100)}
    return out


def sync_check(frame: pd.DataFrame) -> dict[str, Any]:
    """Mean |market price - Kalshi mid| with Kalshi read k hours before the market price became
    known (price_available_at): the k with the smallest gap is when the point's price really
    "happened" (k = bucket width means the bucket start)."""
    candles = _candles()
    f = frame.drop_duplicates(["condition_id", "price_available_at"])
    era = np.where(pd.to_datetime(f["price_available_at"], utc=True) < pd.Timestamp(CUTOFF), "antes_jul", "desde_jul")
    out: dict[str, Any] = {}
    for name in ("antes_jul", "desde_jul"):
        row = {}
        for k in (0, 1, 2, 3, 6, 9, 12):
            d = []
            for r in f[era == name].itertuples(index=False):
                at = pd.Timestamp(r.price_available_at) - pd.Timedelta(hours=k)
                km, _ = F.kalshi_pair_mid(candles.get(r.k0), candles.get(r.k1), at)
                if np.isfinite(km):
                    d.append(abs(km - r.p_market))
            row[f"{k}h"] = {"n": len(d), "brecha_media_pts": float(np.mean(d) * 100) if d else math.nan}
        out[name] = row
    return out


def _three_way(g: pd.DataFrame) -> dict[str, Any]:
    y = g["payout"].to_numpy(dtype=float)
    out = {"partidos": int(len(g)), "brier_cierre_dk": brier(g["p_close"].to_numpy(), y),
           "brier_polymarket": brier(g["pm_price"].to_numpy(), y),
           "horas_precio_polymarket_mediana": float(g["pm_age_h"].median()) if len(g) else math.nan}
    k = g[np.isfinite(g["k_start"].to_numpy(dtype=float))]
    if len(k):
        yk = k["payout"].to_numpy(dtype=float)
        out["con_kalshi"] = {"partidos": int(len(k)), "brier_cierre_dk": brier(k["p_close"].to_numpy(), yk),
                             "brier_polymarket": brier(k["pm_price"].to_numpy(), yk),
                             "brier_kalshi_inicio": brier(k["k_start"].to_numpy(), yk)}
    return out


def cierre(dec: pd.DataFrame) -> dict[str, Any]:
    """DraftKings close vs Polymarket's last price before the start (the last history point that
    started before it: as fresh as the history allows, not the tradable rule) and Kalshi's mid a
    minute before the start, on the same games. Not tradable: which price knows more at the start."""
    from pmidas.oracles.deportes_run import PRICES_PATH

    g = dec.drop_duplicates("condition_id")
    g = g[np.isfinite(g["p_close"].to_numpy(dtype=float)) & g["payout"].isin([0.0, 1.0])]
    if g.empty:
        return {}
    start = pd.to_datetime(g["game_start_time"], utc=True)
    g = F.price_by_start(g.assign(_start=start - pd.Timedelta(minutes=1)), PRICES_PATH, "_start")
    g = g[np.isfinite(g["pm_price"].to_numpy(dtype=float))]
    g = g.assign(pm_age_h=(pd.to_datetime(g["_start"], utc=True) - pd.to_datetime(g["pm_ts"], utc=True))
                 / pd.Timedelta(hours=1))
    candles = _candles()
    g = g.assign(k_start=[F.kalshi_pair_mid(candles.get(a), candles.get(b), t)[0] if isinstance(a, str) else np.nan
                          for a, b, t in zip(g["k0"], g["k1"], g["_start"])])
    out = {"todas": _three_way(g), "precio_polymarket_3h_o_menos": _three_way(g[g["pm_age_h"] <= 3.0])}
    for lg, part in g.groupby("league"):
        out[lg] = _three_way(part)
    return out


def apertura(dec: pd.DataFrame) -> dict[str, Any]:
    """Mean |line - Kalshi mid| at several hours before the start: where the open line agrees
    best with the book hints at when it was set (the close should agree best near 0 h)."""
    candles = _candles()
    g = dec.drop_duplicates("condition_id")
    g = g[g["k0"].notna()]
    out: dict[str, Any] = {}
    for lg, part in g.groupby("league"):
        row = {}
        for hrs in (72, 48, 36, 24, 18, 12, 6, 3, 1):
            d_open, d_close = [], []
            for r in part.itertuples(index=False):
                at = pd.Timestamp(r.game_start_time) - pd.Timedelta(hours=hrs)
                k, _ = F.kalshi_pair_mid(candles.get(r.k0), candles.get(r.k1), at)
                if np.isfinite(k):
                    d_open.append(abs(r.p_open - k) if np.isfinite(r.p_open) else np.nan)
                    d_close.append(abs(r.p_close - k) if np.isfinite(r.p_close) else np.nan)
            n = int(np.isfinite(d_open).sum()) if d_open else 0
            row[f"{hrs}h"] = {"n": n, "apertura_pts": float(np.nanmean(d_open) * 100) if n else math.nan,
                              "cierre_pts": float(np.nanmean(d_close) * 100) if n else math.nan}
        out[lg] = row
    return out


def pair_checks(pairs: pd.DataFrame) -> dict[str, Any]:
    """Share of paired games where ESPN's winner and Kalshi's result agree with Polymarket's
    payout of team 0: a check of the pairing and of the team sides. Reported, never used to
    drop rows (that would select on outcomes)."""
    from pmidas.oracles.deportes_run import load_scoreboards

    winners = {}
    for (lg, _), events in load_scoreboards(D.cache("espn_scoreboard")).items():
        for ev in events:
            for t in ev["teams"]:
                if t.get("winner") is not None:
                    winners[(lg, ev["id"], bool(t.get("home")))] = bool(t["winner"])
    results = {}
    for row in D.cache("kalshi_mercados").rows().values():
        for m in row.get("markets") or []:
            results[m["ticker"]] = m.get("result")
    out = {}
    for lg, part in pairs[pairs["espn_id"].notna() & pairs["payout"].isin([0.0, 1.0])].groupby("league"):
        e_ok = e_n = k_ok = k_n = 0
        for r in part.itertuples(index=False):
            w = winners.get((lg, r.espn_id, bool(r.home0)))
            if w is not None:
                e_n += 1
                e_ok += int(w == (r.payout == 1.0))
            res = results.get(r.k0) if isinstance(r.k0, str) else None
            if res in ("yes", "no"):
                k_n += 1
                k_ok += int((res == "yes") == (r.payout == 1.0))
        out[lg] = {"espn_n": e_n, "espn_acuerdo": e_ok / e_n if e_n else math.nan,
                   "kalshi_n": k_n, "kalshi_acuerdo": k_ok / k_n if k_n else math.nan}
    return out
