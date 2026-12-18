"""Backtest report of the crypto oracle: build the frame, score it, save frame and numbers.

Scoring is pmidas.oracles.scoring.evaluate with the cutoff of 2026-07-01: overall, per
horizon label `h`, per market family (above, range, touch), at half-spreads of 1 and 2 cents,
plus two checks: clusters by calendar date across coins (coins move together, so one day is
closer to one independent draw than one event is), and the stale-price artifact (spot at the
decision time against a market price hours older), which is reported, never used.

The volatility source of BTC and ETH (DVOL or realized) is chosen on the discovery period only.
"""

from __future__ import annotations

import dataclasses
import logging
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from pmidas.explorer.stats import Estimate
from pmidas.oracles import cripto as C
from pmidas.oracles import cripto_data as D
from pmidas.oracles import scoring as S
from pmidas.paths import REPORTS_DIR

__all__ = ["choose_sources", "run", "score_json", "to_jsonable"]

log = logging.getLogger(__name__)

CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)
OUT_DIR = REPORTS_DIR / "oraculos"
HALF_SPREADS = (0.01, 0.02)
# Robustness cut fixed in advance: BTC and ETH books are the deep ones; the thin SOL/XRP
# buckets are where one-sided books (phantom midpoints) live.
DEEP_COINS = ("BTC", "ETH")


def to_jsonable(x: Any) -> Any:
    """Estimates, frames, numpy scalars and NaN into plain JSON values."""
    if isinstance(x, Estimate):
        return {"valor": to_jsonable(x.value), "ic_bajo": to_jsonable(x.ci_low), "ic_alto": to_jsonable(x.ci_high),
                "n": int(x.n)}
    if dataclasses.is_dataclass(x) and not isinstance(x, type):
        return {f.name: to_jsonable(getattr(x, f.name)) for f in dataclasses.fields(x)}
    if isinstance(x, pd.DataFrame):
        return [to_jsonable(r) for r in x.to_dict(orient="records")]
    if isinstance(x, dict):
        return {str(k): to_jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [to_jsonable(v) for v in x]
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        return None if not math.isfinite(float(x)) else round(float(x), 6)
    if isinstance(x, (pd.Timestamp, datetime)):
        return x.isoformat()
    return x


def confirmation_trades(s: S.OracleScore, frame: pd.DataFrame) -> list[dict[str, Any]]:
    """The confirmation trades behind the edge, with what tells a real price from a midpoint
    of a one-sided book: coin, market price, volume and how far the oracle was."""
    if s.chosen_edge is None:
        return []
    oos = frame[frame["t"] >= CUTOFF]
    tr = S.trades(oos, half_spread=float(s.params["medio_spread"]), min_edge=float(s.chosen_edge),
                  weight=float(s.params["peso_usado"]))
    cols = ["question", "h", "coin", "kind", "side", "p_market", "p_oracle", "payout", "ret", "volume_usd"]
    return to_jsonable(tr[cols].rename(columns={"question": "pregunta", "side": "lado", "ret": "retorno",
                                                "volume_usd": "volumen"}).to_dict("records"))


def score_json(s: S.OracleScore, frame: pd.DataFrame) -> dict[str, Any]:
    disc = frame[frame["closed_time"] < CUTOFF]
    conf = s.confirmation or {}
    ops = confirmation_trades(s, frame) if conf else []
    mid = [o for o in ops if 0.40 <= o["p_market"] <= 0.60 and o["coin"] not in DEEP_COINS]
    return {
        "etiqueta": s.label or "todo",
        "filas": s.rows, "eventos": s.events, "periodo": list(s.period),
        "brier_todo": to_jsonable(s.brier_all),
        "brier_descubrimiento": to_jsonable(S.brier_gain(disc)) if len(disc) else None,
        "brier_confirmacion": to_jsonable(s.brier_confirmation),
        "peso_confianza_descubrimiento": to_jsonable(s.weight),
        "peso_confianza_confirmacion": to_jsonable(S.trust_weight(frame[frame["t"] >= CUTOFF])),
        "grilla_descubrimiento": to_jsonable(s.grid),
        "min_edge_elegido": s.chosen_edge,
        "sobrevivio_descubrimiento": s.survived_discovery,
        "confirmacion": None if not conf else {
            "ventaja_por_dolar": to_jsonable(conf["edge"]), "acierto": to_jsonable(conf["hit_rate"]),
            "operaciones": conf["trades"], "eventos": conf["events"], "dias_mediana": to_jsonable(conf["hold_days_median"]),
            "anualizada": to_jsonable(conf["annualized"]), "peor_mes": conf["worst_month"],
            "retorno_peor_mes": to_jsonable(conf["worst_month_return"]), "periodo": list(conf["period"]),
            "cartera": to_jsonable(conf["portfolio"]), "peores": to_jsonable(conf["worst_trades"][:3]),
            "en_libros_finos_a_medio": len(mid),  # SOL/XRP/... at 0.40-0.60: the one-sided-book band
            "operaciones_detalle": ops,
        },
        "veredicto": s.card.verdict if s.card else "sin operaciones suficientes en confirmación",
        "calibracion": to_jsonable(s.calibration),
        "parametros": to_jsonable(s.params),
    }


def choose_sources(frame: pd.DataFrame) -> tuple[dict[str, str], dict[str, Any]]:
    """Per coin, the volatility source with the lower Brier on discovery rows (closed before
    the cutoff). Coins without DVOL use realized volatility."""
    disc = frame[frame["closed_time"] < CUTOFF]
    choice, detail = {}, {}
    for coin, g in disc.groupby("coin"):
        g = g[np.isfinite(g["p_rv"]) & np.isfinite(g["p_dvol"])]
        if g.empty:
            choice[str(coin)] = "rv"
            continue
        y = g["payout"].to_numpy(dtype=float)
        b_rv = float(np.mean((g["p_rv"] - y) ** 2))
        b_dv = float(np.mean((g["p_dvol"] - y) ** 2))
        choice[str(coin)] = "dvol" if b_dv < b_rv else "rv"
        detail[str(coin)] = {"filas_descubrimiento": int(len(g)), "brier_rv": round(b_rv, 6), "brier_dvol": round(b_dv, 6),
                             "elegida": choice[str(coin)]}
    return choice, detail


def _evaluate(frame: pd.DataFrame, label: str, half_spread: float) -> dict[str, Any] | None:
    if frame.empty or frame["cluster"].nunique() < 2:
        return None
    score = S.evaluate(frame, cutoff=CUTOFF, half_spread=half_spread, label=label)
    return score_json(score, frame)


def _summary(r: dict[str, Any] | None) -> str:
    if r is None:
        return "sin datos"
    g = r["brier_todo"]["ganancia"]
    w = r["peso_confianza_descubrimiento"]
    conf = r["confirmacion"]
    edge = (f"ventaja conf. {conf['ventaja_por_dolar']['valor']:+.3f} [{conf['ventaja_por_dolar']['ic_bajo']:+.3f}, "
            f"{conf['ventaja_por_dolar']['ic_alto']:+.3f}] en {conf['operaciones']} op./{conf['eventos']} ev. "
            f"({conf['en_libros_finos_a_medio']} en libros finos a 0,40-0,60)"
            if conf and conf["ventaja_por_dolar"]["valor"] is not None else "sin operaciones en confirmación")
    gv = g["valor"] if g["valor"] is not None else float("nan")
    return (f"{r['filas']:>6} filas {r['eventos']:>5} ev. | Brier or. {r['brier_todo']['brier_oraculo']:.4f} vs merc. "
            f"{r['brier_todo']['brier_mercado']:.4f} (ganancia {gv:+.4f}) | peso {w['valor'] if w['valor'] is not None else float('nan'):.2f} "
            f"| umbral {r['min_edge_elegido']} | {edge} | {r['veredicto']}")


def run(*, sample: int = 0, out_dir: Path = OUT_DIR, cache: Path = D.CACHE_DIR) -> dict[str, Any]:
    """Build the frame from cached data, score it and write cripto_frame.parquet and
    cripto_resultados.json under reports/oraculos/."""
    params, _ = C.load_params(cache)
    mk, pts = D.load_universe(cache=cache)
    if sample:
        mk = mk.sample(n=min(sample, len(mk)), random_state=0)
    points = C.market_points(mk, pts, cache)
    raw = C.build_frame(mk, points, params, cache=cache)
    counts = dict(raw.attrs.get("conteos", {}))
    choice, detail = choose_sources(raw)
    C.save_source_choice(choice, cache)
    frame = C.apply_source(raw, choice)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "cripto_frame.parquet.tmp"
    frame.to_parquet(tmp, index=False)
    tmp.replace(out_dir / "cripto_frame.parquet")

    results: dict[str, Any] = {
        "oraculo": C.NAME, "version": C.VERSION, "generado": datetime.now(UTC).isoformat(),
        "corte": CUTOFF.date().isoformat(), "copia_explorador": str(mk["snapshot_time"].iloc[0]) if len(mk) else None,
        "mercados_universo": int(len(mk)), "mercados_con_precio": int(points["token_id"].nunique()),
        "filas": int(len(frame)), "eventos": int(frame["cluster"].nunique()), "dias": int(frame["date_cluster"].nunique()),
        "filas_por_h": frame["h"].value_counts().to_dict(), "filas_por_familia": frame["family"].value_counts().to_dict(),
        "conteos": counts, "fuente_volatilidad": choice, "eleccion_fuente": detail, "modelo": params.to_json(),
        "antiguedad_precio_h": {q: round(float(frame["price_age_h"].quantile(q)), 2) for q in (0.1, 0.5, 0.9)},
        "por_medio_spread": {},
    }
    for hs in HALF_SPREADS:
        block: dict[str, Any] = {"todo": _evaluate(frame, "", hs)}
        block["por_h"] = {h: _evaluate(frame[frame["h"] == h], h, hs) for h in C.HORIZONS}
        block["por_familia"] = {f: _evaluate(frame[frame["family"] == f], f, hs) for f in ("above", "range", "touch")}
        deep = frame["coin"].isin(DEEP_COINS)
        block["por_moneda"] = {"BTC+ETH": _evaluate(frame[deep], "btc_eth", hs),
                               "otras": _evaluate(frame[~deep], "otras", hs)}
        dated = frame.assign(cluster=frame["date_cluster"])
        block["cluster_por_fecha"] = {"todo": _evaluate(dated, "fecha", hs),
                                      **{f: _evaluate(dated[dated["family"] == f], f"fecha.{f}", hs)
                                         for f in ("above", "range", "touch")}}
        results["por_medio_spread"][f"{hs:.2f}"] = block

    # Diagnostics only: spot at the decision time against a price learned hours earlier, and
    # every market price kept, phantom midpoints of one-sided books included.
    naive = C.apply_source(C.build_frame(mk, points, params, cache=cache, as_of_rule="t"), choice)
    results["diagnostico_spot_en_t"] = {
        "nota": "NO es un resultado: usa el spot de la hora de decisión contra un precio de mercado de horas antes.",
        "todo": _evaluate(naive, "spot_en_t", 0.01),
    }
    loose = C.apply_source(C.build_frame(mk, points, params, cache=cache, quality=False), choice)
    results["diagnostico_sin_filtro_calidad"] = {
        "nota": "NO es un resultado: incluye precios fantasma (punto medio de un libro de un solo lado, ~0.50).",
        "todo": _evaluate(loose, "sin_filtro", 0.01),
    }
    from pmidas.fsutil import write_json_atomic

    write_json_atomic(out_dir / "cripto_resultados.json", to_jsonable(results))
    _print(results)
    return results


def _print(res: dict[str, Any]) -> None:
    print(f"Oráculo {res['oraculo']} v{res['version']}: {res['filas']:,} filas, {res['eventos']:,} eventos, "
          f"{res['dias']} días; corte {res['corte']}. Fuente de volatilidad: {res['fuente_volatilidad']}.")
    for hs, block in res["por_medio_spread"].items():
        print(f"\n— Medio spread {hs}")
        print(f"  todo      {_summary(block['todo'])}")
        for h, r in block["por_h"].items():
            print(f"  h={h:<6}  {_summary(r)}")
        for f, r in block["por_familia"].items():
            print(f"  {f:<9} {_summary(r)}")
        for f, r in block["por_moneda"].items():
            print(f"  {f:<9} {_summary(r)}")
        for f, r in block["cluster_por_fecha"].items():
            print(f"  fecha/{f:<6}{_summary(r)}")
    print(f"\nConteos: {res['conteos']}")
    print(f"Diagnóstico (no es resultado) spot en t: {_summary(res['diagnostico_spot_en_t']['todo'])}")
    print(f"Diagnóstico (no es resultado) sin filtro de calidad: {_summary(res['diagnostico_sin_filtro_calidad']['todo'])}")
