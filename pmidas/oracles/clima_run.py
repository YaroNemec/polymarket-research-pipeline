"""Command line of clima.temperatura: download the inputs, then score the oracle honestly.

    uv run python -m pmidas.oracles.clima_run descargar [--max-historias N] [--refrescar-universo]
    uv run python -m pmidas.oracles.clima_run evaluar [--corte 2026-07-01]

`descargar` is resumable and polite (Gamma and the Data API at 5% of their documented limits,
IEM one request every 6 s); everything lands in data/oracles/clima/. `evaluar` works offline:
it fits the error model on the discovery period, builds the point-in-time frame, scores it
with pmidas.oracles.scoring (half-spread 1¢ and, as a check, 2¢) and writes
reports/oraculos/clima_frame.parquet and clima_resultados.json. Read only: nothing is traded.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import math
import sys
from datetime import UTC, date, datetime
from typing import Any, Sequence

import numpy as np
import pandas as pd

from pmidas.oracles import clima as C
from pmidas.oracles import clima_data as D
from pmidas.oracles import clima_weather as W
from pmidas.paths import REPORTS_DIR

__all__ = ["agreement", "main"]

log = logging.getLogger(__name__)

OUT_DIR = REPORTS_DIR / "oraculos"
SINCE = datetime(2025, 11, 1, tzinfo=UTC)
UNTIL = datetime(2027, 1, 1, tzinfo=UTC)
HALF_SPREADS = (0.01, 0.02)


def _download(args: argparse.Namespace) -> int:
    if args.refrescar_universo or not (D.CLIMA_DIR / "markets.parquet").exists():
        D.extract_universe()
    u = D.load_universe()
    sample = u[(u["kind"] == "max") & u["city"].isin(C.SAMPLE_CITIES)]
    print(f"Eventos de la muestra: {sample['event_slug'].nunique()} ({', '.join(C.SAMPLE_CITIES)})")
    n = D.fetch_gamma_events(sample["event_slug"].unique())
    print(f"Reglas nuevas de Gamma: {n}")
    rules = D.load_rules()
    stations = sorted(set(rules["station"].dropna()) & set(W.STATIONS))
    years = sorted({2024, 2025, datetime.now(UTC).year})
    print(f"Corridas nuevas de Open-Meteo: {W.fetch_runs(stations, years)}")
    print(f"Archivos METAR nuevos de IEM: {W.fetch_metars(stations, years)}")
    priced = sample[sample["volume_usd"] >= args.volumen_minimo]
    got = D.fetch_prices(priced, max_tokens=args.max_historias)
    print(f"Historias de precios nuevas: {got}")
    return 0


def agreement(cities: Sequence[str] = C.SAMPLE_CITIES) -> dict[str, Any]:
    """How often the METAR truth rebuilt from IEM falls in the bucket that actually won."""
    u = D.load_universe()
    u = u[(u["kind"] == "max") & u["city"].isin(list(cities))].merge(D.load_rules(), on="event_slug", how="inner")
    u = u[u["station"].isin(list(W.STATIONS)) & u["source"].isin(C.SOURCES)]
    wins = u[u["payout"] >= 0.999]
    counts = wins.groupby("event_slug").size()
    wins = wins[wins["event_slug"].isin(counts[counts == 1].index)].copy()
    rows = []
    for icao, g in wins.groupby("station"):
        obs = W.load_obs(icao, C.YEARS)
        tz = W.STATIONS[icao].tz
        for variant, ro in (("todos", False), ("rutinarios", True)):
            truth = W.daily_truth(obs, tz, routine_only=ro).set_index("obs_date")
            for _, r in g.iterrows():
                if r["obs_date"] not in truth.index:
                    continue
                v = int(W.to_unit(int(truth.loc[r["obs_date"], "max_tenths"]), r["unit"]))
                ok = (pd.isna(r["lo"]) or v >= r["lo"]) and (pd.isna(r["hi"]) or v <= r["hi"])
                off = 0 if ok else (int(r["lo"]) - v if not pd.isna(r["lo"]) and v < r["lo"] else v - int(r["hi"]))
                rows.append((r["city"], icao, r["source"], variant, bool(ok), off))
    df = pd.DataFrame(rows, columns=["ciudad", "estacion", "fuente", "variante", "acierta", "desvio"])
    out: dict[str, Any] = {"eventos_con_un_ganador": int(wins["event_slug"].nunique())}
    for key in (["variante"], ["fuente", "variante"], ["ciudad", "variante"]):
        g = df.groupby(key)
        tab = pd.DataFrame({"eventos": g.size(), "acuerdo": g["acierta"].mean(),
                            "a_un_grado": g["desvio"].apply(lambda s: float((s.abs() <= 1).mean()))}).reset_index()
        out["por_" + "_".join(key)] = tab.to_dict("records")
    return out


def _jsonable(x: Any) -> Any:
    if dataclasses.is_dataclass(x) and not isinstance(x, type):
        return {f.name: _jsonable(getattr(x, f.name)) for f in dataclasses.fields(x)}
    if isinstance(x, pd.DataFrame):
        return [_jsonable(r) for r in x.to_dict("records")]
    if isinstance(x, dict):
        return {str(k): _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        return None if not math.isfinite(float(x)) else float(x)
    if isinstance(x, (datetime, date, pd.Timestamp)):
        return x.isoformat()
    return x


def _ci(e: Any, pct: bool = True) -> str:
    if e is None or not math.isfinite(getattr(e, "value", math.nan)):
        return "s/d"
    f = (lambda v: f"{v:+.1%}") if pct else (lambda v: f"{v:+.4f}")
    return f"{f(e.value)} [{f(e.ci_low)}, {f(e.ci_high)}] (n={e.n})"


def _print_score(s: Any) -> None:
    b, bc = s.brier_all, s.brier_confirmation
    print(f"\n== {s.label or 'todas'} (medio spread {s.params['medio_spread'] * 100:g}¢): {s.rows} filas, "
          f"{s.events} eventos, {s.period[0]} a {s.period[1]}")
    print(f"   Brier oráculo {b['brier_oraculo']:.4f} vs mercado {b['brier_mercado']:.4f}; ganancia {_ci(b['ganancia'], False)}")
    print(f"   En confirmación: oráculo {bc['brier_oraculo']:.4f} vs mercado {bc['brier_mercado']:.4f}; "
          f"ganancia {_ci(bc['ganancia'], False)}")
    w = s.weight
    print(f"   Peso de confianza (descubrimiento): {w.value:.2f} [{w.ci_low:.2f}, {w.ci_high:.2f}]; usado {s.params['peso_usado']:.2f}")
    for g in s.grid:
        print(f"   umbral {g['min_edge']:.2f}: {g['operaciones']} operaciones, ventaja {_ci(g['ventaja'])}, "
              f"p una cola {g['p_una_cola']:.3f}")
    print(f"   Umbral elegido: {s.chosen_edge}; supera Bonferroni en descubrimiento: {'sí' if s.survived_discovery else 'no'}")
    if s.confirmation:
        c = s.confirmation
        print(f"   Confirmación: ventaja por dólar {_ci(c['edge'])}, {c['trades']} operaciones, {c['events']} eventos; "
              f"veredicto: {s.card.verdict if s.card else 's/d'}")
    else:
        print("   Confirmación: sin operaciones suficientes.")


def _evaluate(args: argparse.Namespace) -> int:
    from pmidas.oracles.scoring import evaluate

    cutoff = datetime.fromisoformat(args.corte).replace(tzinfo=UTC)
    frame = C.backtest_frame(SINCE, UNTIL, cutoff=cutoff, min_volume=args.volumen_minimo)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUT_DIR / "clima_frame.parquet.tmp"
    frame.to_parquet(tmp, index=False)
    tmp.replace(OUT_DIR / "clima_frame.parquet")
    print(f"Marco: {len(frame)} filas, {frame['cluster'].nunique()} eventos, {frame['condition_id'].nunique()} mercados")
    results: dict[str, Any] = {"oraculo": C.NAME, "version": C.VERSION, "corte": cutoff.date().isoformat(),
                               "generado": datetime.now(UTC).isoformat(), "ciudades": list(C.SAMPLE_CITIES),
                               "volumen_minimo": args.volumen_minimo}
    import json

    with open(C.MODEL_PATH, encoding="utf-8") as f:
        results["modelo"] = json.load(f)
    results["acuerdo_verdad"] = agreement()
    for r in results["acuerdo_verdad"]["por_fuente_variante"]:
        print(f"Verdad METAR vs resolución ({r['fuente']}, reportes {r['variante']}): {r['acuerdo']:.1%} de "
              f"{r['eventos']} eventos; a un grado: {r['a_un_grado']:.1%}")
    t_gap = (frame["t"] - frame["t_info"]) / pd.Timedelta(hours=1)
    print(f"Información alineada con el precio: t − t_info mediana {t_gap.median():.1f} h "
          f"(p90 {t_gap.quantile(0.9):.1f} h)")
    labels = sorted(frame["h"].unique(), key=lambda x: -int(x[:-1]))
    for hs in HALF_SPREADS:
        key = f"medio_spread_{int(round(hs * 100))}c"
        s = evaluate(frame, cutoff=cutoff, half_spread=hs)
        results[key] = {"todas": _jsonable(s)}
        _print_score(s)
        for lab in labels:
            s = evaluate(frame[frame["h"] == lab], cutoff=cutoff, half_spread=hs, label=lab)
            results[key][lab] = _jsonable(s)
            _print_score(s)
    # Sensitivity: the oracle sees everything public at t, also what the price could not know yet.
    naive = C.backtest_frame(SINCE, UNTIL, cutoff=cutoff, min_volume=args.volumen_minimo, align_information=False,
                             save=False)
    results["sensibilidad_sin_alinear"] = {}
    print("\nSensibilidad (sin alinear la información con el precio; sesgo de precio viejo, solo referencia):")
    for lab in ["todas", *labels]:
        part = naive if lab == "todas" else naive[naive["h"] == lab]
        s = evaluate(part, cutoff=cutoff, half_spread=0.01, label="" if lab == "todas" else lab)
        conf = s.confirmation["edge"] if s.confirmation else None
        results["sensibilidad_sin_alinear"][lab] = _jsonable({
            "filas": s.rows, "brier": s.brier_all, "peso": s.weight, "umbral": s.chosen_edge,
            "ventaja_confirmacion": conf, "veredicto": s.card.verdict if s.card else None})
        print(f"   {lab}: Brier oráculo {s.brier_all['brier_oraculo']:.4f} vs mercado {s.brier_all['brier_mercado']:.4f}, "
              f"peso {s.weight.value:.2f}, confirmación {_ci(conf)}")
    from pmidas.fsutil import write_json_atomic

    write_json_atomic(OUT_DIR / "clima_resultados.json", _jsonable(results))
    print(f"\nResultados en {OUT_DIR / 'clima_resultados.json'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="clima_run", description="Oráculo clima.temperatura: datos y evaluación.")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("descargar", help="baja reglas, corridas, METAR y precios (reanudable)")
    d.add_argument("--max-historias", type=int, default=None, help="tope de historias de precios en esta corrida")
    d.add_argument("--refrescar-universo", action="store_true", help="vuelve a leer los mercados del explorador")
    d.add_argument("--volumen-minimo", type=float, default=5_000.0)
    e = sub.add_parser("evaluar", help="ajusta, arma el marco y lo puntúa (sin red)")
    e.add_argument("--corte", default="2026-07-01", help="fecha de corte descubrimiento/confirmación (UTC)")
    e.add_argument("--volumen-minimo", type=float, default=5_000.0)
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return _download(args) if args.cmd == "descargar" else _evaluate(args)


if __name__ == "__main__":
    raise SystemExit(main())
