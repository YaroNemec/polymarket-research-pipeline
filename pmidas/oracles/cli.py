"""pmidas oracle: oracles, their backtests and the forecast journal. Never places orders.

    pmidas oracle lista                         oracles found, with their journal counts
    pmidas oracle backtest NOMBRE [--corte ...] point-in-time backtest scored against the market
    pmidas oracle pronosticar [--oraculo X]     live forecasts for open markets, into the journal
    pmidas oracle juicio MERCADO PROB [--nota]  your own forecast, with the outside view first
    pmidas oracle resolver                      fetch outcomes of journal markets that ended
    pmidas oracle puntaje [--modo humano]       journal forecasts vs the market, after costs
    pmidas oracle diario [--ultimos 20]         latest journal entries
"""

from __future__ import annotations

import argparse
import logging
import math
import sys
from datetime import UTC, datetime
from typing import Any, Sequence

import numpy as np

from pmidas import oracles
from pmidas.config import parse_duration
from pmidas.explorer.stats import tail_aware_estimate
from pmidas.models import Forecast, Market
from pmidas.oracles import scoring
from pmidas.oracles.journal import DEFAULT_PATH, MODES, OracleJournal
from pmidas.paths import REPORTS_DIR
from pmidas.venue.http import HttpClient, RateLimiter

log = logging.getLogger("pmidas.oracles")
CUTOFF = "2026-07-01"


def _utc(text: str) -> datetime:
    dt = datetime.fromisoformat(text)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _journal(args: argparse.Namespace) -> OracleJournal:
    return OracleJournal(args.diario)


# ------------------------------------------------------------------------------- commands


def cmd_lista(args: argparse.Namespace) -> int:
    found = oracles.discover()
    if not found:
        print("No hay oráculos todavía (cada uno es un módulo de pmidas/oracles con ORACLE).")
    with _journal(args) as j:
        counts = j.forecasts().groupby(["oracle", "mode"]).size().to_dict() if j.path.exists() else {}
    for name, o in found.items():
        live = counts.get((name, "vivo"), 0)
        print(f"- {name} (v{o.version}): {o.description} · {live} pronósticos en vivo en el diario")
    human = sum(v for (o, m), v in counts.items() if m == "humano")
    print(f"- humano: tus juicios con `pmidas oracle juicio` · {human} en el diario")
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    from pmidas.oracles.report import score_lines, write_report

    found = oracles.discover()
    if args.nombre not in found:
        print(f"No existe el oráculo {args.nombre!r}. Hay: {', '.join(found) or 'ninguno'}.")
        return 2
    params: dict[str, Any] = {}
    for kv in args.param or ():
        key, _, value = kv.partition("=")
        params[key.strip()] = value.strip()
    o = found[args.nombre]
    frame = o.backtest_frame(_utc(args.desde), _utc(args.hasta), **params)
    if frame.empty:
        print("El oráculo no devolvió decisiones para ese período.")
        return 1
    cutoff = _utc(args.corte)
    labels = [""] + (sorted(frame["h"].dropna().astype(str).unique()) if "h" in frame else [])
    scores = []
    for label in labels:
        part = frame if not label else frame[frame["h"].astype(str) == label]
        if len(part) < 10:
            continue
        scores.append(scoring.evaluate(part, cutoff=cutoff, half_spread=args.medio_spread, weight=args.peso,
                                       label=label or "todas", n_boot=args.boot))
    for s in scores:
        print("\n".join(score_lines(s)))
    path = write_report(args.nombre, scores, REPORTS_DIR / "oraculos",
                        header=[f"Oráculo {o.name} v{o.version}: {o.description}"])
    print(f"Informe: {path}")
    return 0


def _http(args: argparse.Namespace) -> HttpClient:
    return HttpClient(limiter=RateLimiter(safety=args.safety))


def cmd_pronosticar(args: argparse.Namespace) -> int:
    from pmidas.oracles.live import contexts, iter_open_markets

    found = oracles.discover()
    chosen = {n: o for n, o in found.items() if not args.oraculo or n in args.oraculo}
    if not chosen:
        print("No hay oráculos para correr.")
        return 2
    now = datetime.now(UTC)
    with _http(args) as http, _journal(args) as j:
        per: dict[str, list[Market]] = {n: [] for n in chosen}
        for m in iter_open_markets(http, now, days=args.dias, volume_min=args.volumen_min):
            for n, o in chosen.items():
                if len(per[n]) < args.max_mercados and o.applies(m):
                    per[n].append(m)
            if all(len(v) >= args.max_mercados for v in per.values()):
                break
        for n, markets in per.items():
            forecasts: list[Forecast] = []
            for m in markets:
                try:
                    forecasts += chosen[n].forecast(m, now)
                except Exception as e:  # noqa: BLE001 - one market must not stop the rest
                    log.warning("%s: sin pronóstico para %s (%s)", n, m.condition_id, e)
            ctx, _ = contexts(http, markets) if markets else ({}, {})
            new = j.record(forecasts, ctx, mode="vivo", recorded_at=now)
            print(f"{n}: {len(markets)} mercados, {len(forecasts)} pronósticos, {new} nuevos en el diario.")
            gaps = sorted(((abs(f.p - ctx[f.token_id].price), f) for f in forecasts
                           if f.token_id in ctx and ctx[f.token_id].price is not None), key=lambda x: -x[0])
            for gap, f in gaps[:5]:
                print(f"   {gap * 100:4.1f} pts · oráculo {f.p:.2f} vs mercado {ctx[f.token_id].price:.2f} · "
                      f"{ctx[f.token_id].market.question[:80]}")
    return 0


def cmd_juicio(args: argparse.Namespace) -> int:
    from pmidas.oracles.live import contexts, find_markets

    p = float(args.prob)
    p = p / 100.0 if p > 1 else p
    if not 0 <= p <= 1:
        print("La probabilidad va entre 0 y 1 (o entre 0 y 100).")
        return 2
    now = datetime.now(UTC)
    with _http(args) as http:
        markets = find_markets(http, args.mercado)
        if len(markets) != 1:
            print("No encontré ese mercado." if not markets else "Ese evento tiene varios mercados; elige uno por su slug:")
            for m in markets[:40]:
                print(f"  {m.slug} · {m.question}")
            return 2
        m = markets[0]
        ctx, books = contexts(http, [m])
    yes, no = m.outcomes[0], m.outcomes[1]
    if args.resultado and args.resultado.strip().lower() == no.label.lower():
        p = 1.0 - p
    price = ctx[yes.token_id].price
    left = (m.end_time - now).total_seconds() / 86400 if m.end_time else float("nan")
    print(f"Mercado: {m.question}")
    print(f"  fin programado {m.end_time:%Y-%m-%d %H:%M} UTC ({left:.1f} días) · volumen {m.volume_usd:,.0f} USD"
          if m.end_time else "  sin fecha de fin")
    print(f"  precio de {yes.label} ahora: {price:.3f}" if price is not None else "  sin precio ahora")
    _outside(m, price, left, args)
    print(f"Tu probabilidad de {yes.label}: {p:.3f}" + (f" ({(p - price) * 100:+.1f} puntos contra el mercado)"
                                                         if price is not None else ""))
    for o, q in ((yes, p), (no, 1.0 - p)):
        book = books.get(o.token_id)
        ask = book.best_ask if book else None
        if ask:
            fee = m.fees.taker_fee(1.0, ask)
            print(f"  si tu número es correcto, comprar {o.label} al ask {ask:.3f} vale {q / (ask + fee) - 1:+.1%} "
                  "por dólar en esperanza (antes de tus propios errores)")
    if args.no_registrar:
        print("No se registró (--no-registrar).")
        return 0
    until = m.end_time
    if args.valido_hasta:
        until = now + parse_duration(args.valido_hasta) if args.valido_hasta[-1:].isalpha() else _utc(args.valido_hasta)
    f = Forecast(oracle="humano", condition_id=m.condition_id, token_id=yes.token_id, p=p, as_of=now,
                 valid_until=until, version="", note=args.nota or "")
    with _journal(args) as j:
        new = j.record([f], ctx, mode="humano", recorded_at=now)
    print("Registrado en el diario." if new else "Ya estaba registrado.",
          "Se puntúa cuando el mercado resuelva: pmidas oracle resolver y luego pmidas oracle puntaje --modo humano.")
    return 0


def _outside(m: Market, price: float | None, left: float, args: argparse.Namespace) -> None:
    if price is None or not math.isfinite(left):
        return
    try:
        from pmidas.explorer.snapshot import open_for_reading
        from pmidas.oracles.base_rates import outside_view

        store = open_for_reading()
    except Exception as e:  # noqa: BLE001 - the outside view is help, not a requirement
        print(f"  (vista de afuera no disponible: {type(e).__name__})")
        return
    try:
        view = outside_view(store, m.question, price, left)
    finally:
        store.close()
    for line in (view.lines() if view else ["Vista de afuera: no hay una clase de mercados parecidos con datos."]):
        print(line)


def cmd_resolver(args: argparse.Namespace) -> int:
    from pmidas.venue.gamma import GammaClient

    now = datetime.now(UTC)
    with _journal(args) as j:
        cids = j.unresolved_conditions(now)
        if not cids:
            print("No hay mercados del diario esperando resultado.")
            return 0
        with _http(args) as http:
            markets = GammaClient(http).markets_by_condition(cids)
        n = j.record_resolutions(m for m in markets if m.resolved)
    print(f"{len(cids)} mercados consultados; {n} resultados guardados.")
    return 0


def cmd_puntaje(args: argparse.Namespace) -> int:
    from pmidas.oracles.report import _brier

    with _journal(args) as j:
        frame = j.scored_frame(mode=args.modo, oracle=args.oraculo)
    if frame.empty:
        print("Todavía no hay pronósticos resueltos con precio de mercado. Corre `pmidas oracle resolver` "
              "cuando terminen los mercados.")
        return 0
    print(f"{len(frame)} pronósticos resueltos, {frame['cluster'].nunique()} eventos.")
    print(_brier(scoring.brier_gain(frame, n_boot=args.boot)) + ".")
    for edge in scoring.EDGE_GRID:
        tr = scoring.trades(frame, half_spread=args.medio_spread, min_edge=edge, weight=1.0)
        if len(tr) == 0:
            print(f"  umbral {edge * 100:g}¢: sin operaciones")
            continue
        est = tail_aware_estimate(tr["ret"].to_numpy(), tr["cluster"].to_numpy(), n_boot=args.boot)
        print(f"  umbral {edge * 100:g}¢: {len(tr)} operaciones, retorno medio {est.value:+.1%} por dólar "
              f"(IC 95 % {est.ci_low:+.1%} a {est.ci_high:+.1%}, {est.n} eventos)")
    if len(frame) <= 60:
        print("Detalle:")
        for r in frame.sort_values("t").itertuples(index=False):
            print(f"  {r.t:%Y-%m-%d} {r.oracle}: {r.p_oracle:.2f} vs mercado {r.p_market:.2f} → pagó {r.payout:g} · "
                  f"{str(r.question)[:70]}")
    if frame["cluster"].nunique() < 30:
        print("Con menos de 30 eventos esto es anecdótico: sirve para mirar, no para concluir.")
    return 0


def cmd_diario(args: argparse.Namespace) -> int:
    with _journal(args) as j:
        df = j.forecasts(mode=args.modo)
    for r in df.tail(args.ultimos).itertuples(index=False):
        price = f"{r.market_price:.2f}" if r.market_price is not None and np.isfinite(r.market_price) else "—"
        print(f"{r.as_of[:16]} {r.mode:6} {r.oracle:22} p={r.p:.3f} mercado={price} · {str(r.question)[:70]}")
    print(f"{len(df)} entradas en {DEFAULT_PATH if args.diario == DEFAULT_PATH else args.diario}.")
    return 0


# ----------------------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pmidas oracle", description="Oráculos: pronósticos con datos de afuera (no opera).")
    p.add_argument("--diario", default=DEFAULT_PATH, help="archivo del diario de pronósticos")
    p.add_argument("--safety", type=float, default=0.1, help="fracción de los límites de la API a usar (0.1)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("lista", help="oráculos disponibles").set_defaults(func=cmd_lista)
    b = sub.add_parser("backtest", help="backtest punto en el tiempo, medido contra el mercado")
    b.add_argument("nombre")
    b.add_argument("--desde", default="2025-11-01")
    b.add_argument("--hasta", default=datetime.now(UTC).date().isoformat())
    b.add_argument("--corte", default=CUTOFF, help=f"fin del descubrimiento ({CUTOFF})")
    b.add_argument("--medio-spread", type=float, default=0.01)
    b.add_argument("--peso", type=float, default=None, help="peso fijo (por defecto se mide en el descubrimiento)")
    b.add_argument("--boot", type=int, default=1000)
    b.add_argument("--param", action="append", help="clave=valor para el oráculo (repetible)")
    b.set_defaults(func=cmd_backtest)
    f = sub.add_parser("pronosticar", help="pronósticos en vivo de los mercados abiertos, al diario")
    f.add_argument("--oraculo", action="append")
    f.add_argument("--dias", type=float, default=7.0, help="mercados que terminan en estos días (7)")
    f.add_argument("--volumen-min", type=float, default=1000.0)
    f.add_argument("--max-mercados", type=int, default=300, help="por oráculo (300)")
    f.set_defaults(func=cmd_pronosticar)
    jz = sub.add_parser("juicio", help="registra tu probabilidad para un mercado")
    jz.add_argument("mercado", help="condition id, slug o enlace de polymarket.com")
    jz.add_argument("prob", help="tu probabilidad del primer resultado (0–1 o 0–100)")
    jz.add_argument("--resultado", help="si la probabilidad es de otro resultado (por ejemplo No)")
    jz.add_argument("--nota", help="por qué: queda en el diario")
    jz.add_argument("--valido-hasta", help="fecha ISO o duración (3d, 12h); por defecto el fin del mercado")
    jz.add_argument("--no-registrar", action="store_true", help="solo mostrar, sin registrar")
    jz.set_defaults(func=cmd_juicio)
    sub.add_parser("resolver", help="trae los resultados de los mercados terminados").set_defaults(func=cmd_resolver)
    s = sub.add_parser("puntaje", help="cómo le fue al diario contra el mercado")
    s.add_argument("--modo", choices=MODES)
    s.add_argument("--oraculo")
    s.add_argument("--medio-spread", type=float, default=0.01)
    s.add_argument("--boot", type=int, default=1000)
    s.set_defaults(func=cmd_puntaje)
    d = sub.add_parser("diario", help="últimas entradas del diario")
    d.add_argument("--modo", choices=MODES)
    d.add_argument("--ultimos", type=int, default=20)
    d.set_defaults(func=cmd_diario)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    if not sys.stdout.isatty():
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
