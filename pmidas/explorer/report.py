"""Explorer report: every strategy card (from the lenses and from saved backtests) on one scale.

Ranking: verdict first (prometedora, dudosa, descartada), then the LOWER end of the 95%
interval of the annualized return (or of the edge per dollar when there is no annualized
figure). Ranking by the lower end rewards what is both large and well measured. Cards that
need speed go to their own table: this system does not compete on latency.

Writes reports/YYYY-MM-DD_explorador.md (Spanish, for a reader who is not a statistician) and
the same content as .json. Card JSON is shared with the backtest engine:
{"snapshot_time", "generated_at", "source", "cards": [card_to_dict(card), ...]}.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from pmidas.explorer.lenses import discover
from pmidas.explorer.lenses.base import LensResult, StrategyCard
from pmidas.explorer.stats import Estimate
from pmidas.paths import REPORTS_DIR

__all__ = [
    "measured",
    "build_markdown", "card_from_dict", "card_to_dict", "coverage", "jsonable", "lens_result_to_dict",
    "load_backtest_cards", "load_saved_results", "rank_cards", "run_lenses", "save_lens_result", "write_report",
]

log = logging.getLogger(__name__)

VERDICT_ORDER = {"prometedora": 0, "dudosa": 1, "descartada": 2}
MAX_TABLE_ROWS = 40  # larger tables stay in the JSON only


# ----------------------------------------------------------------------------- JSON


def jsonable(x: Any) -> Any:
    """Plain JSON types: numpy scalars to Python, NaN/inf to None, tuples to lists, frames to records."""
    if dataclasses.is_dataclass(x) and not isinstance(x, type):
        return jsonable(dataclasses.asdict(x))
    if isinstance(x, pd.DataFrame):
        return [jsonable(r) for r in x.to_dict(orient="records")]
    if isinstance(x, Mapping):
        return {str(k): jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, set, np.ndarray)):
        return [jsonable(v) for v in x]
    if isinstance(x, (bool, np.bool_)):
        return bool(x)
    if isinstance(x, (int, np.integer)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        return float(x) if math.isfinite(float(x)) else None
    if isinstance(x, (datetime, date, pd.Timestamp)):
        return x.isoformat()
    if x is None or isinstance(x, str):
        return x
    if x is pd.NaT:
        return None
    return str(x)


def card_to_dict(card: StrategyCard) -> dict[str, Any]:
    return jsonable(dataclasses.asdict(card))


def _estimate(d: Mapping[str, Any] | None) -> Estimate | None:
    if d is None:
        return None
    f = lambda v: math.nan if v is None else float(v)  # noqa: E731
    return Estimate(f(d.get("value")), f(d.get("ci_low")), f(d.get("ci_high")), int(d.get("n") or 0),
                    f(d.get("level", 0.95)), f(d.get("p_value")))


def card_from_dict(d: Mapping[str, Any]) -> StrategyCard:
    """Inverse of card_to_dict (None numbers come back as NaN inside estimates)."""
    edge = _estimate(d["edge_per_dollar"])
    assert edge is not None
    return StrategyCard(
        lens=d["lens"], name=d["name"], title=d["title"], description=d["description"], edge_per_dollar=edge,
        events=int(d["events"]), trades=int(d["trades"]), hold_days_median=d.get("hold_days_median"),
        annualized_return=_estimate(d.get("annualized_return")), worst_case=d.get("worst_case", ""),
        max_drawdown=d.get("max_drawdown"), capacity_usd_per_day=d.get("capacity_usd_per_day"),
        speed_dependence=d.get("speed_dependence", "ninguna"), period=tuple(d.get("period") or ("", "")),  # type: ignore[arg-type]
        verdict=d.get("verdict", "descartada"), caveats=tuple(d.get("caveats") or ()), details=dict(d.get("details") or {}),
    )


def _dump(path: Path, payload: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(jsonable(payload), ensure_ascii=False, indent=1, allow_nan=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def lens_result_to_dict(result: LensResult, snapshot_time: datetime | None, generated_at: datetime) -> dict[str, Any]:
    return {"snapshot_time": snapshot_time, "generated_at": generated_at, "source": f"lente {result.lens}",
            "lens": result.lens, "question": result.question, "answer": result.answer, "caveats": result.caveats,
            "cards": [card_to_dict(c) for c in result.cards], "tables": result.tables}


def save_lens_result(result: LensResult, snapshot_time: datetime | None, directory: Path | None = None,
                     now: datetime | None = None) -> Path:
    """reports/lentes/<nombre>_<fecha>.json (one per lens and day; a rerun replaces it)."""
    now = now or datetime.now(UTC)
    directory = directory or REPORTS_DIR / "lentes"
    return _dump(directory / f"{result.lens}_{now:%Y-%m-%d}.json", lens_result_to_dict(result, snapshot_time, now))


def _result_from_dict(d: Mapping[str, Any]) -> LensResult:
    return LensResult(lens=d["lens"], question=d["question"], answer=d["answer"],
                      cards=tuple(card_from_dict(c) for c in d.get("cards", [])), tables=dict(d.get("tables") or {}),
                      caveats=tuple(d.get("caveats") or ()))


def load_saved_results(directory: Path | None = None) -> tuple[list[LensResult], datetime | None]:
    """The latest saved result of each lens in reports/lentes (and the oldest snapshot time among them)."""
    directory = directory or REPORTS_DIR / "lentes"
    latest: dict[str, Path] = {}
    for p in sorted(directory.glob("*_????-??-??.json")):
        latest[p.stem.rsplit("_", 1)[0]] = p
    results, snaps = [], []
    for p in latest.values():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            results.append(_result_from_dict(d))
            if d.get("snapshot_time"):
                snaps.append(datetime.fromisoformat(d["snapshot_time"]))
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("No pude leer el resultado guardado %s; lo omito.", p, exc_info=True)
    return results, min(snaps) if snaps else None


def load_backtest_cards(directory: Path | None = None) -> tuple[list[StrategyCard], list[str]]:
    """Cards saved by the backtest engine in reports/backtests/*.json; unreadable files are skipped."""
    directory = directory or REPORTS_DIR / "backtests"
    cards, sources = [], []
    for p in sorted(directory.glob("*.json")) if directory.exists() else []:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            cards += [card_from_dict(c) for c in d.get("cards", [])]
            sources.append(p.name)
        except (OSError, ValueError, KeyError, TypeError, AssertionError):
            log.warning("No pude leer las fichas de backtest de %s; lo omito.", p, exc_info=True)
    return cards, sources


# ----------------------------------------------------------------------------- running


def run_lenses(store, names: Sequence[str] | None = None,
               params: Mapping[str, Mapping[str, Any]] | None = None) -> tuple[list[LensResult], dict[str, str]]:
    """Run the named lenses (all by default). A failing lens is reported, not fatal."""
    lenses = discover()
    unknown = set(names or ()) - set(lenses)
    if unknown:
        raise ValueError(f"lentes desconocidas: {', '.join(sorted(unknown))}; hay: {', '.join(lenses)}")
    results, errors = [], {}
    for name, lens in lenses.items():
        if names and name not in names:
            continue
        try:
            results.append(lens.run(store, **dict((params or {}).get(name, {}))))
        except Exception as exc:  # one broken lens must not hide the others
            log.exception("La lente %s falló", name)
            errors[name] = f"{type(exc).__name__}: {exc}"
    return results, errors


def coverage(store) -> dict[str, Any]:
    """What the data holds, for the report header."""
    q = store.query
    tokens = q("SELECT count(DISTINCT token_id), min(ts), max(ts) FROM prices WHERE bucket_seconds > 0")[0]
    mk = q("SELECT count(*), count(DISTINCT event_id), min(end_time), max(end_time) FROM markets m "
           "JOIN outcomes o ON o.condition_id = m.condition_id AND o.outcome_index = 0 "
           "WHERE o.token_id IN (SELECT DISTINCT token_id FROM prices)")[0]
    total = q("SELECT count(*) FROM markets WHERE resolved AND n_outcomes = 2 AND recurring_kind IS NULL "
              "AND volume_usd >= 5000")[0][0]
    return {"snapshot_time": store.snapshot_time, "tokens_con_precio": tokens[0], "precios_desde": tokens[1],
            "precios_hasta": tokens[2], "mercados_con_precio": mk[0], "eventos_con_precio": mk[1],
            "fin_desde": mk[2], "fin_hasta": mk[3], "universo_de_precios": total}


# ----------------------------------------------------------------------------- ranking


def _score(card: StrategyCard) -> float:
    a = card.annualized_return
    x = a.ci_low if a is not None and math.isfinite(a.ci_low) else card.edge_per_dollar.ci_low
    return x if math.isfinite(x) else -math.inf


def measured(card: StrategyCard) -> bool:
    """A card with a finite edge; one without (e.g. a backtest that found no trade) has nothing to rank.
    Some lenses estimate an edge without simulated trades (programme rewards): those stay."""
    return math.isfinite(card.edge_per_dollar.value)


def rank_cards(cards: Iterable[StrategyCard]) -> tuple[list[StrategyCard], list[StrategyCard]]:
    """(ranked cards that a patient trader can follow, ranked cards that need speed)."""
    ordered = sorted(cards, key=lambda c: (VERDICT_ORDER.get(c.verdict, 3), -_score(c), c.name))
    return [c for c in ordered if c.speed_dependence != "alta"], [c for c in ordered if c.speed_dependence == "alta"]


# ----------------------------------------------------------------------------- markdown


def _pct(x: float | None, digits: int = 1) -> str:
    return "–" if x is None or not math.isfinite(x) else f"{x * 100:+.{digits}f} %"


def _est(e: Estimate | None, digits: int = 1) -> str:
    if e is None or not math.isfinite(e.value):
        return "–"
    return f"{_pct(e.value, digits)} ({_pct(e.ci_low, digits)} a {_pct(e.ci_high, digits)})"


def _num(x: Any) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "–"
    if isinstance(x, (bool, np.bool_)):
        return "sí" if x else "no"
    if isinstance(x, (int, np.integer)):
        return f"{int(x):,}"
    if isinstance(x, (float, np.floating)):
        x = float(x)
        if not math.isfinite(x):
            return "–"
        return f"{x:,.0f}" if abs(x) >= 1000 else f"{x:.4g}"
    return str(x).replace("|", "/")


def _card_table(cards: Sequence[StrategyCard]) -> list[str]:
    lines = ["| # | Veredicto | Estrategia | Lente | Ventaja por dólar (IC 95 %) | Anualizado simple (IC 95 %) "
             "| Eventos | Días de bloqueo | Drawdown | Capacidad USD/día |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for i, c in enumerate(cards, 1):
        lines.append(f"| {i} | {c.verdict} | {c.title} | {c.lens} | {_est(c.edge_per_dollar, 2)} | "
                     f"{_est(c.annualized_return, 0)} | {c.events:,} | {_num(c.hold_days_median)} | "
                     f"{_pct(c.max_drawdown) if c.max_drawdown is not None else '–'} | {_num(c.capacity_usd_per_day)} |")
    return lines


def _table(rows: Any) -> list[str]:
    df = rows if isinstance(rows, pd.DataFrame) else pd.DataFrame(list(rows or []))
    if df.empty:
        return ["(sin filas)"]
    if len(df) > MAX_TABLE_ROWS:
        return [f"({len(df)} filas: están en el .json)"]
    cols = list(df.columns)
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(_num(v) for v in r) + " |" for r in df.itertuples(index=False)]
    return out


GLOSSARY = """## Cómo leer este informe

- **Ficha**: una regla concreta de compra, medida con datos históricos. Nada aquí es un consejo: son mediciones para que decidas tú.
- **Ventaja por dólar**: lo que habría ganado (o perdido) cada dólar apostado, ya descontados el spread supuesto y la comisión. +2 % = 2 centavos por dólar.
- **IC 95 %** (intervalo de confianza): el rango donde probablemente está la ventaja real. Si el número de la izquierda es positivo, la ganancia no se explica por suerte con un 95 % de confianza. Si el rango cruza el cero, puede ser suerte.
- **Eventos**: cuántos sucesos independientes hay detrás (un partido o una elección cuentan una vez aunque tengan muchos mercados). Con menos de ~50, desconfía.
- **Anualizado simple**: la ventaja por operación repetida durante un año según el tiempo que el dinero queda inmovilizado, sin interés compuesto. Es un techo teórico: supone que siempre aparece otra operación igual.
- **Días de bloqueo**: mediana de días desde la compra hasta el cierre del mercado; el cobro puede tardar algo más.
- **Drawdown**: la peor caída de una cartera simulada de 1 000 USD que sigue la regla (hasta 5 % por evento).
- **Capacidad USD/día**: cuánto dinero podría usar la regla por día sin mover mucho los precios. Es una aproximación gruesa.
- **Veredictos**: *prometedora* = superó el filtro de pruebas múltiples en el período de descubrimiento Y se confirmó con datos posteriores que no se usaron para encontrarla; *dudosa* = positiva fuera de muestra pero sin certeza; *descartada* = no gana.
- **Requieren velocidad**: estrategias que solo funcionan llegando antes que otros bots; van aparte.
- **Tablas**: precios, frecuencias y ventajas van como fracción (0.25 = 25 %, -0.02 = pierde 2 centavos por dólar); `_ic_bajo` y `_ic_alto` son los extremos del IC 95 %; `desc` = período de descubrimiento, `conf` = confirmación posterior; «sin filtro» = mostrado solo como referencia, sin corrección por pruebas múltiples.
"""


def build_markdown(results: Sequence[LensResult], backtest_cards: Sequence[StrategyCard], meta: Mapping[str, Any],
                   errors: Mapping[str, str] | None = None) -> str:
    cov = meta.get("coverage") or {}
    snap = meta.get("snapshot_time")
    out = [f"# Informe del explorador — {meta['generated_at']:%Y-%m-%d}", ""]
    out.append(f"- Datos: {'copia de lectura del ' + f'{snap:%Y-%m-%d %H:%M} UTC' if snap else 'el almacén directo'}"
               f"; generado el {meta['generated_at']:%Y-%m-%d %H:%M} UTC.")
    if cov:
        of = (f" de {_num(cov['universo_de_precios'])} posibles" if cov.get("universo_de_precios") is not None else "")
        out.append(f"- Cobertura: {_num(cov.get('mercados_con_precio'))} mercados con historial de precios "
                   f"({_num(cov.get('eventos_con_precio'))} eventos){of} (binarios resueltos, no recurrentes, volumen "
                   f"≥ 5 000 USD); fin programado de {str(cov.get('fin_desde'))[:10]} a {str(cov.get('fin_hasta'))[:10]}. "
                   "Mientras la recolección no termine, la muestra pesa más los mercados grandes: los primeros "
                   "68 147 se bajaron por volumen y el resto llega al azar dentro de cada categoría.")
    if meta.get("backtest_sources"):
        out.append(f"- Fichas de backtest leídas: {', '.join(meta['backtest_sources'])}.")
    for name, err in (errors or {}).items():
        out.append(f"- La lente {name} falló y no está en el informe: {err}")
    out += ["", GLOSSARY]
    cards = [c for r in results for c in r.cards] + list(backtest_cards)
    main, speed = rank_cards(cards)
    alive = [c for c in main if c.verdict != "descartada" and measured(c)]
    out += ["## Ranking", ""]
    out += _card_table(alive) if alive else ["Ninguna estrategia quedó como prometedora o dudosa."]
    out += ["", "## Requieren velocidad", ""]
    out += _card_table(speed) if speed else ["Ninguna ficha depende de la velocidad."]
    out += ["", "## Detalle de las fichas vivas", ""]
    for c in alive:
        sens = c.details.get("sensibilidad_medio_spread") or {}
        out += [f"### {c.title}", "", f"- Regla: {c.description}", f"- Peor caso: {c.worst_case}",
                f"- Período: {c.period[0]} a {c.period[1]}; {c.trades:,} operaciones en {c.events:,} eventos.",
                f"- Identificador: `{c.name}` (lente {c.lens}).", ]
        if sens:
            out.append("- Con otro medio spread: " + "; ".join(
                f"{k}: {_pct(v.get('ventaja'), 2)} ({_pct(v.get('ic_bajo'), 2)} a {_pct(v.get('ic_alto'), 2)})"
                for k, v in sens.items()) + ".")
        out += [f"- Ojo: {cv}" for cv in c.caveats] + [""]
    out += ["## Lo que respondió cada lente", ""]
    for r in results:
        out += [f"### {r.question}", "", r.answer, ""]
        for name, t in r.tables.items():
            out += [f"**Tabla `{name}`**", "", *_table(t), ""]
        if r.caveats:
            out += ["Advertencias:", "", *[f"- {cv}" for cv in r.caveats], ""]
    dead = [c for c in main if c.verdict == "descartada" and measured(c)]
    out += ["## Descartadas", ""]
    out += [f"- {c.title} ({c.lens}): {_est(c.edge_per_dollar, 2)}, {c.events:,} eventos." for c in dead] or ["Ninguna."]
    empty = [c for c in cards if not measured(c)]
    if empty:
        out += ["", "## Sin datos", "", "Fichas sin ventaja medida (no entran en el ranking, diga lo que diga su "
                "veredicto):", ""]
        out += [f"- {c.title} ({c.lens}): veredicto «{c.verdict}», {c.trades:,} operaciones." for c in empty]
    return "\n".join(out) + "\n"


def write_report(results: Sequence[LensResult], backtest_cards: Sequence[StrategyCard], meta: Mapping[str, Any],
                 errors: Mapping[str, str] | None = None, directory: Path | None = None) -> tuple[Path, Path]:
    """reports/YYYY-MM-DD_explorador.md and .json. `meta`: generated_at, snapshot_time, coverage,
    backtest_sources."""
    directory = directory or REPORTS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{meta['generated_at']:%Y-%m-%d}_explorador"
    md = directory / f"{stem}.md"
    tmp = md.with_name(md.name + ".tmp")
    tmp.write_text(build_markdown(results, backtest_cards, meta, errors), encoding="utf-8")
    os.replace(tmp, md)
    main, speed = rank_cards([c for r in results for c in r.cards] + list(backtest_cards))
    payload = {"snapshot_time": meta.get("snapshot_time"), "generated_at": meta["generated_at"], "source": "informe",
               "coverage": meta.get("coverage"), "backtest_sources": meta.get("backtest_sources", []),
               "errors": dict(errors or {}), "cards": [card_to_dict(c) for c in main],
               "speed_cards": [card_to_dict(c) for c in speed],
               "lenses": [{"lens": r.lens, "question": r.question, "answer": r.answer, "caveats": r.caveats,
                           "tables": r.tables} for r in results]}
    return md, _dump(directory / f"{stem}.json", payload)
