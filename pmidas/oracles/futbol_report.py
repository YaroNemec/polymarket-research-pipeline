"""Backtest report of the football oracle: scores per label, league group and spread, plus the
checks that say whether those numbers can be trusted (pairing, timing, coverage, staleness).

Writes reports/oraculos/futbol_frame.parquet, futbol_resultados.json and futbol_resultados.md.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from pmidas.fsutil import write_text_atomic
from pmidas.oracles import futbol as FO
from pmidas.oracles import futbol_checks as C
from pmidas.oracles import scoring
from pmidas.oracles.report import _json_default, score_dict, score_lines
from pmidas.paths import REPORTS_DIR

__all__ = ["run", "score_all"]

OUT_DIR = REPORTS_DIR / "oraculos"
FRAME_PATH = OUT_DIR / "futbol_frame.parquet"
RESULTS_PATH = OUT_DIR / "futbol_resultados.json"
MD_PATH = OUT_DIR / "futbol_resultados.md"
SPREADS = (0.01, 0.02)
GROUPS = ("top5", "europa", "nuevas")


def score_all(frame: pd.DataFrame, *, cutoff: datetime = FO.CUTOFF, n_boot: int = 1000) -> list[tuple[str, Any]]:
    """(key, OracleScore) per label and spread, per label and league group (1¢), and the
    "cierre" rows whose price was at most 30 minutes old (the fairest closing comparison)."""
    out = []
    for label in ("previa", "cierre"):
        sub = frame[frame["h"] == label]
        if sub.empty:
            continue
        for hs in SPREADS:
            out.append((f"{label}|todas|{hs:g}", scoring.evaluate(sub, cutoff=cutoff, half_spread=hs, label=label,
                                                                   n_boot=n_boot)))
        for g in GROUPS:
            gs = sub[sub["group"] == g]
            if gs["cluster"].nunique() >= 30:
                out.append((f"{label}|{g}|0.01", scoring.evaluate(gs, cutoff=cutoff, half_spread=0.01,
                                                                  label=f"{label}, {g}", n_boot=n_boot)))
    fresh = frame[(frame["h"] == "cierre") & (frame["price_age_h"] <= 0.5)]
    if fresh["cluster"].nunique() >= 30:
        out.append(("cierre|precio_fresco|0.01", scoring.evaluate(fresh, cutoff=cutoff, half_spread=0.01,
                                                                    label="cierre, precio ≤ 30 min", n_boot=n_boot)))
    return out


def _summary_line(key: str, s: Any) -> str:
    b, w = s.brier_all, s.weight
    g = b["ganancia"]
    conf = s.confirmation
    edge = (f"{conf['edge'].value:+.1%} [{conf['edge'].ci_low:+.1%}, {conf['edge'].ci_high:+.1%}] "
            f"({conf['trades']} op., {conf['events']} eventos)" if conf else "sin confirmación")
    return (f"{key}: {s.rows} filas / {s.events} eventos; Brier oráculo {b['brier_oraculo']:.4f} vs mercado "
            f"{b['brier_mercado']:.4f}, ganancia {g.value:+.4f} [{g.ci_low:+.4f}, {g.ci_high:+.4f}]; peso "
            f"{w.value:.2f} [{w.ci_low:.2f}, {w.ci_high:.2f}]; umbral {s.chosen_edge}; confirmación {edge}; "
            f"veredicto {s.card.verdict if s.card else '—'}")


def run(args: Any) -> int:
    n_boot = int(getattr(args, "n_boot", 1000))
    built = FO.build()
    frame = built.frame
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = FRAME_PATH.with_name(FRAME_PATH.name + ".tmp")
    frame.to_parquet(tmp, index=False)
    tmp.replace(FRAME_PATH)
    scores = score_all(frame, n_boot=n_boot)
    checks = {
        "emparejamiento": C.match_stats(built.matches),
        "no_emparejados_vs_resultado": C.unmatched_check(built.matches),
        "nombres": built.matches.teams.to_dict(orient="records"),
        "pago_vs_resultado": C.payout_check(built.rows),
        "cobertura": C.coverage(built.decisions, frame),
        "antiguedad_precio_h": C.price_age(frame),
        "diferencias_mercado_vs_casas": C.disagreement(frame),
        "por_resultado": C.by_outcome(frame),
        "momento_cuotas_previas": C.timing_from_odds(built.matches.matches),
    }
    try:
        checks["momento_cuotas_vs_precio"] = C.timing_from_prices(built)
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not sink the report
        checks["momento_cuotas_vs_precio"] = {"error": str(exc)}
    payload = {
        "oraculo": FO.NAME, "version": FO.VERSION, "generado": datetime.now(UTC).isoformat(),
        "corte": FO.CUTOFF.date().isoformat(),
        "eleccion_metodo": {k: {kk: vv for kk, vv in v.items()} for k, v in built.choices.items()},
        "resultados": {key: score_dict(s) for key, s in scores},
        "controles": checks,
    }
    write_text_atomic(RESULTS_PATH, json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))
    lines = [f"# Oráculo {FO.NAME} (v{FO.VERSION})", "", f"Generado el {datetime.now(UTC):%Y-%m-%d %H:%M} UTC.", ""]
    for key, s in scores:
        lines += [f"<!-- {key} -->", *score_lines(s)]
    brief = {k: v for k, v in checks.items() if k != "nombres"}  # the name table is in equipos.csv
    lines += ["## Controles", "", "```json", json.dumps(brief, ensure_ascii=False, indent=2, default=_json_default),
              "```", ""]
    write_text_atomic(MD_PATH, "\n".join(lines))
    print(f"Marco: {len(frame)} filas en {FRAME_PATH}")
    for k, v in built.choices.items():
        print(f"Elección {k}: {v['fuente']} + {v['metodo']} (log loss en el descubrimiento)")
    for key, s in scores:
        print(_summary_line(key, s))
    print(f"Resultados en {RESULTS_PATH} y {MD_PATH}")
    return 0

