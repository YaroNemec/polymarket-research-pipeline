"""Checks behind the football oracle's numbers: is the pairing right, is what failed to pair
unrelated to the outcome, how stale are the prices, and were the "pre-closing" odds really
public when we say they were.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from pmidas.oracles import futbol_frame as F
from pmidas.oracles import futbol_model as M

__all__ = ["by_outcome", "coverage", "disagreement", "match_stats", "payout_check", "price_age", "timing_from_odds",
           "timing_from_prices", "unmatched_check"]

CUTOFF = pd.Timestamp("2026-07-01", tz="UTC")


def _r(x: float, nd: int = 4) -> float | None:
    return round(float(x), nd) if x is not None and math.isfinite(float(x)) else None


def _window(res: F.MatchResult) -> pd.DataFrame:
    """football-data matches dated within the span of each league's Polymarket events."""
    span = res.events.assign(_d=pd.to_datetime(res.events["date_pm"])).groupby("league")["_d"].agg(["min", "max"])
    m = res.matches.join(span, on="league")
    d = pd.to_datetime(m["date"])
    return m[(d >= m["min"]) & (d <= m["max"])]


def match_stats(res: F.MatchResult) -> dict[str, Any]:
    win = _window(res)
    rows = []
    for code, e in res.events.groupby("league"):
        f = win[win["league"] == code]
        rows.append({"liga": code, "eventos_pm": int(len(e)), "eventos_pm_emparejados": int(e["matched"].sum()),
                     "partidos_fd": int(len(f)), "partidos_fd_emparejados": int(f["event_id"].notna().sum())})
    ev, fd = res.events, win
    return {
        "eventos_pm": int(len(ev)), "eventos_pm_emparejados": int(ev["matched"].sum()),
        "tasa_pm": _r(ev["matched"].mean()), "partidos_fd_en_ventana": int(len(fd)),
        "partidos_fd_emparejados": int(fd["event_id"].notna().sum()), "tasa_fd": _r(fd["event_id"].notna().mean()),
        "por_liga": rows,
        "nombres_por_calendario": int((res.teams["source"] == "calendario").sum()),
        "nombres_por_alias": int((res.teams["source"] == "alias").sum()),
        "nombres_con_similitud_baja": res.teams[res.teams["similarity"] < 0.5][
            ["league", "team_fd", "team_pm", "votes"]].to_dict(orient="records"),
    }


def unmatched_check(res: F.MatchResult) -> dict[str, Any]:
    """Results of paired vs unpaired football-data matches (chi-square on H/D/A) and the draw
    rate of paired vs unpaired Polymarket events: if pairing failed more often for some
    outcomes, the sample would be biased."""
    from scipy.stats import chi2_contingency

    fd = _window(res)
    fd = fd[fd["result"].isin(M.OUTCOMES)]
    tab = pd.crosstab(fd["event_id"].notna(), fd["result"])
    p_fd = float(chi2_contingency(tab.to_numpy())[1]) if tab.shape == (2, 3) else math.nan
    shares = (tab.div(tab.sum(axis=1), axis=0).round(4).rename(index={True: "emparejados", False: "sin_pareja"})
              .to_dict(orient="index"))
    # Polymarket side: events dated inside the football-data file of their league (a file that
    # stops in August cannot pair November games), split into postponed (closed 2+ days after
    # the scheduled kickoff: the game moved) and the rest.
    span = res.matches.assign(_d=pd.to_datetime(res.matches["date"])).groupby("league")["_d"].agg(["min", "max"])
    ev = res.events.join(span, on="league")
    d = pd.to_datetime(ev["date_pm"])
    ev = ev[(d >= ev["min"] - pd.Timedelta(days=1)) & (d <= ev["max"] + pd.Timedelta(days=1)) & ev["draw_paid"].notna()]
    late = pd.to_datetime(ev["closed"], utc=True) - pd.to_datetime(ev["kickoff"], utc=True)
    grp = np.where(late > pd.Timedelta(days=2), "sin_pareja_aplazados", "sin_pareja_otros")
    ev = ev.assign(_grp=np.where(ev["matched"], "emparejados", grp))
    rate = ev.groupby("_grp")["draw_paid"].apply(lambda s: (s >= 0.5).mean())
    core = ev[ev["_grp"] != "sin_pareja_aplazados"]
    t2 = pd.crosstab(core["matched"], core["draw_paid"] >= 0.5)
    p_pm = float(chi2_contingency(t2.to_numpy())[1]) if t2.shape == (2, 2) else math.nan
    return {"fd_resultados": shares, "fd_p_chi2": _r(p_fd),
            "fd_n": {str(k): int(v) for k, v in tab.sum(axis=1).items()},
            "pm_tasa_empate": {k: _r(v) for k, v in rate.items()},
            "pm_n": {k: int(v) for k, v in ev["_grp"].value_counts().items()},
            "pm_p_chi2_sin_aplazados": _r(p_pm),
            "pm_sin_pareja_por_liga": {k: int(v) for k, v in ev[~ev["matched"]]["league"].value_counts().items()}}


def payout_check(rows: pd.DataFrame) -> dict[str, Any]:
    bad = rows[~rows["result_ok"].astype(bool)]
    return {"filas": int(len(rows)), "desacuerdos": int(len(bad)),
            "casos": bad[["league", "date", "home_fd", "away_fd", "result", "outcome", "question", "payout"]]
            .astype(str).to_dict(orient="records")[:20]}


def _period(df: pd.DataFrame) -> np.ndarray:
    return np.where(pd.to_datetime(df["t"], utc=True) < CUTOFF, "descubrimiento", "confirmacion")


def coverage(dec: pd.DataFrame, frame: pd.DataFrame) -> dict[str, Any]:
    out = {}
    for label in F.LABELS:
        d, f = dec[dec["h"] == label], frame[frame["h"] == label]
        out[label] = {
            "decisiones": int(len(d)), "con_precio": int(len(f)), "eventos_con_precio": int(f["event_id"].nunique()),
            "por_grupo": {g: int(n) for g, n in f.groupby("group").size().items()},
            "por_periodo": {p: int(n) for p, n in pd.Series(_period(f)).value_counts().items()},
            "fuente": {s: int(n) for s, n in f["fuente"].value_counts().items()},
        }
    return out


def price_age(frame: pd.DataFrame) -> dict[str, Any]:
    """Hours between the moment the price became known and the decision (0 = fresh)."""
    out = {}
    for (label, per), g in frame.assign(_p=_period(frame)).groupby(["h", "_p"]):
        a = g["price_age_h"].to_numpy(dtype=float)
        out[f"{label}|{per}"] = {"filas": int(len(a)), "p10": _r(np.nanquantile(a, 0.1), 2),
                                 "mediana": _r(np.nanmedian(a), 2), "p90": _r(np.nanquantile(a, 0.9), 2),
                                 "hasta_30min": _r(float(np.mean(a <= 0.5)))}
    return out


def disagreement(frame: pd.DataFrame) -> dict[str, Any]:
    """How often the Polymarket price differs from the de-vigged Pinnacle probability (and from
    the oracle) by more than 3 and 5 points."""
    out = {}
    for (label, per), g in frame.assign(_p=_period(frame)).groupby(["h", "_p"]):
        m = g["p_market"].to_numpy(dtype=float)
        entry = {}
        for name, col in (("pinnacle", "p_pinnacle"), ("oraculo", "p_oracle")):
            v = g[col].to_numpy(dtype=float)
            ok = np.isfinite(v)
            d = np.abs(m[ok] - v[ok])
            entry[name] = {"filas": int(ok.sum()), "mas_de_3pt": _r(np.mean(d > 0.03)) if ok.any() else None,
                           "mas_de_5pt": _r(np.mean(d > 0.05)) if ok.any() else None,
                           "media_abs": _r(np.mean(d)) if ok.any() else None}
        out[f"{label}|{per}"] = entry
    return out


def by_outcome(frame: pd.DataFrame) -> dict[str, Any]:
    """Per label and side (H home win, D draw, A away win): mean oracle and market probability,
    how often it happened, and both Brier scores. Shows where the two disagree on purpose."""
    out = {}
    for (label, o), g in frame.groupby(["h", "outcome"]):
        y, po, pm = (g[c].to_numpy(dtype=float) for c in ("payout", "p_oracle", "p_market"))
        out[f"{label}|{o}"] = {"filas": int(len(g)), "oraculo": _r(po.mean()), "mercado": _r(pm.mean()),
                               "real": _r(y.mean()), "brier_oraculo": _r(np.mean((po - y) ** 2)),
                               "brier_mercado": _r(np.mean((pm - y) ** 2))}
    return out


def timing_from_odds(matches: pd.DataFrame) -> dict[str, Any]:
    """|pre-closing - closing| home probability by weekday of the game (market average,
    proportional). If the pre-closing odds are Friday/Tuesday quotes, the gap grows with the
    time from collection to kickoff (Monday > Sunday > Saturday, Thursday > Wednesday)."""
    m = matches[matches["result"].isin(M.OUTCOMES)]
    pre = M.devig(M.odds_matrix(m, "Avg", "pre"), "proporcional")[:, 0]
    close = M.devig(M.odds_matrix(m, "Avg", "cierre"), "proporcional")[:, 0]
    ok = np.isfinite(pre) & np.isfinite(close)
    lead = ((pd.to_datetime(m["kickoff_fd"], utc=True) - M.collection_times(m["date"]).set_axis(m.index))
            / pd.Timedelta(hours=1)).to_numpy()
    df = pd.DataFrame({"dia": pd.to_datetime(m["date"]).dt.day_name().to_numpy()[ok], "gap": np.abs(pre - close)[ok],
                       "lead": lead[ok]})
    g = df.groupby("dia").agg(partidos=("gap", "size"), dif_media=("gap", "mean"),
                              horas_desde_recoleccion=("lead", "median"))
    return {d: {k: _r(v, 4) for k, v in r.items()} for d, r in g.round(4).to_dict(orient="index").items()}


OFFSETS_H = (-48, -24, -12, -6, -3, 0, 3, 6, 12, 18)


def timing_from_prices(built: Any) -> dict[str, Any]:
    """Mean |p_oracle - Polymarket price| with the price read at as_of + offset, for "previa"
    rows after the cutoff (3 h histories) of weekend games with 19+ hours from collection to
    kickoff, on the rows priced at every offset. Pre-closing odds collected when we say should
    sit closest to the market around offset 0 to +3 h; a minimum much later would mean the
    quotes were taken later than the stated time (look-ahead)."""
    from pmidas.explorer.snapshot import open_for_reading

    dec = built.decisions
    d = dec[(dec["h"] == "previa") & (pd.to_datetime(dec["t"], utc=True) >= CUTOFF)]
    d = d[(d["kickoff"] - d["as_of"]) >= pd.Timedelta(hours=19)]
    if d.empty:
        return {"filas": 0}
    shifted = []
    for off in OFFSETS_H:
        s = d.assign(t=d["as_of"] + pd.Timedelta(hours=off), _off=off)
        s = s[(s["t"] < s["kickoff"]) & (pd.to_datetime(s["start_time"], utc=True) < s["t"])]
        shifted.append(s)
    all_rows = pd.concat(shifted, ignore_index=True)
    store = open_for_reading() if all_rows["explorer_prices"].astype(bool).any() else None
    try:
        priced = F.attach_prices(all_rows, store=store)
    finally:
        if store is not None:
            store.close()
    priced = priced[np.isfinite(priced["p_market"].to_numpy(dtype=float))]
    full = priced.groupby("condition_id")["_off"].nunique()
    keep = set(full[full == len(OFFSETS_H)].index)
    p = priced[priced["condition_id"].isin(keep)]
    close = M.devig(M.odds_matrix(p, "Avg", "cierre"), "proporcional")
    idx = p["outcome"].map({o: i for i, o in enumerate(M.OUTCOMES)}).to_numpy()
    p = p.assign(d_pre=np.abs(p["p_oracle"] - p["p_market"]),
                 d_close=np.abs(close[np.arange(len(p)), idx] - p["p_market"]))
    g = p.groupby("_off").agg(filas=("d_pre", "size"), previa_vs_precio=("d_pre", "mean"),
                              cierre_vs_precio=("d_close", "mean"))
    return {"mercados": len(keep), "por_desfase_h": {int(k): {c: _r(v) for c, v in r.items()}
                                                     for k, r in g.to_dict(orient="index").items()},
            "generado": datetime.now(UTC).isoformat()}
