"""Backtest report of `posts.conteo`: rate-rule choice on discovery, frame, scoring per account
and pooled, taker vs. maker, gaps and capacity. Writes reports/oraculos/posts_frame.parquet and
posts_resultados.json/.md. Read only; output in Spanish."""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from pmidas.fsutil import write_text_atomic
from pmidas.oracles import posts as P
from pmidas.oracles import posts_data as D
from pmidas.oracles import posts_model as M
from pmidas.oracles import scoring
from pmidas.oracles.politica_data import Fetcher
from pmidas.oracles.report import _json_default, score_dict, score_lines
from pmidas.paths import REPORTS_DIR

__all__ = ["choose_config", "gaps", "run"]

log = logging.getLogger(__name__)

OUT_DIR = REPORTS_DIR / "oraculos"
CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)
SPREADS = (0.01, 0.02)
LL_FLOOR = M.LL_FLOOR  # an outage sample (count frozen, then a bulk load) must not decide the choice alone
MAIN_USERS = ("elonmusk", "realDonaldTrump")


def choose_config(models: dict[str, M.UserPosts], cutoff: datetime = CUTOFF) -> tuple[M.RateConfig, pd.DataFrame]:
    """Out-of-sample log-likelihood of every rate rule on synthetic windows settled before the
    cutoff (each scored with the dispersion fitted before its own decision). The simplest rule
    within 0.005 nats of the best pooled one wins: complexity must earn its place."""
    cut = M.hours(cutoff)
    rows = []
    for u, up in models.items():
        for cfg in M.CONFIGS:
            smp = M.samples(up, cfg, until=cut)
            if smp.empty:
                continue
            ll = np.maximum(M.oos_loglik(smp, M.DispersionFit(smp)), LL_FLOOR)
            rows.append({"user": u, "config": cfg.label, "k": cfg.k_days, "profile": cfg.profile,
                         "short_days": cfg.short_days, "short_w": cfg.short_w, "complexity": cfg.complexity,
                         "muestras": int(np.isfinite(ll).sum()), "ll": float(np.nanmean(ll)),
                         "ll_sum": float(np.nansum(ll))})
    tab = pd.DataFrame(rows)
    keys = ["config", "k", "profile", "short_days", "short_w", "complexity"]
    pooled = tab.groupby(keys, as_index=False).agg(ll_sum=("ll_sum", "sum"), n=("muestras", "sum"))
    pooled["ll"] = pooled["ll_sum"] / pooled["n"]
    best = pooled["ll"].max()
    ok = pooled[pooled["ll"] >= best - 0.005].sort_values(["complexity", "k", "short_w"])
    pick = ok.iloc[0]
    cfg = M.RateConfig(float(pick["k"]), str(pick["profile"]), short_days=float(pick["short_days"]),
                       short_w=float(pick["short_w"]))
    return cfg, tab.merge(
        pooled[["config", "ll"]].rename(columns={"ll": "ll_conjunto"}), on="config")


def gaps(frame: pd.DataFrame) -> dict[str, Any]:
    """How often |oracle - market| exceeds 3, 5 and 10 points, which side the outcome took, and
    where on the count line (leg_pos) the gaps sit."""
    d = frame["p_oracle"].to_numpy(float) - frame["p_market"].to_numpy(float)
    y = frame["payout"].to_numpy(float)
    right = np.sign(d) == np.sign(y - frame["p_market"].to_numpy(float))
    out: dict[str, Any] = {"filas": int(len(frame))}
    for thr in (0.03, 0.05, 0.10):
        big = np.abs(d) > thr
        sub = frame.loc[big].assign(_r=right[big], _up=d[big] > 0)
        by = {c: sub.groupby(c).agg(filas=("_r", "size"), a_favor_oraculo=("_r", "sum"), oraculo_mas_alto=("_up", "sum"))
              .reset_index().to_dict("records") for c in ("leg_pos", "leg_role")}
        out[f"brecha_{int(thr * 100)}"] = {
            "filas": int(big.sum()), "fraccion": float(big.mean()) if len(d) else math.nan,
            "eventos": int(frame.loc[big, "cluster"].nunique()), "a_favor_del_oraculo": int((right & big).sum()),
            "a_favor_del_mercado": int((~right & big).sum()), "por_posicion": by["leg_pos"], "por_papel": by["leg_role"]}
    return out


def brier_by(frame: pd.DataFrame, col: str) -> list[dict[str, Any]]:
    """Brier of oracle and market by a column (window kind, tracker dark or not), all rows."""
    y = frame["payout"].to_numpy(float)
    f = frame.assign(_bo=(frame["p_oracle"].to_numpy(float) - y) ** 2, _bm=(frame["p_market"].to_numpy(float) - y) ** 2)
    g = f.groupby(col).agg(filas=("_bo", "size"), ventanas=("window_id", "nunique"), brier_oraculo=("_bo", "mean"),
                           brier_mercado=("_bm", "mean"))
    return g.reset_index().to_dict("records")


def _maker(frame: pd.DataFrame) -> pd.DataFrame:
    """Upper bound for limit orders: filled at the history price with no fee (half spread 0)."""
    return frame.assign(fee_rate=0.0)


def _scores(frame: pd.DataFrame, label: str) -> list[tuple[str, scoring.OracleScore]]:
    out = [(f"{label}|taker|{hs:g}", scoring.evaluate(frame, cutoff=CUTOFF, half_spread=hs, label=f"{label}, {hs * 100:g}¢"))
           for hs in SPREADS]
    out.append((f"{label}|maker|0", scoring.evaluate(_maker(frame), cutoff=CUTOFF, half_spread=0.0,
                                                     label=f"{label}, maker (cota: al precio, sin comisión)")))
    return out


def _capacity(frame: pd.DataFrame, s: scoring.OracleScore, hs: float) -> dict[str, Any]:
    legs = frame.drop_duplicates("condition_id")
    out = {"patas": int(len(legs)), "volumen_mediano_pata": float(legs["volume_usd"].median()),
           "volumen_mediano_ventana": float(legs.groupby("window_id")["volume_usd"].sum().median())}
    if s.chosen_edge is not None:
        conf = frame["t"] >= pd.Timestamp(CUTOFF)
        tr = scoring.trades(frame[conf], half_spread=hs, min_edge=s.chosen_edge, weight=s.params["peso_usado"])
        out.update({"operaciones_confirmacion": int(len(tr)),
                    "volumen_mediano_patas_operadas": float(tr["volume_usd"].median()) if len(tr) else math.nan,
                    "volumen_total_patas_operadas": float(tr["volume_usd"].sum()) if len(tr) else 0.0})
    return out


def _baseline_brier(frame: pd.DataFrame, models: dict[str, M.UserPosts], cfg: M.RateConfig) -> dict[str, Any]:
    """Brier on the same discovery rows of the chosen rule and of the simplest one (k=7 d, flat)."""
    disc = frame[frame["closed_time"] < pd.Timestamp(CUTOFF)]
    out = {}
    for c in {cfg, M.RateConfig(7.0, "flat")}:
        fits = {u: M.DispersionFit(M.samples(models[u], c)) for u in disc["user"].unique()}
        p = P._oracle_columns(disc.drop(columns=["p_oracle"]), models, fits, c)["p_oracle"].to_numpy(float)
        ok = np.isfinite(p)
        out[c.label] = float(np.mean((p[ok] - disc["payout"].to_numpy(float)[ok]) ** 2))
    out["mercado"] = float(np.mean((disc["p_market"].to_numpy(float) - disc["payout"].to_numpy(float)) ** 2))
    return out


def run(*, own_prices: bool = True) -> int:
    mk, pts = D.load_universe()
    with Fetcher(D.CACHE_DIR, offline=True) as f:
        info = D.users(f, max_age_hours=None)
        posts = {u: D.load_posts(f, u) for u in D.USERS}
    models = P.user_models(posts, info)
    cfg, choice = choose_config(models)
    P.save_config(cfg, {"elegido_con": f"log-verosimilitud fuera de muestra antes de {CUTOFF.date()}"})
    print(f"Regla de tasa elegida en el descubrimiento: {cfg.label}")
    cov = mk[D.covered(mk, D.live_since(info)) & D.settled(mk)]
    points = P.market_points(cov, pts, (D.CACHE_DIR / "prices.duckdb") if own_prices else None)
    have = set(points["token_id"].astype(str))
    frame = P.build_frame(cov, points, models, cfg, quality=True)
    raw = P.build_frame(cov, points, models, cfg, quality=False)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(OUT_DIR / "posts_frame.parquet", index=False)
    res: dict[str, Any] = {
        "generado": datetime.now(UTC).isoformat(), "corte": CUTOFF.date().isoformat(), "regla": cfg.label,
        "eleccion_regla": choice.to_dict("records"), "conteos": frame.attrs.get("conteos", {}),
        "cobertura": {"patas_en_ventanas_medibles": int(len(cov)), "ventanas": int(cov["window_id"].nunique()),
                      "patas_con_historia": int(cov["token_id"].astype(str).isin(have).sum()),
                      "ventanas_en_marco": int(frame["window_id"].nunique())},
        "brier_descubrimiento_reglas": _baseline_brier(frame, models, cfg),
    }
    scores: list[tuple[str, scoring.OracleScore]] = []
    groups = [("todas", frame)] + [(u, frame[frame["user"] == u]) for u in MAIN_USERS if (frame["user"] == u).any()]
    others = frame[~frame["user"].isin(MAIN_USERS)]
    if len(others):
        groups.append(("otras_cuentas", others))
    for label, part in groups:
        if part["cluster"].nunique() >= 3:
            scores += _scores(part, label)
    stale = P.build_frame(cov, points, models, cfg, quality=True, as_of_rule="t")
    scores.append(("diagnostico_conteo_en_t|taker|0.01", scoring.evaluate(
        stale, cutoff=CUTOFF, half_spread=0.01, label="diagnóstico: conteo en t contra precio viejo (no operable), 1¢")))
    scores.append(("todas_sin_filtro|taker|0.01", scoring.evaluate(raw, cutoff=CUTOFF, half_spread=0.01,
                                                                   label="todas, sin filtro de calidad, 1¢")))
    low_side = frame[~frame["leg_pos"].isin(["hombro_alto", "cola_alta"]) & (frame["leg_role"] != "techo_abierto")]
    scores.append(("exploratoria_sin_lado_alto|taker|0.01", scoring.evaluate(
        low_side, cutoff=CUTOFF, half_spread=0.01,
        label="EXPLORATORIA (elegida viendo la confirmación): sin hombro ni cola alta, 1¢")))
    for h, part in frame.groupby("h"):
        if part["cluster"].nunique() >= 3:
            scores.append((f"h={h}|taker|0.01", scoring.evaluate(part, cutoff=CUTOFF, half_spread=0.01, label=f"h={h}, 1¢")))
    res["puntajes"] = {k: score_dict(s) for k, s in scores}
    res["brechas"] = {label: gaps(part) for label, part in groups}
    main = dict(scores)
    res["capacidad"] = {label: _capacity(part, main[f"{label}|taker|0.01"], 0.01)
                        for label, part in groups if f"{label}|taker|0.01" in main}
    res["mezcla_confirmacion"] = {}
    for label, part in groups:
        sc = main.get(f"{label}|taker|0.01")
        if sc is None:
            continue
        conf = part[part["t"] >= pd.Timestamp(CUTOFF)]
        w = float(sc.params["peso_usado"])
        bg = scoring.brier_gain(conf.assign(p_oracle=scoring.blend(conf, w)))
        g = bg["ganancia"]
        res["mezcla_confirmacion"][label] = {"peso": w, "filas": bg["filas"], "brier_mezcla": bg["brier_oraculo"],
                                             "brier_mercado": bg["brier_mercado"],
                                             "ganancia": [g.value, g.ci_low, g.ci_high, g.n]}
    res["brier_por_tipo"] = brier_by(frame, "window_kind")
    res["brier_rastreador_caido"] = brier_by(frame.assign(caido=np.where(frame["dark_h"] > 2.0, "sí (>2 h sin importar)", "no")),
                                             "caido")
    res["brier_por_cuenta"] = brier_by(frame, "user")
    res["brier_por_posicion"] = brier_by(frame, "leg_pos")
    res["brier_por_papel"] = brier_by(frame, "leg_role")
    res["brier_por_cuenta_y_periodo"] = brier_by(
        frame.assign(_g=frame["user"] + np.where(frame["t"] >= pd.Timestamp(CUTOFF), " confirmación", " descubrimiento")), "_g")
    res["por_cuenta"] = (frame.groupby("user").agg(filas=("t", "size"), ventanas=("window_id", "nunique"))
                         .reset_index().to_dict("records"))
    write_text_atomic(OUT_DIR / "posts_resultados.json",
                      json.dumps(res, ensure_ascii=False, indent=2, default=_json_default))
    write_text_atomic(OUT_DIR / "posts_resultados.md", "\n".join(_markdown(res, scores, choice)))
    for k, s in scores:
        if "|taker|0.01" in k or "|maker|" in k:
            print("\n".join(score_lines(s)))
    print(f"Informe: {OUT_DIR / 'posts_resultados.md'}")
    return 0


def _markdown(res: dict[str, Any], scores: list[tuple[str, scoring.OracleScore]], choice: pd.DataFrame) -> list[str]:
    lines = ["# Oráculo posts.conteo — backtest", "", f"Generado el {res['generado'][:16]} UTC; corte {res['corte']}.",
             "", f"Regla de tasa elegida en el descubrimiento: **{res['regla']}**.", "",
             "| Cuenta | Regla | Muestras | Log-verosimilitud media | Conjunta |", "|---|---|---:|---:|---:|"]
    for r in choice.sort_values(["user", "ll"], ascending=[True, False]).groupby("user").head(3).itertuples():
        lines.append(f"| {r.user} | {r.config} | {r.muestras} | {r.ll:.3f} | {r.ll_conjunto:.3f} |")
    lines += ["", f"Brier en las filas del descubrimiento: {res['brier_descubrimiento_reglas']}", "",
              f"Cobertura: {res['cobertura']}", "", f"Conteos del marco: {res['conteos']}", ""]
    for label, g in res["brechas"].items():
        lines.append(f"Brechas ({label}): " + "; ".join(
            f">{k.split('_')[1]} pts: {v['filas']} filas ({v['fraccion']:.1%}), a favor del oráculo {v['a_favor_del_oraculo']}, "
            f"del mercado {v['a_favor_del_mercado']}" for k, v in g.items() if k.startswith("brecha")))
    lines += ["", f"Capacidad: {res['capacidad']}", "", f"Mezcla (peso del descubrimiento) en la confirmación: "
              f"{res['mezcla_confirmacion']}", "", f"Brier por tipo de ventana: {res['brier_por_tipo']}", "",
              f"Brier con el rastreador caído: {res['brier_rastreador_caido']}", "",
              f"Brier por cuenta: {res['brier_por_cuenta']}", "", f"Brier por posición: {res['brier_por_posicion']}", "",
              f"Brier por papel de la pata: {res['brier_por_papel']}", ""]
    for _, s in scores:
        lines += score_lines(s)
    return lines
