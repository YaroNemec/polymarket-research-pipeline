"""Backtest CLI: one leaf over the explorer history, with the live decision path.

    uv run python -m pmidas.explorer.backtest_cli <hoja> [--desde 2026-01-01 --hasta 2026-12-01]
        [--paso 3h] [--medio-spread 0.01] [--capital 1000] [--ejecucion maker|taker]
        [--param clave=valor ...] [--corte 2026-09-01 --grid clave=v1,v2 ... --medir-prima]

Leaf and trunk parameters start from config/pmidas.toml ([leaves.<hoja>], [trunk], [planner],
[risk]); `--param` and `--tronco` override them. `.env` is never read: the money caps of a
backtest are its own options (--tope-*), so a result never depends on secrets.
Reads with open_for_reading (the 30-minute read-only copy while a collection runs), closes the
store as soon as the data is loaded, and writes reports/backtests/<hoja>_<fecha>.json.
Read only: it never signs, never trades, never touches the network.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import tomllib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

from pmidas.config import parse_duration
from pmidas.explorer.backtest import BacktestParams, card, load_data, metrics, run_backtest, save
from pmidas.explorer.backtest.walkforward import walk_forward
from pmidas.explorer.snapshot import StoreBusy, open_for_reading
from pmidas.explorer.store import DEFAULT_DB
from pmidas.paths import CONFIG_DIR, REPORTS_DIR
from pmidas.stratia.registry import RESERVED

log = logging.getLogger("pmidas.explorer.backtest")


def _day(s: str) -> datetime:
    return datetime.combine(date.fromisoformat(s), datetime.min.time(), tzinfo=UTC)


def _value(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _pairs(items: Sequence[str], what: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"{what} {item!r}: se esperaba clave=valor")
        k, v = item.split("=", 1)
        out[k.strip()] = _value(v.strip())
    return out


def _grid(items: Sequence[str]) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"--grid {item!r}: se esperaba clave=v1,v2,...")
        k, v = item.split("=", 1)
        parsed = _value(v.strip())
        out[k.strip()] = parsed if isinstance(parsed, list) else [_value(x.strip()) for x in v.split(",")]
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pmidas explore backtest",
                                description="Backtest de una hoja sobre la historia del explorador. Solo lectura: nunca opera.")
    p.add_argument("hoja", help="nombre de la hoja (pmidas/stratia/leaves/<hoja>.py)")
    p.add_argument("--desde", type=_day, default=_day("2026-01-01"), help="inicio del periodo, fecha UTC (2026-01-01)")
    p.add_argument("--hasta", type=_day, default=None, help="fin del periodo, fecha UTC (por defecto: hoy)")
    p.add_argument("--paso", default="3h", help="cada cuánto corre la estrategia simulada (3h)")
    p.add_argument("--medio-spread", type=float, default=0.01, help="medio spread del libro sintético en dólares (0.01)")
    p.add_argument("--profundidad", type=float, default=200.0, help="acciones por nivel del libro sintético (200)")
    p.add_argument("--niveles", type=int, default=3, help="niveles por lado del libro sintético (3)")
    p.add_argument("--capital", type=float, default=1000.0, help="capital inicial en USD (1000)")
    p.add_argument("--presupuesto", type=float, default=None, help="presupuesto de la hoja en USD (todo el capital)")
    p.add_argument("--ejecucion", choices=("maker", "taker"), default="maker",
                   help="maker = el camino real (post-only); taker = investigación: cruza el spread y paga comisión")
    p.add_argument("--demora-resolucion", default="6h", help="tiempo del cierre al cobro (6h)")
    p.add_argument("--edad-max-precio", default="2d", help="un precio más viejo no da libro (2d)")
    p.add_argument("--param", action="append", default=[], metavar="CLAVE=VALOR", help="parámetro de la hoja (JSON o texto)")
    p.add_argument("--tronco", action="append", default=[], metavar="CLAVE=VALOR", help="parámetro del tronco")
    p.add_argument("--tope-orden", type=float, default=10.0, help="USD por orden (10)")
    p.add_argument("--tope-mercado", type=float, default=25.0, help="USD por mercado (25)")
    p.add_argument("--tope-evento", type=float, default=50.0, help="USD por evento (50)")
    p.add_argument("--tope-total", type=float, default=None, help="exposición total en USD (el capital)")
    p.add_argument("--ventaja-min", type=float, default=0.02, help="ventaja mínima por acción tras comisiones (0.02)")
    p.add_argument("--ordenes-por-paso", type=int, default=20, help="órdenes nuevas por paso (20)")
    p.add_argument("--max-drawdown", type=float, default=None, help="%% de caída desde el pico que detiene las compras (apagado)")
    p.add_argument("--perdida-diaria", type=float, default=None, help="USD de pérdida en el día UTC que detiene las compras (apagado)")
    p.add_argument("--volumen-minimo", type=float, default=5000.0, help="volumen FINAL mínimo del universo (5000; es selección con información futura)")
    p.add_argument("--volumen-supuesto", type=float, default=10000.0, help="volumen que ve la hoja en todo mercado (10000)")
    p.add_argument("--incluir-recurrentes", action="store_true", help="incluir series recurrentes")
    p.add_argument("--corte", type=_day, default=None, help="walk-forward: entrena antes de esta fecha y prueba después")
    p.add_argument("--grid", action="append", default=[], metavar="CLAVE=V1,V2", help="valores a probar en entrenamiento")
    p.add_argument("--medir-prima", action="store_true", help="mide la prima de favorite_hold en el entrenamiento")
    p.add_argument("--min-eventos", type=int, default=20, help="eventos mínimos para elegir una combinación (20)")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"almacén DuckDB (por defecto {DEFAULT_DB})")
    p.add_argument("--config", type=Path, default=CONFIG_DIR / "pmidas.toml", help="config/pmidas.toml de donde salen los parámetros")
    p.add_argument("--sin-config", action="store_true", help="no leer config/pmidas.toml: solo los valores por defecto del código")
    p.add_argument("--salida", type=Path, default=REPORTS_DIR / "backtests", help="carpeta de resultados")
    p.add_argument("--no-guardar", action="store_true", help="no escribir el JSON de resultados")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def _config(path: Path, leaf: str, use: bool) -> tuple[dict, dict, dict, dict]:
    if not use or not path.exists():
        return {}, {"name": "kelly"}, {}, {}
    with open(path, "rb") as f:
        data = tomllib.load(f)
    leaf_cfg = {k: v for k, v in data.get("leaves", {}).get(leaf, {}).items() if k not in RESERVED}
    return leaf_cfg, dict(data.get("trunk", {"name": "kelly"})), dict(data.get("planner", {})), dict(data.get("risk", {}))


def make_params(a: argparse.Namespace) -> BacktestParams:
    leaf_cfg, trunk_cfg, planner, risk = _config(a.config, a.hoja, not a.sin_config)
    end = a.hasta or _day(datetime.now(UTC).date().isoformat())
    return BacktestParams(
        leaf=a.hoja, start=a.desde, end=end, leaf_params={**leaf_cfg, **_pairs(a.param, "--param")},
        trunk={**trunk_cfg, **_pairs(a.tronco, "--tronco")}, step=parse_duration(a.paso), capital=a.capital,
        budget_usd=a.presupuesto, half_spread=a.medio_spread, depth=a.profundidad, levels=a.niveles,
        max_price_age=parse_duration(a.edad_max_precio), resolution_delay=parse_duration(a.demora_resolucion),
        execution=a.ejecucion, max_order_usd=a.tope_orden, max_market_usd=a.tope_mercado,
        max_event_usd=a.tope_evento, max_total_usd=a.tope_total, min_edge=a.ventaja_min,
        max_orders_per_run=a.ordenes_por_paso, max_daily_loss_usd=a.perdida_diaria, max_drawdown_pct=a.max_drawdown,
        min_minutes_to_close=float(risk.get("min_minutes_to_close", 30.0)),
        price_policy=str(planner.get("price_policy", "improve")), reprice_ticks=int(planner.get("reprice_ticks", 1)),
        order_ttl_minutes=float(planner.get("order_ttl_minutes", 0.0)), post_only=bool(planner.get("post_only", True)),
    )


def _f(x: Any, fmt: str = "+.4f") -> str:
    return "n/d" if x is None or (isinstance(x, float) and not math.isfinite(x)) else format(x, fmt)


def summary_lines(m: dict[str, Any], title: str) -> list[str]:
    e = m["ventaja_por_dolar"] or {}
    lines = [
        f"--- {title} ({m['periodo'][0][:10]} a {m['periodo'][1][:10]}) ---",
        f"  PnL {m['pnl_usd']:+.2f} USD sobre {m['capital_usd']:.0f} ({m['retorno_sobre_capital']:+.2%}; "
        f"{m['retorno_anual_simple']:+.2%} al año, simple)",
        f"  ventaja por dólar {_f(e.get('value'))} [IC 95% {_f(e.get('ci_low'))}, {_f(e.get('ci_high'))}] "
        f"con {m['eventos']} eventos independientes, {m['posiciones']} posiciones, {m['llenados']} llenados",
        f"  acierto {_f(m['tasa_de_acierto'], '.1%')} · max drawdown {m['max_drawdown']:.1%} · rotación "
        f"{m['rotacion']:.2f}x · capital usado {m['uso_de_capital_medio']:.1%} medio, {m['uso_de_capital_max']:.1%} máx",
        f"  comisiones {m['comisiones_usd']:.2f} USD · tenencia mediana {_f(m['dias_de_tenencia_mediana'], '.1f')} días · "
        f"exposición máx por evento {m['exposicion_max_por_evento_usd']:.2f} USD · posiciones abiertas al final "
        f"{m['posiciones_abiertas_al_final']}",
    ]
    for w in m["peores_perdidas"][:3]:
        lines.append(f"  pérdida: {w['pnl_usd']:+.2f} USD · {w['lado']} a {_f(w['precio_medio'], '.3f')} · "
                     f"{w['categoria']} · {w['pregunta'][:70]}")
    c = m["contadores"]
    lines.append(f"  señales {c.get('señales', 0)} · órdenes enviadas {c.get('órdenes_enviadas', 0)} · bloqueadas por "
                 f"risk {c.get('órdenes_bloqueadas', 0)}")
    for err in m["errores_de_la_hoja"][:3]:
        lines.append(f"  (!) {err}")
    return lines


def main(argv: Sequence[str] | None = None, out=print) -> int:
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # a pipe gets UTF-8, not the ANSI page
    parser = build_parser()
    a = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    try:
        params = make_params(a)
        grid = _grid(a.grid)
    except (ValueError, TypeError, tomllib.TOMLDecodeError) as e:
        out(f"error en los parámetros: {e}")
        return 2
    if a.medir_prima and a.corte is None:
        out("--medir-prima necesita --corte: la prima se mide en el entrenamiento, antes del corte")
        return 2
    if a.corte is not None and not params.start < a.corte < params.end:
        out("--corte debe caer entre --desde y --hasta")
        return 2
    try:
        store = open_for_reading(a.db)
    except FileNotFoundError:
        out(f"no existe el almacén {a.db}: primero hay que recolectar (pmidas explore collect)")
        return 2
    except StoreBusy as e:
        out(f"{e}")
        return 2
    try:
        source = (f"copia de lectura del {store.snapshot_time:%Y-%m-%d %H:%M} UTC (hay una recolección en curso)"
                  if store.snapshot_time else "almacén directo (nadie escribe)")
        out(f"=== backtest de {params.leaf} · {params.start:%Y-%m-%d} a {params.end:%Y-%m-%d} · paso "
            f"{params.step.total_seconds() / 3600:g} h · ejecución {params.execution} ===")
        out(f"  datos: {source}")
        data = load_data(store, params.start, params.end, min_volume=a.volumen_minimo,
                         include_recurring=a.incluir_recurrentes, assumed_volume_usd=a.volumen_supuesto)
    except Exception as e:  # noqa: BLE001 - bad SQL or a half-written snapshot: say it in plain words
        log.exception("No se pudieron cargar los datos")
        out(f"no se pudieron cargar los datos: {type(e).__name__}: {e}")
        return 1
    finally:
        store.close()
    out(f"  universo: {len(data.markets)} mercados con historia, {len(data.px)} puntos de precio · volumen FINAL >= "
        f"{a.volumen_minimo:g} USD")
    for n in data.notes:
        out(f"  nota: {n}")
    if not data.markets:
        out("  no hay mercados con historia en ese periodo: nada que simular")
        return 1
    try:
        if a.corte is None:
            res = run_backtest(data, params, progress=_progress(out))
            m = metrics(res, data)
            cards = [card(res, data, m, in_sample=False)]
            report: dict[str, Any] = m
            for line in summary_lines(m, "resultado"):
                out(line)
            if not res.validated:
                out("  la hoja no está validada (VALIDATED = False): esto es evidencia, la decisión es tuya")
        else:
            wf = walk_forward(data, params, grid, a.corte, measure=a.medir_prima, min_events=a.min_eventos, progress=out)
            out(f"  elegidos en entrenamiento: {json.dumps(wf['elegidos'], ensure_ascii=False, default=str)}")
            if wf["nota"]:
                out(f"  (!) {wf['nota']}")
            for line in summary_lines(wf["metricas_entrenamiento"], "ENTRENAMIENTO (en muestra)"):
                out(line)
            for line in summary_lines(wf["metricas_prueba"], "PRUEBA (fuera de muestra)"):
                out(line)
            cards = wf["cards"]
            report = {k: v for k, v in wf.items() if k not in ("cards", "resultados")}
        for c in cards:
            out(f"  ficha {c.name}: veredicto {c.verdict}")
    except (ValueError, TypeError, ImportError) as e:
        out(f"error: {type(e).__name__}: {e}")
        return 2
    if not a.no_guardar:
        info = {**params.describe(), "grid": grid, "corte": a.corte.isoformat() if a.corte else None,
                "volumen_minimo_final": a.volumen_minimo, "volumen_supuesto": a.volumen_supuesto}
        path = save(params.leaf, params=info, cards=cards, metrics_=report, snapshot_time=data.snapshot_time,
                    out_dir=a.salida)
        out(f"  resultados: {path}")
    return 0


def _progress(out):
    last = [-1]

    def show(i: int, n: int) -> None:
        pct = int(i * 10 / max(n, 1))
        if pct != last[0] and pct < 10:
            last[0] = pct
            if pct > 0:
                out(f"  ... {pct * 10}%")

    return show


if __name__ == "__main__":
    sys.exit(main())
