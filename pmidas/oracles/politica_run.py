"""Command line for the US-politics oracles: data, price histories, backtest and reports.

    uv run --frozen python -m pmidas.oracles.politica_run datos      # universe, Kalshi, rules, candles
    uv run --frozen python -m pmidas.oracles.politica_run precios    # Polymarket histories (slow)
    uv run --frozen python -m pmidas.oracles.politica_run backtest   # frame, scoring, reports

Read only: public data, no keys, no orders. Output in Spanish.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from pmidas.fsutil import write_text_atomic
from pmidas.oracles import politica_data as D
from pmidas.paths import REPORTS_DIR

__all__ = ["main", "score_all", "summary"]

log = logging.getLogger(__name__)

OUT_DIR = REPORTS_DIR / "oraculos"
SPREADS = (0.01, 0.02)


def cmd_datos(args: argparse.Namespace) -> int:
    from pmidas.oracles import politica_kalshi as K

    built = K.build(refresh_universe=args.refrescar)
    D.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    built.pairs.drop(columns=["kalshi_markets"], errors="ignore").to_json(
        D.CACHE_DIR / "pares.json", orient="records", force_ascii=False, indent=1)
    built.rejected.to_csv(D.CACHE_DIR / "rechazados.csv", index=False, encoding="utf-8")
    print(f"Pares: {len(built.pairs)}; rechazados: {len(built.rejected)}; decisiones: {len(built.decisions)}; "
          f"filas con ambos precios: {len(built.frame)}.")
    return 0


def price_targets() -> list[str]:
    """Yes tokens of the markets either oracle can price (parsed questions) that the explorer does
    not hold, most recent first."""
    from pmidas.oracles import politica_match as PM

    universe, _ = D.load_universe()
    parsed = universe["question"].map(lambda q: PM.parse_question(q) is not None)
    u = universe[parsed & ~universe["explorer_prices"]]
    return u.sort_values("end_time", ascending=False)["token_id"].astype(str).tolist()


def cmd_precios(args: argparse.Namespace) -> int:
    from pmidas.oracles.politica_kalshi import PRICES_PATH
    from pmidas.oracles.prices import PriceCache

    tokens = price_targets()
    if args.max_tokens:
        tokens = tokens[: args.max_tokens]
    print(f"Historias a revisar: {len(tokens)} (las ya bajadas se saltan).", flush=True)
    done, started = 0, time.monotonic()
    for i in range(0, len(tokens), args.lote):
        chunk = tokens[i:i + args.lote]
        for _ in range(120):  # the backtest may be reading the file: wait for it
            try:
                cache = PriceCache(PRICES_PATH)
                break
            except Exception:  # noqa: BLE001 - duckdb lock
                time.sleep(5)
        else:
            print("La caché de precios sigue ocupada; corto aquí.")
            return 1
        try:
            done += cache.fetch(chunk, safety=args.safety, log_every=10**9)
        finally:
            cache.close()
        print(f"{min(i + args.lote, len(tokens))}/{len(tokens)} revisadas, {done} bajadas, "
              f"{(time.monotonic() - started) / 60:.0f} min.", flush=True)
        time.sleep(args.pausa)
    return 0


def gaps(frame: pd.DataFrame) -> dict[str, Any]:
    """How often oracle and market differ by more than 3 and 5 points, and which side the gap
    favoured: 'oracle' when the outcome landed on the oracle's side of the market price."""
    d = frame["p_oracle"].to_numpy(dtype=float) - frame["p_market"].to_numpy(dtype=float)
    y = frame["payout"].to_numpy(dtype=float)
    out: dict[str, Any] = {"filas": int(len(frame))}
    for thr in (0.03, 0.05):
        big = np.abs(d) > thr
        right = (np.sign(d) == np.sign(y - frame["p_market"].to_numpy(dtype=float))) & big
        out[f"brecha_{int(thr * 100)}"] = {
            "filas": int(big.sum()), "fraccion": float(big.mean()) if len(d) else float("nan"),
            "eventos": int(frame.loc[big, "cluster"].nunique()),
            "a_favor_del_oraculo": int(right.sum()), "a_favor_del_mercado": int(big.sum() - right.sum()),
            "oraculo_mas_alto": int((d > thr).sum()), "oraculo_mas_bajo": int((d < -thr).sum()),
        }
    return out


def score_all(frame: pd.DataFrame, cutoff: datetime, *, by: str = "kind", n_boot: int = 1000,
              min_events: int = 3) -> list[tuple[str, Any]]:
    from pmidas.oracles import scoring

    out = []
    for hs in SPREADS:
        out.append((f"todas|{hs:g}", scoring.evaluate(frame, cutoff=cutoff, half_spread=hs, label="todas",
                                                      n_boot=n_boot)))
    for hs in SPREADS:  # the oracle alone (w = 1), the natural fixed choice when the fitted w clips to 0
        out.append((f"todas_w1|{hs:g}", scoring.evaluate(frame, cutoff=cutoff, half_spread=hs, weight=1.0,
                                                         label="todas, w=1", n_boot=n_boot)))
    for key, part in frame.groupby(by):
        if part["cluster"].nunique() < min_events or len(part) < 10:
            continue
        for hs in SPREADS:
            out.append((f"{key}|{hs:g}", scoring.evaluate(part, cutoff=cutoff, half_spread=hs, label=str(key),
                                                          n_boot=n_boot)))
    for key, part in frame.groupby("h"):
        if part["cluster"].nunique() >= min_events and len(part) >= 10:
            out.append((f"h={key}|0.01", scoring.evaluate(part, cutoff=cutoff, half_spread=0.01, label=f"h={key}",
                                                          n_boot=n_boot)))
    return out


def descriptive(frame: pd.DataFrame, n_boot: int = 1000) -> dict[str, Any]:
    """Ex-post description on every row (no discovery/confirmation split, nothing chosen): the
    trust weight and, for each edge of the grid and spread, the trades the oracle alone (w = 1)
    would have made. For the 2026 ratings, where every row is after the cutoff, this is all
    there is; it is a description, not a verdict."""
    from pmidas.explorer.stats import tail_aware_estimate
    from pmidas.oracles import scoring

    w = scoring.trust_weight(frame, n_boot=n_boot)
    out: dict[str, Any] = {"peso_todas_las_filas": [w.value, w.ci_low, w.ci_high], "operaciones": []}
    for hs in SPREADS:
        for e in scoring.EDGE_GRID:
            tr = scoring.trades(frame, half_spread=hs, min_edge=e, weight=1.0)
            est = (tail_aware_estimate(tr["ret"].to_numpy(), tr["cluster"].to_numpy(), n_boot=n_boot)
                   if len(tr) >= 2 else None)
            out["operaciones"].append({"medio_spread": hs, "min_edge": e, "operaciones": int(len(tr)),
                                       "eventos": int(tr["cluster"].nunique()) if len(tr) else 0,
                                       "retorno_medio": [est.value, est.ci_low, est.ci_high] if est else None})
    return out


def summary(key: str, s: Any) -> str:
    b, w = s.brier_all, s.weight
    g = b["ganancia"]
    conf = s.confirmation
    edge = (f"{conf['edge'].value:+.1%} [{conf['edge'].ci_low:+.1%}, {conf['edge'].ci_high:+.1%}] "
            f"({conf['trades']} op., {conf['events']} eventos)" if conf else "sin confirmación")
    wtxt = f"{w.value:.2f} [{w.ci_low:.2f}, {w.ci_high:.2f}]" if np.isfinite(w.value) else "—"
    return (f"{key}: {s.rows} filas / {s.events} eventos; Brier oráculo {b['brier_oraculo']:.4f} vs mercado "
            f"{b['brier_mercado']:.4f}, ganancia {g.value:+.4f} [{g.ci_low:+.4f}, {g.ci_high:+.4f}]; peso {wtxt}; "
            f"umbral {s.chosen_edge}; confirmación {edge}; veredicto {s.card.verdict if s.card else '—'}")


def write_outputs(prefix: str, frame: pd.DataFrame, scores: list[tuple[str, Any]], extra: dict[str, Any],
                  header: list[str]) -> None:
    from pmidas.oracles.report import _json_default, score_dict, score_lines

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fpath = OUT_DIR / f"{prefix}_frame.parquet"
    tmp = fpath.with_name(fpath.name + ".tmp")
    frame.to_parquet(tmp, index=False)
    tmp.replace(fpath)
    payload = {"generado": datetime.now(UTC).isoformat(), **extra,
               "resultados": {k: score_dict(s) for k, s in scores}, "resumen": [summary(k, s) for k, s in scores]}
    write_text_atomic(OUT_DIR / f"{prefix}_resultados.json",
                      json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))
    lines = [*header, "", "## Resumen", "", *[f"- {summary(k, s)}" for k, s in scores], ""]
    for _, s in scores:
        lines += score_lines(s)
    write_text_atomic(OUT_DIR / f"{prefix}_resultados.md", "\n".join(lines))


def cmd_backtest(args: argparse.Namespace) -> int:
    from pmidas.oracles import politica_kalshi as K

    built = K.build()
    frame = built.frame
    if frame.empty:
        print("Sin filas: corre `datos` (y `precios`) primero.")
        return 1
    scores = score_all(frame, K.CUTOFF, n_boot=args.n_boot)
    dec = built.decisions
    cover = {"pares": int(len(built.pairs)), "rechazados": int(len(built.rejected)),
             "rechazos_por_motivo": built.rejected.groupby(["kind", "reason"]).size().rename("n").reset_index()
             .sort_values("n", ascending=False).head(60).to_dict(orient="records"),
             "decisiones": int(len(dec)),
             "sin_cotizacion_kalshi": int(dec["p_kalshi"].isna().sum()) if len(dec) else 0,
             "sin_precio_polymarket": int(dec["p_market"].isna().sum()) if len(dec) else 0,
             "filas": int(len(frame)), "eventos": int(frame["cluster"].nunique()),
             "filas_con_cola": int(frame["kalshi_tail"].sum()),
             "por_tipo": frame.groupby("kind").agg(filas=("t", "size"), eventos=("cluster", "nunique"),
                                                    descubrimiento=("t", lambda t: int((t < K.CUTOFF).sum())))
             .reset_index().to_dict(orient="records"),
             "brechas": gaps(frame), "brechas_por_tipo": {k: gaps(p) for k, p in frame.groupby("kind")}}
    extra = {"cobertura": cover, "descriptivo": descriptive(frame, n_boot=args.n_boot)}
    header = [f"# Oráculo {K.NAME} v{K.VERSION}", "", K.ORACLE.description]
    write_outputs("politica_kalshi", frame, scores, extra, header)
    for k, s in scores:
        print(summary(k, s))
    print(json.dumps({k: v for k, v in cover.items() if k != "rechazos_por_motivo"}, ensure_ascii=False, default=str))
    return 0


def cmd_calificaciones(args: argparse.Namespace) -> int:
    from pmidas.oracles import politica_calificaciones as RC
    from pmidas.oracles.politica_kalshi import CUTOFF

    built = RC.build()
    frame = built.frame
    past = built.past
    cal = past.assign(abs_score=past["score"].abs().round(1), fav_won=np.where(
        past["score"] > 0, past["winner"] == "R", np.where(past["score"] < 0, past["winner"] == "D", np.nan)))
    buckets = pd.cut(cal["score"].abs(), [-0.01, 0.01, 0.75, 1.5, 2.25, 3.01])
    table = (cal.groupby(buckets, observed=True).agg(carreras=("key", "size"), favorito_gano=("fav_won", "mean"),
                                                     score_medio=("abs_score", "mean")).reset_index())
    table["modelo"] = RC.prob_r(table["score_medio"].to_numpy(float), built.slope)
    table["score"] = table.pop("score").astype(str)
    extra = {"pendiente": built.slope, "ciclos": past.groupby(["year", "office"]).size().rename("n").reset_index()
             .to_dict(orient="records"), "calibracion_pasada": table.to_dict(orient="records"),
             "brechas": gaps(frame) if len(frame) else {},
             "brechas_por_tipo": {k: gaps(p) for k, p in frame.groupby("kind")}
             if len(frame) else {},
             "por_tipo": frame.groupby(["kind", "h"]).agg(filas=("t", "size"), eventos=("cluster", "nunique"))
             .reset_index().to_dict(orient="records") if len(frame) else []}
    if frame.empty:
        print("Sin filas con precio de mercado.")
        return 1
    extra["descriptivo"] = descriptive(frame, n_boot=args.n_boot)
    extra["descriptivo_por_tipo"] = {k: descriptive(p, n_boot=args.n_boot) for k, p in frame.groupby("kind")}
    scores = score_all(frame, CUTOFF, n_boot=args.n_boot, min_events=3)
    write_outputs("politica_calificaciones", frame, scores, extra,
                  [f"# Oráculo {RC.NAME} v{RC.VERSION}", "", RC.ORACLE.description, "",
                   "Todas las decisiones de 2026 caen después del corte: es una prueba fuera de muestra pura; el "
                   "descubrimiento está vacío, así que el peso y el umbral no se pueden elegir con datos propios."])
    for k, s in scores:
        print(summary(k, s))
    print(json.dumps({k: v for k, v in extra.items() if k in ("pendiente", "brechas", "descriptivo")},
                     ensure_ascii=False, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    if not sys.stdout.isatty():
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="politica_run", description="Oráculos de política de EE. UU.")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("datos", help="universo, Kalshi, reglas y velas (con caché)")
    d.add_argument("--refrescar", action="store_true", help="relee el universo desde la copia del explorador")
    d.set_defaults(func=cmd_datos)
    pr = sub.add_parser("precios", help="historias de Polymarket que el explorador no tiene (lento)")
    pr.add_argument("--max-tokens", type=int, default=0)
    pr.add_argument("--lote", type=int, default=50)
    pr.add_argument("--pausa", type=float, default=5.0)
    pr.add_argument("--safety", type=float, default=0.05)
    pr.set_defaults(func=cmd_precios)
    b = sub.add_parser("backtest", help="marco, puntaje y reportes del oráculo de Kalshi")
    b.add_argument("--n-boot", type=int, default=1000)
    b.set_defaults(func=cmd_backtest)
    rc = sub.add_parser("calificaciones", help="marco, puntaje y reportes del oráculo de calificaciones")
    rc.add_argument("--n-boot", type=int, default=1000)
    rc.set_defaults(func=cmd_calificaciones)
    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
