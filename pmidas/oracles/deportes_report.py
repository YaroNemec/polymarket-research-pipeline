"""Measurement of the US sports oracles: scores per league and label, and the diagnostics.

`measure` builds both frames from the caches, scores them with oracles.scoring.evaluate (cutoff
2026-07-01; half spread 1 and 2 cents) pooled, per label `h`, per league and per league and
label, with a weight-1 sensitivity, and adds the diagnostics of deportes_diag plus:
- tomador vs creador: the chosen trades paying ask and fee, or filled at the price with no fee
  (an upper bound for resting orders: it assumes every order fills);
- variantes de tiempo (cuotas): the open line with no timing control (as_of = t, optimistic),
  public 24 h before the start, and only 6 h before (stricter), next to the main rule;
- regla fija (cuotas): weight 1 and each edge of the grid on the confirmation rows, for when
  the discovery period has too few rows to choose a rule.
Writes reports/oraculos/deportes_{kalshi,cuotas}_frame.parquet, _resultados.json and
deportes_resultados.md.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from pmidas.fsutil import write_text_atomic
from pmidas.oracles import deportes_data as D
from pmidas.oracles import deportes_diag as G
from pmidas.oracles import deportes_frame as F
from pmidas.oracles import deportes_match as M
from pmidas.oracles import scoring
from pmidas.oracles.report import _json_default, score_dict
from pmidas.paths import REPORTS_DIR

__all__ = ["measure"]

CUTOFF = G.CUTOFF
HALF_SPREADS = (0.01, 0.02)
OUT = REPORTS_DIR / "oraculos"
POOLED = ("todas", "h=24h", "h=6h", "h=2h")


def _scopes(frame: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
    scopes = [("todas", frame)] + [(f"h={h}", frame[frame["h"] == h]) for h in F.HOURS]
    scopes += [(f"liga={lg}", frame[frame["league"] == lg]) for lg in D.LEAGUES]
    scopes += [(f"liga={lg} h={h}", frame[(frame["league"] == lg) & (frame["h"] == h)])
               for lg in D.LEAGUES for h in F.HOURS]
    return scopes


def _scores(frame: pd.DataFrame, boot: int) -> tuple[list[dict], list[dict], dict]:
    """Full score dicts and summary rows per scope and half spread, plus a weight-1 sensitivity
    (trust the oracle fully) on the pooled scopes."""
    full, rows, chosen = [], [], {}
    scopes = _scopes(frame)
    for scope, part in scopes:
        if len(part) < 30:
            continue
        for hs in HALF_SPREADS:
            s = scoring.evaluate(part, cutoff=CUTOFF, half_spread=hs, label=scope, n_boot=boot)
            full.append({"ambito": scope, "medio_spread": hs, **score_dict(s)})
            rows.append(G.summary(s, scope, hs))
            chosen[(scope, hs)] = (s.chosen_edge, s.params["peso_usado"])
    for scope, part in scopes[:4]:
        if len(part) >= 30:
            s = scoring.evaluate(part, cutoff=CUTOFF, half_spread=0.01, weight=1.0, label=scope, n_boot=boot)
            full.append({"ambito": f"{scope} peso=1", "medio_spread": 0.01, **score_dict(s)})
            rows.append(G.summary(s, f"{scope} peso=1", 0.01))
            chosen[(f"{scope} peso=1", 0.01)] = (s.chosen_edge, 1.0)
    return full, rows, chosen


def _maker(frame: pd.DataFrame, chosen: dict, boot: int) -> list[dict]:
    """Taker (ask + fee) vs maker bound (filled at the price, no fee) for the chosen trades."""
    out = []
    disc, oos = (frame["closed_time"] < CUTOFF).to_numpy(), (frame["t"] >= CUTOFF).to_numpy()
    for (scope, hs), (edge, w) in chosen.items():
        base = scope.replace(" peso=1", "")
        if base not in POOLED or edge is None:
            continue
        part = frame if base == "todas" else frame[frame["h"] == base[2:]]
        for period, mask in (("descubrimiento", disc[part.index]), ("confirmacion", oos[part.index])):
            p = part[mask]
            tk = scoring.trades(p, half_spread=hs, min_edge=edge, weight=w)
            mk = scoring.trades(p.assign(fee_rate=0.0), half_spread=0.0, min_edge=edge, weight=w)
            out.append({"ambito": scope, "medio_spread": hs, "periodo": period, "umbral": edge, "peso": w,
                        "tomador": G.mean_ci(tk["ret"].to_numpy(), tk["cluster"].to_numpy(), boot),
                        "creador_cota": G.mean_ci(mk["ret"].to_numpy(), mk["cluster"].to_numpy(), boot)})
    return out


def _fixed_rule(frame: pd.DataFrame, boot: int) -> list[dict]:
    """Rules fixed in advance (weight 1, every edge of the grid, no choice made on the data), on
    the confirmation rows only: the test left when the discovery period has too few rows to
    choose a rule (deportes.cuotas under its timing rule). Three rules: read with Bonferroni."""
    conf = frame[frame["t"] >= CUTOFF]
    out = []
    for scope, part in [("todas", conf)] + [(f"h={h}", conf[conf["h"] == h]) for h in F.HOURS]:
        for hs in HALF_SPREADS:
            for edge in scoring.EDGE_GRID:
                tk = scoring.trades(part, half_spread=hs, min_edge=edge, weight=1.0)
                mk = scoring.trades(part.assign(fee_rate=0.0), half_spread=0.0, min_edge=edge, weight=1.0)
                out.append({"ambito": scope, "medio_spread": hs, "umbral": edge, "filas": int(len(part)),
                            "tomador": G.mean_ci(tk["ret"].to_numpy(), tk["cluster"].to_numpy(), boot),
                            "creador_cota": G.mean_ci(mk["ret"].to_numpy(), mk["cluster"].to_numpy(), boot)})
    return out


def _timing_variants(cdec: pd.DataFrame, boot: int) -> list[dict]:
    """deportes.cuotas under other open-line timing rules, pooled and per label, 1 cent."""
    from pmidas.oracles import deportes_cuotas as C

    rows = []
    for name, lead in (("sin_control_optimista", None), ("apertura_24h", 24.0), ("estricto_6h", 6.0)):
        as_of, keep = C.line_known(cdec, lead)
        dec = cdec.assign(as_of=as_of, p_oracle=np.where(keep, cdec["p_open"], np.nan))
        frame = F.to_frame(dec, C.NAME, extras=("p_close", "provider"))
        for scope, part in _scopes(frame)[:4]:
            if len(part) >= 30:
                s = scoring.evaluate(part, cutoff=CUTOFF, half_spread=0.01, label=scope, n_boot=boot)
                rows.append(G.summary(s, f"{name} {scope}", 0.01))
    return rows


def _write(name: str, frame: pd.DataFrame, payload: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    keep = frame.copy()
    for c in keep.columns:
        if keep[c].dtype == object:
            keep[c] = keep[c].astype(str)
    keep.to_parquet(OUT / f"deportes_{name}_frame.parquet", index=False)
    write_text_atomic(OUT / f"deportes_{name}_resultados.json",
                      json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))


def _line(r: dict) -> str:
    def e(x, pct=True):
        if not x or not math.isfinite(x["valor"]):
            return "—"
        f = (lambda v: f"{v:+.1%}") if pct else (lambda v: f"{v:+.4f}")
        return f"{f(x['valor'])} [{f(x['ic_bajo'])}, {f(x['ic_alto'])}]"
    w = r["peso"]
    wt = f"{w['valor']:.2f} [{w['ic_bajo']:.2f}, {w['ic_alto']:.2f}]" if w and math.isfinite(w["valor"]) else "—"
    return (f"| {r['ambito']} | {r['medio_spread'] * 100:g}¢ | {r['filas']} | {r['partidos']} | "
            f"{r['brier_oraculo']:.4f} / {r['brier_mercado']:.4f} | {e(r['ganancia'], False)} | {wt} | "
            f"{(r['umbral'] or 0) * 100:g}¢: {r['desc_ops']} ops, {e(r['desc_ventaja'])} | "
            f"{r['conf_ops']} ops, {e(r['conf_ventaja'])} | {r['veredicto'] or '—'} |")


def _fixed_line(r: dict) -> str:
    def e(x):
        return "—" if not x or not math.isfinite(x["valor"]) else f"{x['valor']:+.1%} [{x['ic_bajo']:+.1%}, {x['ic_alto']:+.1%}]"
    n = (r["tomador"] or {}).get("n", 0)
    return (f"| {r['ambito']} | {r['medio_spread'] * 100:g}¢ | {r['umbral'] * 100:g}¢ | {n} | {e(r['tomador'])} | "
            f"{e(r['creador_cota'])} |")


HEAD = ("| Ámbito | Medio spread | Filas | Partidos | Brier oráculo / mercado | Ganancia por fila [IC] | Peso [IC] | "
        "Descubrimiento | Confirmación | Veredicto |\n|---|---|---:|---:|---|---|---|---|---|---|")


def measure(args: argparse.Namespace) -> int:
    from pmidas.oracles import deportes_cuotas as C
    from pmidas.oracles import deportes_kalshi as K
    from pmidas.oracles.deportes_run import paired_games

    boot = getattr(args, "boot", 1000)
    pairs = paired_games(refresh=True)
    cov = M.coverage(pairs)
    checks = G.pair_checks(pairs)
    print("Cobertura del emparejado:\n" + cov.to_string(), flush=True)
    print("Acuerdo de resultados (control del emparejado): " + json.dumps(checks, default=_json_default), flush=True)
    md = ["# Oráculos de deportes de EE. UU.", "", f"Generado el {datetime.now(UTC):%Y-%m-%d %H:%M} UTC.", "",
          "## Cobertura", "", "```", cov.to_string(), "```", "",
          "Acuerdo de resultados: " + json.dumps(checks, default=_json_default), ""]
    since, until = datetime(2025, 11, 1, tzinfo=UTC), datetime.now(UTC)  # same window as `pmidas oracle backtest`
    kdec = F.window(K.build(pairs), since, until)
    kframe = F.to_frame(kdec, K.NAME, extras=("p_kalshi_t", "kalshi_spread", "k0", "k1"))
    cdec, choice = C.build(pairs, lead=None)  # every priced row; the timing rule is applied below
    cdec = F.window(cdec, since, until)
    as_of, keep = C.line_known(cdec, C.OPEN_LEAD_H)
    cframe = F.to_frame(cdec.assign(as_of=as_of, p_oracle=np.where(keep, cdec["p_open"], np.nan)), C.NAME,
                        extras=("p_close", "provider"))
    runs: list[tuple[str, pd.DataFrame, Any]] = [
        ("kalshi", kframe, lambda: {"frescura": G.fresh(kframe, boot), "sincronia": G.sync_check(kframe),
                                    "por_movimientos": G.by_moves(kframe)}),
        ("cuotas", cframe, lambda: {"metodo": choice, "apertura_h": C.OPEN_LEAD_H,
                                    "variantes_tiempo": _timing_variants(cdec, boot),
                                    "regla_fija_confirmacion": _fixed_rule(cframe, boot), "cierre": G.cierre(cdec),
                                    "apertura_vs_kalshi": G.apertura(cdec)})]
    for name, frame, extra_fn in runs:
        print(f"{name}: {len(frame)} filas, {frame['cluster'].nunique()} partidos; puntuando...", flush=True)
        full, rows, chosen = _scores(frame, boot)
        extra = extra_fn()
        payload = {"oraculo": f"deportes.{name}", "generado": datetime.now(UTC).isoformat(),
                   "cobertura": cov.reset_index().to_dict(orient="records"), "control_emparejado": checks,
                   "resumen": rows, "resultados": full, "brechas": G.gaps(frame),
                   "hora_de_la_informacion": G.info_time(frame), "tomador_vs_creador": _maker(frame, chosen, boot),
                   "lados": G.sides(frame, boot), **extra}
        _write(name, frame, payload)
        md += [f"## deportes.{name}", "", HEAD] + [_line(r) for r in rows] + [""]
        if name == "cuotas":
            md += ["### Otras reglas de hora de la apertura", "", HEAD]
            md += [_line(r) for r in extra["variantes_tiempo"]] + [""]
            md += ["### Reglas fijas de antemano (peso 1), solo confirmación", "",
                   "| Ámbito | Medio spread | Umbral | Ops | Tomador [IC] | Creador, cota [IC] |", "|---|---|---|---:|---|---|"]
            md += [_fixed_line(r) for r in extra["regla_fija_confirmacion"]] + [""]
        diag = {k: payload[k] for k in ("brechas", "hora_de_la_informacion", "tomador_vs_creador", "lados", *extra)
                if k not in ("variantes_tiempo", "regla_fija_confirmacion")}
        md += ["```json", json.dumps(diag, ensure_ascii=False, indent=1, default=_json_default)[:30000], "```", ""]
    write_text_atomic(OUT / "deportes_resultados.md", "\n".join(md))
    print(f"Informes en {OUT}.", flush=True)
    return 0
