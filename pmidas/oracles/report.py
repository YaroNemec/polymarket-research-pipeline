"""Oracle results in Spanish: Markdown for people, JSON for the explorer report and for diffs."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from pmidas.explorer.stats import Estimate
from pmidas.fsutil import write_text_atomic
from pmidas.oracles.scoring import OracleScore

__all__ = ["score_lines", "score_dict", "write_report"]


def _pct(x: float, signed: bool = True) -> str:
    if x is None or not math.isfinite(x):
        return "—"
    return f"{x:+.1%}" if signed else f"{x:.1%}"


def _est(e: Estimate | None, signed: bool = True) -> str:
    if e is None or not math.isfinite(e.value):
        return "—"
    return f"{_pct(e.value, signed)} [{_pct(e.ci_low, signed)}, {_pct(e.ci_high, signed)}], {e.n} eventos"


def _brier(b: dict[str, Any]) -> str:
    if not b.get("filas"):
        return "sin filas"
    g: Estimate = b["ganancia"]
    gain = (f"{g.value:+.4f} [{g.ci_low:+.4f}, {g.ci_high:+.4f}]" if math.isfinite(g.value) else "—")
    return (f"Brier oráculo {b['brier_oraculo']:.4f} vs mercado {b['brier_mercado']:.4f} "
            f"(ganancia del oráculo por fila {gain}; habilidad {_pct(b['habilidad'])}) en {b['filas']} filas")


def score_lines(s: OracleScore) -> list[str]:
    """Markdown lines for one OracleScore."""
    tag = f" — {s.label}" if s.label else ""
    w = s.weight
    lines = [
        f"### {s.oracle}{tag}",
        "",
        f"- Datos: {s.rows} filas, {s.events} eventos, {s.period[0]} a {s.period[1]}; corte {s.params.get('corte')}, "
        f"medio spread {s.params.get('medio_spread', 0) * 100:g}¢.",
        f"- Todo el período: {_brier(s.brier_all)}.",
        f"- Confirmación (después del corte): {_brier(s.brier_confirmation)}.",
        (f"- Peso de confianza medido en el descubrimiento: {w.value:.2f} [{w.ci_low:.2f}, {w.ci_high:.2f}] "
         f"({w.n} eventos); se usó {s.params.get('peso_usado', float('nan')):.2f}. Cerca de 0 = el oráculo no agrega "
         "nada al precio; cerca de 1 = el precio no agrega nada al oráculo."
         if math.isfinite(w.value) else "- Peso de confianza: sin datos suficientes en el descubrimiento."),
        "- Umbrales probados en el descubrimiento: " + "; ".join(
            f"{g['min_edge'] * 100:g}¢ → {g['operaciones']} operaciones, {_est(g['ventaja'])}"
            for g in s.grid) + ".",
    ]
    if s.confirmation is None:
        lines.append("- Confirmación: sin operaciones suficientes con el umbral elegido; no hay ficha.")
    else:
        c = s.confirmation
        lines.append(
            f"- Confirmación con umbral {s.chosen_edge * 100:g}¢: ventaja por dólar {_est(c['edge'])}; "
            f"{c['trades']} operaciones; acierto {_pct(c['hit_rate'].value, False)}; bloqueo mediano "
            f"{c['hold_days_median']:.1f} días; capacidad ≈ {c['capacity_usd_per_day']:,.0f} USD por día.")
    if s.card is not None:
        lines.append(f"- **Veredicto: {s.card.verdict}**"
                     f"{' (sobrevivió al filtro del descubrimiento)' if s.survived_discovery else ''}.")
    if len(s.calibration):
        lines += ["", "| Oráculo dice | Filas | Eventos | Oráculo | Mercado | Pasó |", "|---|---:|---:|---:|---:|---:|"]
        for r in s.calibration.itertuples(index=False):
            lines.append(f"| {r.tramo} | {r.filas} | {r.eventos} | {r.oraculo:.1%} | {r.mercado:.1%} | {r.real:.1%} |")
    return lines + [""]


def _e(e: Estimate | None) -> dict[str, float] | None:
    if e is None:
        return None
    return {"valor": e.value, "ic_bajo": e.ci_low, "ic_alto": e.ci_high, "eventos": e.n, "p": e.p_value}


def _b(b: dict[str, Any]) -> dict[str, Any]:
    return {**{k: v for k, v in b.items() if k != "ganancia"}, "ganancia": _e(b.get("ganancia"))}


def score_dict(s: OracleScore) -> dict[str, Any]:
    c = s.confirmation
    return {
        "oraculo": s.oracle, "etiqueta": s.label, "filas": s.rows, "eventos": s.events, "periodo": list(s.period),
        "brier_todo": _b(s.brier_all), "brier_confirmacion": _b(s.brier_confirmation), "peso": _e(s.weight),
        "grilla": [{"min_edge": g["min_edge"], "operaciones": g["operaciones"], "ventaja": _e(g["ventaja"]),
                    "p_una_cola": g["p_una_cola"]} for g in s.grid],
        "umbral_elegido": s.chosen_edge, "sobrevive_descubrimiento": s.survived_discovery,
        "confirmacion": None if c is None else {
            "ventaja": _e(c["edge"]), "operaciones": c["trades"], "acierto": c["hit_rate"].value,
            "dias_bloqueo_mediana": c["hold_days_median"], "capacidad_usd_dia": c["capacity_usd_per_day"],
            "cartera": c["portfolio"], "periodo": list(c["period"])},
        "veredicto": s.card.verdict if s.card else None,
        "calibracion": s.calibration.to_dict(orient="records"), "parametros": s.params,
    }


def write_report(name: str, scores: Sequence[OracleScore], out_dir: Path, *, header: Sequence[str] = ()) -> Path:
    """reports/oraculos/<name>_<date>.md and .json. Returns the Markdown path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    md = out_dir / f"{name}_{stamp}.md"
    lines = [f"# Oráculo {name}", "", f"Generado el {datetime.now(UTC):%Y-%m-%d %H:%M} UTC.", "", *header, ""]
    for s in scores:
        lines += score_lines(s)
    write_text_atomic(md, "\n".join(lines))
    payload = {"oraculo": name, "generado": datetime.now(UTC).isoformat(), "resultados": [score_dict(s) for s in scores]}
    write_text_atomic(md.with_suffix(".json"), json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))
    return md


def _json_default(x: Any) -> Any:
    if isinstance(x, (pd.Timestamp, datetime)):
        return x.isoformat()
    if hasattr(x, "item"):
        return x.item()
    return str(x)
