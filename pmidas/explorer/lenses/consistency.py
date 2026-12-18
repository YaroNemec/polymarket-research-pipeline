"""Lens "consistencia": how many accounts win consistently, and how many would by luck alone?

Data: the random control sample (pmidas.explorer.sample), not the leaderboard, so the share
of winners is not inflated by survivorship. Market metadata (fees, closing times) comes
from the main store.

PRE-REGISTERED DEFINITIONS (written before looking at any result; the thresholds below are
the primary ones, the sensitivity table varies each of them):

- Unit: a resolved position (CLOSED, or REDEEMABLE = resolved but not yet redeemed). Its PnL
  is the API's total PnL (realized + value at resolution), net of fees; its cost is
  avg_price x shares bought; its month is the market's closing month (the position's last
  event when the market is not in the store).
- Covered months: from the wallet's first position (or, when its closed positions were
  truncated at the fetch cap, the month after the oldest one fetched) through END_MONTH
  (2026-11, the last complete month). Months outside are never counted.
- Active month: >= 5 resolved positions in the month.
- Consistent winner: >= 6 active months, >= 75% of them with PnL > 0, total PnL over active
  months > 0 and t = mean / sd * sqrt(n) of monthly PnL >= 2.
- Null model (zero skill, fair prices; code in pmidas/explorer/null_model.py): the same positions (count, month, shares, entry
  price) but each one wins with probability equal to its entry price and pays the market's
  taker fee once. Simulated N_SIMS times. Holding to resolution is the most volatile way to
  trade, so the null is generous to luck for traders who exit early. Also simulated without
  fees (even more generous) and with a small edge (+1c, +2c per share).
- Skill per wallet: p-value of its total PnL (active months) under the null, then
  Benjamini-Hochberg at q = 0.10 across wallets with >= 3 active months. (Implementation note
  added after the pilot: the p-value is min(1, 3 x min(replay p of the total, its Bernstein
  bound, replay p of the monthly t-statistic)), with 5000 more replays for wallets near the
  floor, because 400 replays cannot produce the p < 1e-4 that BH needs across thousands of
  wallets, and the total alone misses steady low-variance winners.)
- Persistence: period A = months <= 2026-06, period B = 2026-07..END_MONTH. Wallets with
  >= 20 resolved positions in A and >= 10 in B. Rank on total PnL in A (what a leaderboard
  shows); top decile vs the rest, measured on PnL per dollar in B.
- Weights: a wallet's chance to enter the sample grows with the number of frame markets it
  traded; each wallet is weighted by 1 / pi with pi = 1 - prod_s (1 - f_s) ** k_s.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd

from pmidas.explorer.lenses.base import LensResult, StrategyCard
from pmidas.explorer.null_model import (
    END_MONTH, N_SIMS, PRIMARY, SENSITIVITY, Panel, Rules, build_panel, classify, combined_pvalues, observed_wm_pnl,
    simulate,
)
from pmidas.explorer.stats import Estimate, benjamini_hochberg, ratio_estimate, wilson

SPLIT_MONTH = "2026-06"  # last month of period A


# --------------------------------------------------------------------------------- weights


def weighted_share(flags: np.ndarray, weights: np.ndarray, seed: int = 0) -> Estimate:
    ids = np.arange(len(flags))
    return ratio_estimate(weights * flags.astype(float), weights, ids, seed=seed)


# --------------------------------------------------------------------------- persistence


def persistence(panel: Panel, split: str = SPLIT_MONTH, min_a: int = 20, min_b: int = 10,
                seed: int = 0) -> dict[str, Any]:
    """Top decile on period-A total PnL vs the rest, on PnL per dollar in period B."""
    d = panel.pos.assign(period=np.where(panel.pos["month"] <= split, "A", "B"))
    g = d.groupby(["wallet", "period"]).agg(n=("pnl", "size"), pnl=("pnl", "sum"), cost=("cost", "sum")).unstack()
    g = g.fillna(0.0)
    if ("n", "A") not in g or ("n", "B") not in g:
        return {"eligible": 0}
    g = g[(g[("n", "A")] >= min_a) & (g[("n", "B")] >= min_b)]
    if len(g) < 20:
        return {"eligible": int(len(g))}
    cut = g[("pnl", "A")].quantile(0.9)
    top = g[("pnl", "A")] >= cut
    out: dict[str, Any] = {"eligible": int(len(g)), "top_n": int(top.sum())}
    for name, mask in (("top", top), ("rest", ~top)):
        sub = g[mask]
        est = ratio_estimate(sub[("pnl", "B")], sub[("cost", "B")], np.arange(len(sub)), seed=seed)
        wins = int((sub[("pnl", "B")] > 0).sum())
        out[name] = {"roi_b": est, "share_profitable_b": wins / len(sub), "ci": wilson(wins, len(sub))}
    rng = np.random.default_rng(seed)
    t_idx, r_idx = np.flatnonzero(top.to_numpy()), np.flatnonzero(~top.to_numpy())
    pb, cb = g[("pnl", "B")].to_numpy(), g[("cost", "B")].to_numpy()
    diffs = []
    for _ in range(2000):
        a, b = rng.choice(t_idx, len(t_idx)), rng.choice(r_idx, len(r_idx))
        if cb[a].sum() > 0 and cb[b].sum() > 0:
            diffs.append(pb[a].sum() / cb[a].sum() - pb[b].sum() / cb[b].sum())
    lo, hi = np.quantile(diffs, [0.025, 0.975])
    diff = out["top"]["roi_b"].value - out["rest"]["roi_b"].value
    out["diff"] = Estimate(float(diff), float(lo), float(hi), int(len(g)))
    roi_a = g[("pnl", "A")] / g[("cost", "A")].replace(0, np.nan)
    roi_b = g[("pnl", "B")] / g[("cost", "B")].replace(0, np.nan)
    out["spearman_roi"] = float(roi_a.corr(roi_b, method="spearman"))
    return out


# ------------------------------------------------------------------------------- capital


def capital_profile(pos: pd.DataFrame) -> pd.DataFrame:
    """Per wallet: median position cost, median monthly deployed cost and peak concurrent
    capital (sum of costs of positions open at once, from first entry to resolution)."""
    rows = []
    for w, g in pos.groupby("wallet"):
        start = pd.to_datetime(g["first_entry"], utc=True)
        end = pd.to_datetime(g["resolved_at"], utc=True)
        ok = start.notna() & end.notna()
        t = np.concatenate([start[ok].astype("int64").to_numpy(), end[ok].astype("int64").to_numpy()])
        c = g["cost"][ok].to_numpy()
        delta = np.concatenate([c, -c])
        order = np.lexsort((delta, t))  # at equal times close first: no double counting
        peak = float(np.max(np.cumsum(delta[order]), initial=0.0))
        by_month = g.groupby("month")
        rows.append((w, float(g["cost"].median()), float(by_month["cost"].sum().median()), peak,
                     float(by_month["pnl"].sum().mean())))
    return pd.DataFrame(rows, columns=["wallet", "median_position", "median_month_cost", "peak_capital",
                                       "mean_month_pnl"])


# ------------------------------------------------------------------------------- the lens


def _fmt(e: Estimate, pct: bool = True) -> str:
    if pct:
        return f"{100 * e.value:.2f} % [{100 * e.ci_low:.2f}, {100 * e.ci_high:.2f}]"
    return f"{e.value:+.3f} [{e.ci_low:+.3f}, {e.ci_high:+.3f}]"


class ConsistencyLens:
    name = "consistencia"
    question = ("¿Cuántas cuentas ganan de forma consistente en Polymarket, cuántas lo harían solo por suerte, "
                "y los que ganaron antes siguen ganando?")

    def run(self, store: Any, **params: Any) -> LensResult:
        return run_cached(store, params)[1]


LENS = ConsistencyLens()
_CACHE: dict[tuple, tuple[dict[str, Any], LensResult]] = {}


def sample_path_for(store: Any, params: Mapping[str, Any]) -> Path:
    """The sample store: `sample_db` if given, else explorer_sample.duckdb next to the store being
    read (data/ for the real snapshot; a test's own folder for a test store)."""
    if params.get("sample_db"):
        return Path(params["sample_db"])
    from pmidas.explorer.sample import SAMPLE_DB  # noqa: PLC0415

    where = getattr(store, "path", None)
    return Path(where).parent / SAMPLE_DB.name if isinstance(where, Path) else SAMPLE_DB


def no_data(lens: str, question: str, why: str) -> LensResult:
    return LensResult(lens=lens, question=question, answer=f"Sin datos: {why}",
                      caveats=("Recolectar la muestra: pmidas explore sample recolectar --wallets 3000",))


def run_cached(store: Any, params: Mapping[str, Any]) -> tuple[dict[str, Any] | None, LensResult]:
    """Load the sample and analyze it once per (snapshot, sample, parameters) in this process:
    the winners lens needs the same result and the replays take minutes. Without a sample (or
    with an empty one) the result is a clean "sin datos" and the data is None."""
    from pmidas.explorer.sample import load_sample  # noqa: PLC0415

    path = sample_path_for(store, params)
    if not path.exists():
        return None, no_data(LENS.name, LENS.question, f"no hay muestra de wallets en {path}.")
    data = load_sample(store, path, end_month=params.get("end_month", END_MONTH))
    if data["positions"].empty or not len(data["weights"]):
        return None, no_data(LENS.name, LENS.question, "la muestra no tiene wallets completos todavía.")
    n_sims, seed = int(params.get("n_sims", N_SIMS)), int(params.get("seed", 0))
    key = (str(data.get("main_time")), str(data.get("sample_time")), len(data["weights"]), data["end_month"],
           n_sims, seed)
    if key not in _CACHE:
        _CACHE.clear()
        _CACHE[key] = (data, analyze(data, n_sims=n_sims, seed=seed))
    return _CACHE[key]


def analyze(data: dict[str, Any], *, n_sims: int = N_SIMS, seed: int = 0) -> LensResult:
    panel = build_panel(data["positions"], data["start_month"], data["end_month"], all_wallets=data["weights"].index)
    weights = data["weights"].reindex(panel.wallets).fillna(data["weights"].median() if len(data["weights"]) else 1.0)
    w = weights.to_numpy()
    obs = observed_wm_pnl(panel)
    rules_all = (PRIMARY, *SENSITIVITY)
    observed = [classify(panel, obs, r) for r in rules_all]
    sims = {
        "nulo": simulate(panel, rules_all, n_sims=n_sims, seed=seed),
        "nulo_sin_comision": simulate(panel, (PRIMARY,), n_sims=max(50, n_sims // 4), fees=False, seed=seed + 1),
        "ventaja_1c": simulate(panel, (PRIMARY,), n_sims=max(50, n_sims // 4), edge=0.01, seed=seed + 2),
        "ventaja_2c": simulate(panel, (PRIMARY,), n_sims=max(50, n_sims // 4), edge=0.02, seed=seed + 3),
        "nulo_mixto": simulate(panel, (PRIMARY,), n_sims=n_sims, mixed=True, seed=seed + 4),
    }
    testable = observed[0]["n_active"] >= 3
    pvals, skill = {}, {}
    for key in ("nulo", "nulo_mixto"):
        pvals[key] = combined_pvalues(panel, observed[0]["total"], sims[key]["totals"], mixed=key == "nulo_mixto",
                                      seed=seed + 5, observed_t=observed[0]["t"], sim_t=sims[key]["t"])
        skill[key] = np.zeros(len(panel.wallets), dtype=bool)
        skill[key][testable] = benjamini_hochberg(pvals[key][testable], q=0.10)
    return report(data, panel, w, observed, rules_all, sims, pvals, skill, testable, seed)


def null_share(cons: np.ndarray, w: np.ndarray) -> tuple[float, float, float]:
    """Mean and 95% band of the weighted share of consistent winners across simulations."""
    shares = (cons * w[None, :]).sum(axis=1) / w.sum()
    return float(shares.mean()), float(np.quantile(shares, 0.025)), float(np.quantile(shares, 0.975))


def make_card(per: dict[str, Any], period: tuple[str, str], events: int, trades: int) -> StrategyCard | None:
    if "top" not in per:
        return None
    roi = per["top"]["roi_b"]
    verdict = "prometedora" if roi.ci_low > 0 and per["diff"].ci_low > 0 else (
        "dudosa" if roi.value > 0 else "descartada")
    return StrategyCard(
        lens="consistencia", name="consistencia.copiar_decil_superior",
        title="Seguir al 10 % de wallets con más PnL en el periodo anterior",
        description=("Regla: entre los wallets de la muestra aleatoria con >= 20 posiciones resueltas hasta "
                     f"{SPLIT_MONTH}, elegir el decil con más PnL total y replicar sus posiciones nuevas. La ventaja "
                     "medida es la que ELLOS obtuvieron fuera de muestra; quien copia entra después y a peor "
                     "precio, así que no es todavía una hoja programable: haría falta medir el precio de entrada "
                     "de un copiador."),
        edge_per_dollar=roi, events=events, trades=trades, hold_days_median=None, annualized_return=None,
        worst_case="sin medir para un copiador",
        max_drawdown=None, capacity_usd_per_day=None, speed_dependence="alta", period=period, verdict=verdict,
        caveats=("Ventaja de los propios wallets, no de un copiador.",
                 "La muestra exige actividad en el periodo B: los que dejaron de operar no cuentan.",
                 f"Diferencia con el resto: {per['diff']}"),
        details={"eligible": per["eligible"], "top_n": per["top_n"],
                 "spearman_roi_a_b": per.get("spearman_roi"), "rest_roi_b": per["rest"]["roi_b"].value},
    )


def finite(x: float) -> float | None:
    return None if x is None or not math.isfinite(x) else float(x)


def _boot_sum(w: np.ndarray, flags: np.ndarray, seed: int) -> tuple[float, float, float]:
    """Estimated population count sum(w * flag) with a wallet bootstrap band."""
    rng = np.random.default_rng(seed)
    x = w * flags
    draws = [x[rng.integers(0, len(x), len(x))].sum() for _ in range(1000)] if len(x) else [0.0]
    return float(x.sum()), float(np.quantile(draws, 0.025)), float(np.quantile(draws, 0.975))


def _rule_label(r: Rules) -> str:
    return f">={r.min_positions} pos/mes, >={r.min_months} meses, >={100 * r.min_share:.0f}% positivos, t>={r.min_t:g}"


def report(data: dict[str, Any], panel: Panel, w: np.ndarray, observed: list[dict[str, np.ndarray]],
           rules_all: tuple[Rules, ...], sims: dict[str, dict[str, np.ndarray]], pvals_all: dict[str, np.ndarray],
           skill_all: dict[str, np.ndarray], testable: np.ndarray, seed: int) -> LensResult:
    n = len(panel.wallets)
    pvals, skill, skill_mixed = pvals_all["nulo"], skill_all["nulo"], skill_all["nulo_mixto"]
    luck_mixed = null_share(sims["nulo_mixto"]["consistent"][0], w)
    skill_mixed_share = weighted_share(skill_mixed, w, seed)
    skill_mixed_count = _boot_sum(w, skill_mixed.astype(float), seed)
    prim = observed[0]
    pop = _boot_sum(w, np.ones(n), seed)
    share = weighted_share(prim["consistent"], w, seed)
    count = _boot_sum(w, prim["consistent"].astype(float), seed)
    luck = null_share(sims["nulo"]["consistent"][0], w)
    luck_free = null_share(sims["nulo_sin_comision"]["consistent"][0], w)
    edge1 = null_share(sims["ventaja_1c"]["consistent"][0], w)
    edge2 = null_share(sims["ventaja_2c"]["consistent"][0], w)
    skill_share = weighted_share(skill, w, seed)
    skill_count = _boot_sum(w, skill.astype(float), seed)
    profitable = weighted_share(prim["total"] > 0, w, seed)
    sens = []
    for i, r in enumerate(rules_all):
        obs_share = weighted_share(observed[i]["consistent"], w, seed)
        nm = null_share(sims["nulo"]["consistent"][i], w)
        sens.append({"regla": _rule_label(r), "observado_pct": 100 * obs_share.value,
                     "ic_bajo_pct": 100 * obs_share.ci_low, "ic_alto_pct": 100 * obs_share.ci_high,
                     "suerte_pct": 100 * nm[0], "suerte_banda_alta_pct": 100 * nm[2],
                     "wallets_en_muestra": int(observed[i]["consistent"].sum()),
                     "estimado_cuentas": float(pop[0] * obs_share.value)})
    per = persistence(panel, seed=seed)
    winners = panel.wallets[prim["consistent"]]
    cap = capital_profile(panel.pos) if {"first_entry", "resolved_at"} <= set(panel.pos.columns) else pd.DataFrame()
    cap_rows = []
    if len(cap):
        for label, sel in (("ganadores consistentes", cap["wallet"].isin(winners)),
                           ("con habilidad (BH 10 %)", cap["wallet"].isin(panel.wallets[skill | skill_mixed])),
                           ("todos", cap["wallet"].notna())):
            sub = cap[sel]
            if len(sub):
                cap_rows.append({"grupo": label, "wallets": int(len(sub)),
                                 "posicion_mediana_usd": float(sub["median_position"].median()),
                                 "costo_mensual_mediano_usd": float(sub["median_month_cost"].median()),
                                 "capital_pico_mediano_usd": float(sub["peak_capital"].median()),
                                 "capital_pico_p25_usd": float(sub["peak_capital"].quantile(0.25)),
                                 "capital_pico_p75_usd": float(sub["peak_capital"].quantile(0.75)),
                                 "pct_pico_menor_1000": 100 * float((sub["peak_capital"] < 1000).mean()),
                                 "pnl_mensual_mediano_usd": float(sub["mean_month_pnl"].median()),
                                 "pnl_mensual_mediano_pico_menor_1000_usd":
                                     float(sub.loc[sub["peak_capital"] < 1000, "mean_month_pnl"].median())
                                     if (sub["peak_capital"] < 1000).any() else None,
                                 "retorno_anual_sobre_pico_mediano":
                                     float((12 * sub["mean_month_pnl"] / sub["peak_capital"].clip(lower=1)).median())})
    excess = share.value - luck[0]
    per_txt = ""
    if "top" in per:
        per_txt = (f" Persistencia: de {per['eligible']} wallets con actividad en ambos periodos, el decil con más "
                   f"PnL hasta {SPLIT_MONTH} ganó {100 * per['top']['roi_b'].value:+.1f} % por dólar después "
                   f"[{100 * per['top']['roi_b'].ci_low:+.1f}, {100 * per['top']['roi_b'].ci_high:+.1f}], contra "
                   f"{100 * per['rest']['roi_b'].value:+.1f} % del resto (diferencia {_fmt(per['diff'], False)}).")
    cap_txt = ""
    if cap_rows and cap_rows[0]["grupo"] == "ganadores consistentes":
        cr = cap_rows[0]
        cap_txt = (f" Capital: los ganadores consistentes tienen un capital pico mediano de "
                   f"{cr['capital_pico_mediano_usd']:,.0f} USD (p25 {cr['capital_pico_p25_usd']:,.0f}, "
                   f"p75 {cr['capital_pico_p75_usd']:,.0f}); {cr['pct_pico_menor_1000']:.0f} % operan con menos "
                   f"de 1 000 USD a la vez"
                   + (f", y esos ganan una mediana de {cr['pnl_mensual_mediano_pico_menor_1000_usd']:,.0f} USD al mes"
                      if cr.get("pnl_mensual_mediano_pico_menor_1000_usd") is not None else "")
                   + f". Ganancia anual mediana sobre el capital pico: {100 * cr['retorno_anual_sobre_pico_mediano']:.0f} %.")
    answer = (
        f"Muestra aleatoria de {n} wallets activos en mercados que cerraron entre {data['meta'].get('since')} y "
        f"{data['meta'].get('until')}; representan unas {pop[0]:,.0f} cuentas [{pop[1]:,.0f}, {pop[2]:,.0f}]. "
        f"Ganan en el total de sus meses cubiertos el {_fmt(profitable)}. Ganadores consistentes (regla "
        f"principal): {_fmt(share)} = unas {count[0]:,.0f} cuentas [{count[1]:,.0f}, {count[2]:,.0f}]. Solo por "
        f"suerte se esperarían {100 * luck[0]:.2f} % (banda {100 * luck[1]:.2f}-{100 * luck[2]:.2f} %; sin "
        f"comisiones {100 * luck_free[0]:.2f} %), unas {pop[0] * luck[0]:,.0f} cuentas: el exceso sobre la suerte "
        f"es {100 * excess:+.2f} puntos. Con una ventaja real de +1c o +2c por acción, la misma actividad daría "
        f"{100 * edge1[0]:.1f} % y {100 * edge2[0]:.1f} %. Wallets cuyo PnL no se explica por suerte, por el "
        f"total o por su regularidad mes a mes (Benjamini-Hochberg al 10 %):{_fmt(skill_share)} = unas {skill_count[0]:,.0f} cuentas; con el nulo "
        f"mixto (secundario: signo al azar para lo vendido antes de resolver), {_fmt(skill_mixed_share)} = unas "
        f"{skill_mixed_count[0]:,.0f} cuentas, y la suerte daría {100 * luck_mixed[0]:.2f} % de consistentes."
        + per_txt + cap_txt)
    period = data.get("period") or ("", END_MONTH)
    top_pos = panel.pos[panel.pos["wallet"].isin(panel.wallets[prim["consistent"]])]
    card = make_card(per, (str(period[0]), str(period[1])), int(panel.pos["event_id"].nunique())
                     if "event_id" in panel.pos else 0, int(len(top_pos)))
    wallet_table = pd.DataFrame({
        "wallet": panel.wallets, "peso": w, "meses_activos": prim["n_active"], "pct_meses_positivos": prim["share_pos"],
        "pnl_total": prim["total"], "t": prim["t"], "consistente": prim["consistent"], "p_nulo": pvals,
        "p_nulo_mixto": pvals_all["nulo_mixto"], "habilidad_bh": skill, "habilidad_bh_mixto": skill_mixed})
    tables = {
        "resumen": [{
            "cuentas_poblacion": pop[0], "cuentas_poblacion_ic": [pop[1], pop[2]],
            "pct_rentables": 100 * profitable.value, "pct_consistentes": 100 * share.value,
            "pct_consistentes_ic": [100 * share.ci_low, 100 * share.ci_high],
            "cuentas_consistentes": count[0], "cuentas_consistentes_ic": [count[1], count[2]],
            "pct_suerte": 100 * luck[0], "pct_suerte_banda": [100 * luck[1], 100 * luck[2]],
            "pct_suerte_sin_comision": 100 * luck_free[0], "pct_ventaja_1c": 100 * edge1[0],
            "pct_ventaja_2c": 100 * edge2[0], "pct_habilidad_bh": 100 * skill_share.value,
            "cuentas_habilidad_bh": skill_count[0], "cuentas_habilidad_bh_ic": [skill_count[1], skill_count[2]],
            "wallets_muestra": n, "wallets_consistentes_muestra": int(prim["consistent"].sum()),
            "wallets_habilidad_muestra": int(skill.sum()), "wallets_testeables": int(testable.sum()),
            "pct_suerte_nulo_mixto": 100 * luck_mixed[0], "pct_habilidad_bh_mixto": 100 * skill_mixed_share.value,
            "cuentas_habilidad_bh_mixto": skill_mixed_count[0],
            "cuentas_habilidad_bh_mixto_ic": [skill_mixed_count[1], skill_mixed_count[2]],
            "wallets_habilidad_mixto_muestra": int(skill_mixed.sum()),
            "wallets_sin_posiciones_cubiertas": int((prim["n_active"] == 0).sum()),
        }],
        "sensibilidad": sens,
        "persistencia": [{k: (str(v) if isinstance(v, Estimate) else v) for k, v in per.items()
                          if not isinstance(v, dict)}]
        + [{"grupo": g, "roi_b": str(per[g]["roi_b"]), "pct_rentables_b": 100 * per[g]["share_profitable_b"]}
           for g in ("top", "rest") if g in per],
        "capital": cap_rows,
        "wallets": wallet_table,
        "poblacion_por_mes": _monthly_population(panel, w, data),
    }
    caveats = (
        "La población es la de wallets que operaron mercados no recurrentes resueltos en la ventana; quien solo "
        "opera series up/down de cripto queda fuera.",
        "Los pesos corrigen que los activos entran más fácil a la muestra; son aproximados para wallets con "
        "historia cortada por el tope de posiciones.",
        "El intervalo de los conteos remuestrea wallets, no mercados: subestima algo la incertidumbre.",
        "El nulo reparte cada posición a su precio de entrada hasta la resolución: para quien sale antes es "
        "más volátil que la realidad, o sea generoso con la suerte.",
        "PnL por posición de la API (neto de comisiones); no incluye premios de liquidez ni rebates.",
    )
    return LensResult(lens="consistencia", question=LENS.question, answer=answer,
                      cards=(card,) if card else (), tables=tables, caveats=caveats)


def _monthly_population(panel: Panel, w: np.ndarray, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Estimated wallets with a resolved position per month of the sampling window."""
    months = sorted(set(data["frame"]["month"])) if "frame" in data and len(data["frame"]) else []
    out = []
    for m in months:
        sel = np.zeros(len(panel.wallets), dtype=bool)
        sel[np.unique(panel.wm_wallet[panel.wm_month == m])] = True
        est = _boot_sum(w, sel.astype(float), 0)
        out.append({"mes": m, "wallets_muestra": int(sel.sum()), "cuentas_estimadas": est[0],
                    "ic": [est[1], est[2]]})
    return out
