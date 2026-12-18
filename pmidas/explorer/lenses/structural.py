"""Lens "estructurales": structural mispricings seen by the live scans (pmidas.explorer.scan).

Reads every reports/scans/scan_*.json and pools the opportunities that had a positive edge
after taker fees: complete negRisk sets (buy every YES, or every NO) and threshold ladders
that broke monotonicity. Only exhaustive sets count as riskless; augmented negRisk events
(placeholders, "Other") are reported apart because they are bets on the unnamed outcome.

The edge is what the best ask levels offered at that moment, for the size shown there.
It says nothing about whether an order would have been filled: another bot may take it first.
Lifetime (minutes between the first and last round where it was seen) is the measure of that
race: if most vanish within one round, the edge belongs to whoever is fastest.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from pmidas.explorer.lenses.base import LensResult, StrategyCard
from pmidas.explorer.stats import Estimate
from pmidas.paths import REPORTS_DIR

SCANS_DIR = REPORTS_DIR / "scans"

FAMILIES = {
    "negrisk": ("Set completo de un evento negRisk (comprar todos los SÍ o todos los NO)",
                "Hoja posible: en eventos negRisk exhaustivos (sin «Other» ni marcadores), sumar el mejor ask de "
                "SÍ de cada resultado más la comisión taker; si es menor que 1, comprar un set por resultado al "
                "ask (igual con NO: paga n-1). Mantener hasta resolver o convertir. Tamaño = el menor tamaño del "
                "mejor nivel entre las patas."),
    "ladder": ("Escalera de umbrales que rompe la monotonía",
               "Hoja posible: en un evento con umbrales de la misma pregunta («arriba de 100k», «arriba de "
               "110k»), si SÍ(umbral bajo) + NO(umbral alto) cuesta menos de 1 con comisiones, comprar ambos; "
               "paga al menos 1 en todo caso. Verificar a mano que las dos preguntas resuelven con la misma "
               "fuente y fecha."),
}


def load_scans(folder: Path = SCANS_DIR) -> list[dict[str, Any]]:
    out = []
    for f in sorted(folder.glob("scan_*.json")):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def _family(kind: str) -> str:
    return "ladder" if kind.startswith("ladder") else "negrisk"


def analyze(scans: Sequence[dict[str, Any]], round_minutes: float | None = None) -> LensResult:
    lives = [lv for s in scans for lv in s.get("lifetimes", [])]
    rounds = [r for s in scans for r in s.get("rounds", [])]
    if not rounds:
        return LensResult(lens="estructurales", question=LENS.question,
                          answer="Sin escaneos guardados: corre python -m pmidas.explorer.scan --rounds 15")
    times = sorted(r["at"] for r in rounds if r.get("at"))
    period = (times[0][:10], times[-1][:10]) if times else ("", "")
    every = round_minutes or float(np.median([s.get("params", {}).get("every_minutes", 2.0) for s in scans]))
    cards: list[StrategyCard] = []
    rows: list[dict[str, Any]] = []
    for fam, (title, desc) in FAMILIES.items():
        ex = [lv for lv in lives if _family(lv["kind"]) == fam and lv.get("exhaustive")]
        if not ex:
            continue
        cost = np.array([max(lv.get("cost_per_set") or 1.0, 1e-9) for lv in ex])
        edge = np.array([lv["max_edge"] for lv in ex]) / cost
        usd = np.array([lv["max_edge"] * lv["max_size_sets"] for lv in ex])
        ann = np.array([lv["edge_annualized"] for lv in ex if lv.get("edge_annualized") is not None])
        days = [lv["days_to_end"] for lv in ex if lv.get("days_to_end") is not None]
        mins = np.array([lv["minutes_seen"] for lv in ex])
        one_round = float(np.mean([lv["rounds"] == 1 and not lv.get("open_at_end") for lv in ex]))
        per_round = float(np.mean([sum(lv["max_edge"] * lv["max_size_sets"] for lv in ex
                                       if lv["first"] <= r["at"] <= lv["last"]) for r in rounds]))
        deployable = float(sum((lv.get("cost_per_set") or 0) * lv["max_size_sets"] for lv in ex))
        span_days = max((np.datetime64(times[-1][:19]) - np.datetime64(times[0][:19])) / np.timedelta64(1, "D"), 1.0)
        est = Estimate(float(np.median(edge)), float(np.quantile(edge, 0.1)), float(np.quantile(edge, 0.9)), len(ex))
        ann_est = (Estimate(float(np.median(ann)), float(np.quantile(ann, 0.1)), float(np.quantile(ann, 0.9)), len(ann))
                   if len(ann) else None)
        speed = "alta" if one_round >= 0.5 else ("media" if np.median(mins) < 30 else "baja")
        good = len(ex) >= 10 and ann_est is not None and ann_est.value > 0.10 and per_round >= 5
        cards.append(StrategyCard(
            lens="estructurales", name=f"estructurales.{fam}", title=title, description=desc,
            edge_per_dollar=est, events=len({lv["key"].split("|")[1] for lv in ex}), trades=len(ex),
            hold_days_median=float(np.median(days)) if days else None, annualized_return=ann_est,
            worst_case=("sin riesgo de precio si el set es de verdad exhaustivo y las reglas coinciden; el riesgo "
                        "es de ejecución (llenar unas patas y no otras) y de reglas (una pata resuelve distinto)"),
            max_drawdown=None, capacity_usd_per_day=deployable / span_days,
            speed_dependence=speed, period=period, verdict="prometedora" if good else "dudosa",
            caveats=(f"{100 * one_round:.0f} % de las oportunidades duraron una sola ronda (~{every:.0f} min).",
                     f"Ganancia visible por ronda (ventaja x tamaño del mejor nivel): {per_round:.2f} USD de media.",
                     "Tamaño del mejor nivel solamente; los niveles siguientes suelen no tener ventaja.",
                     "El rango de la ventaja es el p10-p90 entre oportunidades, no un intervalo de confianza.",
                     "capacity_usd_per_day = costo de todos los sets distintos vistos (al mejor nivel) dividido "
                     "por los días de escaneo, con un mínimo de un día: supone que no se renuevan dentro del día.",
                     f"{sum(1 for lv in ex if lv.get('days_to_end') is None)} de {len(ex)} ya pasaron su fecha de "
                     "cierre y esperan resolución (o no tienen fecha): sin plazo conocido, sin anualizar.",
                     "Ventaja anualizada sobre los días hasta la resolución de la última pata: un set a 2 años "
                     "con 2 centavos rinde ~1 % al año."),
            details={"minutes_seen_median": float(np.median(mins)), "usd_visible_median": float(np.median(usd)),
                     "top": sorted(({k: lv.get(k) for k in ("title", "kind", "max_edge", "max_size_sets", "minutes_seen",
                                                            "days_to_end", "edge_annualized")} for lv in ex),
                                   key=lambda d: -(d["max_edge"] or 0) * (d["max_size_sets"] or 0))[:10]},
        ))
        rows.append({"familia": fam, "oportunidades": len(ex), "ventaja_mediana": est.value,
                     "anual_mediana": ann_est.value if ann_est else None, "usd_por_ronda": per_round,
                     "una_ronda": one_round, "minutos_mediana": float(np.median(mins))})
    aug = [lv for lv in lives if not lv.get("exhaustive")]
    answer = (f"{len(rounds)} rondas de escaneo entre {period[0]} y {period[1]}. "
              + " ".join(f"{r['familia']}: {r['oportunidades']} oportunidades exhaustivas con ventaja tras comisión, "
                         f"mediana {100 * r['ventaja_mediana']:.2f} % por dólar"
                         + (f" ({100 * r['anual_mediana']:.0f} % anual hasta resolver)" if r["anual_mediana"] is not None
                            else "")
                         + f", {r['usd_por_ronda']:.2f} USD visibles por ronda; {100 * r['una_ronda']:.0f} % "
                           "duraron una sola ronda." for r in rows)
              + f" Aparte, {len(aug)} con ventaja en eventos aumentados (no exhaustivos: son apuestas, no arbitraje).")
    return LensResult(lens="estructurales", question=LENS.question, answer=answer, cards=tuple(cards),
                      tables={"familias": rows,
                              "aumentados": sorted(({k: lv.get(k) for k in ("title", "kind", "max_edge", "max_size_sets")}
                                                    for lv in aug), key=lambda d: -d["max_edge"])[:20]},
                      caveats=("La ventaja es la de los mejores asks en el instante del escaneo, no un llenado real.",))


class StructuralLens:
    name = "estructurales"
    question = "¿Hay sets negRisk o escaleras mal valuadas que paguen más de lo que cuestan, y cuánto duran?"

    def run(self, store: Any, **params: Any) -> LensResult:
        folder = Path(params["scans_dir"]) if params.get("scans_dir") else SCANS_DIR
        return analyze(load_scans(folder))


LENS = StructuralLens()
