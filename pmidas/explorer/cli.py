"""Explorer CLI: collect public Polymarket data into data/explorer.duckdb and show its state.

    uv run python -m pmidas.explorer.cli collect markets|prices|leaderboard|wallets|trades|all [opciones]
    uv run python -m pmidas.explorer.cli status
    uv run python -m pmidas.explorer.cli lens [NOMBRE|all] [--param clave=valor ...]
    uv run python -m pmidas.explorer.cli report [--guardadas]
    uv run python -m pmidas.explorer.cli backtest|sample|scan ...   (each with its own options)

`pmidas explore ...` (pmidas/cli.py) delegates here through `main(argv) -> int`.
Every collection is resumable: run the same command again and it continues where it stopped.
Read only: it never signs, never trades.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Sequence

from pmidas.explorer import collect as C
from pmidas.explorer.progress import Progress, status_file_for
from pmidas.explorer.snapshot import SnapshotTimer, StoreBusy, open_for_reading, write_snapshot
from pmidas.explorer.store import DEFAULT_DB, ExplorerStore
from pmidas.paths import LOGS_DIR, REPORTS_DIR
from pmidas.venue.data_api import BUCKET_3H, DataApiClient
from pmidas.venue.gamma import GammaClient
from pmidas.venue.http import DEFAULT_SAFETY, ApiError, HttpClient, RateLimiter

log = logging.getLogger("pmidas.explorer")

WHAT = ("markets", "prices", "leaderboard", "wallets", "trades", "all")

# Commands that live in their own module with their own options: `explore <cmd> ...` hands
# everything after <cmd> to <module>.main(argv). Their options go after the command name.
DELEGATED = {
    "backtest": ("pmidas.explorer.backtest_cli", "reproduce una hoja sobre la historia, con el mismo código que en real (no opera)"),
    "sample": ("pmidas.explorer.sample_cli", "muestra al azar de wallets, para medir cuántas ganan de forma consistente"),
    "scan": ("pmidas.explorer.scan", "busca en vivo precios incoherentes entre mercados relacionados (solo lectura)"),
}


def _date(s: str) -> date:
    return date.fromisoformat(s)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pmidas explore", description="Explorador de Polymarket: datos públicos, solo lectura.")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"archivo DuckDB (por defecto {DEFAULT_DB})")
    p.add_argument("-v", "--verbose", action="store_true", help="más detalle en el log")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("collect", help="baja datos públicos al almacén (reanudable)")
    c.add_argument("what", choices=WHAT, help="qué recolectar; 'all' = leaderboard, wallets, trades (si --trades-top > 0), markets y prices, en ese orden")
    c.add_argument("--since", type=_date, default=C.DEFAULT_SINCE, help="mercados cerrados desde esta fecha (2025-01-01)")
    c.add_argument("--market-min-volume", type=float, default=1000.0, help="volumen mínimo en USD de los mercados (1000)")
    c.add_argument("--price-min-volume", type=float, default=5000.0, help="volumen mínimo para bajar precios (5000)")
    c.add_argument("--bucket", type=int, default=BUCKET_3H, choices=(10800, 43200), help="ancho del bucket en segundos (10800 = 3 h)")
    c.add_argument("--max-tokens", type=int, default=None, help="máximo de tokens de precios en esta corrida")
    c.add_argument("--include-recurring", action="store_true", help="incluir series recurrentes (up/down...) en precios")
    c.add_argument("--depth", type=int, default=1000, help="filas por ranking (1000)")
    c.add_argument("--deep-depth", type=int, default=5000, help="filas del ranking histórico general por PnL (5000)")
    c.add_argument("--top", type=int, default=400, help="wallets del ranking histórico a seguir (400)")
    c.add_argument("--max-positions", type=int, default=2000, help="posiciones cerradas más recientes por wallet (2000)")
    c.add_argument("--trades-top", type=int, default=50, help="wallets para 'trades' (50; 0 = omitir en 'all')")
    c.add_argument("--max-trades", type=int, default=5000, help="trades más recientes por wallet (5000)")
    c.add_argument("--workers", type=int, default=6, help="pedidos en paralelo (6); el ritmo lo limita --safety")
    c.add_argument("--safety", type=float, default=DEFAULT_SAFETY, help=f"fracción de los límites documentados a usar ({DEFAULT_SAFETY})")
    c.add_argument("--max-minutes", type=float, default=None, help="cortar ordenadamente tras N minutos (se reanuda después)")
    c.add_argument("--max-pages", type=int, default=None, help="máximo de páginas por mes de mercados (para muestras)")
    c.add_argument("--no-tags", action="store_true", help="no pedir tags de mercados (más rápido; categoría peor)")
    c.add_argument("--refresh", action="store_true", help="rehacer también lo ya terminado")
    c.add_argument("--snapshot-minutes", type=float, default=30.0,
                   help="cada cuántos minutos publicar la copia de lectura para las lentes (30; 0 = nunca)")
    c.add_argument("--price-order", choices=("random", "volume"), default="random",
                   help="orden de los precios dentro de cada categoría: random (muestra pareja a medio camino) o volume (los más grandes primero)")

    sub.add_parser("status", help="filas por tabla, fechas, categorías y estado de la recolección")

    ln = sub.add_parser("lens", help="corre una lente (o todas) sobre los datos y guarda su resultado")
    ln.add_argument("nombre", nargs="?", default="all", help="nombre de la lente o 'all' (por defecto)")
    ln.add_argument("--param", action="append", default=[], metavar="clave=valor",
                    help="parámetro de la lente; con 'all' usa lente.clave=valor (repetible)")
    ln.add_argument("--reports-dir", type=Path, default=REPORTS_DIR, help=argparse.SUPPRESS)

    rp = sub.add_parser("report", help="ordena las fichas de todas las lentes y backtests en reports/")
    rp.add_argument("--param", action="append", default=[], metavar="lente.clave=valor",
                    help="parámetro para una lente (repetible)")
    rp.add_argument("--guardadas", action="store_true",
                    help="usar los últimos resultados guardados en reports/lentes en vez de correr las lentes")
    rp.add_argument("--reports-dir", type=Path, default=REPORTS_DIR, help=argparse.SUPPRESS)

    for name, (_, text) in DELEGATED.items():  # listed for --help; main() dispatches them first
        sub.add_parser(name, help=f"{text}; opciones: pmidas explore {name} --help", add_help=False)
    return p


def _setup_logging(verbose: bool) -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=logging.INFO if verbose else logging.WARNING,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    pm = logging.getLogger("pmidas")
    log_file = (LOGS_DIR / "explorer.log").resolve()
    if not any(isinstance(h, logging.FileHandler) and Path(h.baseFilename) == log_file for h in pm.handlers):
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        pm.addHandler(fh)
    logging.getLogger("pmidas").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _collect(args: argparse.Namespace, progress: Progress) -> int:
    from filelock import FileLock, Timeout

    lock = FileLock(str(Path(args.db).with_suffix(".lock")))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        print("Ya hay una recolección corriendo sobre este almacén. Mira su avance con: "
              "uv run python -m pmidas.explorer.cli status")
        return 2
    deadline = C.Deadline(args.max_minutes)
    http = HttpClient(limiter=RateLimiter(safety=args.safety))
    gamma, data = GammaClient(http), DataApiClient(http)
    store = ExplorerStore(args.db)
    # Lenses cannot open the store while we write it: publish a read-only copy now and then.
    store.after_write = SnapshotTimer(store, args.snapshot_minutes).maybe
    what = args.what
    try:
        # People first (minutes), then the long market crawl; prices need the markets.
        if what in ("leaderboard", "all") and not deadline.reached:
            n = C.collect_leaderboard(store, data, progress, depth=args.depth, deep_depth=args.deep_depth,
                                      refresh=args.refresh)
            progress.note(f"Rankings: {n:,} filas nuevas.")
        if what in ("wallets", "all") and not deadline.reached:
            n = C.collect_wallets(store, data, progress, top=args.top, max_positions=args.max_positions,
                                  workers=max(1, min(args.workers, 4)), refresh=args.refresh, deadline=deadline)
            progress.note(f"Wallets: {n:,} posiciones guardadas.")
        if (what == "trades" or (what == "all" and args.trades_top > 0)) and not deadline.reached:
            n = C.collect_trades(store, data, progress, top=args.trades_top, max_trades=args.max_trades,
                                 workers=max(1, min(args.workers, 4)), refresh=args.refresh, deadline=deadline)
            progress.note(f"Trades: {n:,} guardados.")
        if what in ("markets", "all") and not deadline.reached:
            n = C.collect_markets(store, gamma, progress, since=args.since, min_volume=args.market_min_volume,
                                  include_tags=not args.no_tags, refresh=args.refresh, max_pages=args.max_pages,
                                  workers=max(1, min(args.workers, 6)),
                                  deadline=deadline)
            progress.note(f"Mercados: {n:,} leídos en esta corrida.")
        if what in ("prices", "all") and not deadline.reached:
            n = C.collect_prices(store, data, progress, bucket=args.bucket, min_volume=args.price_min_volume,
                                 since=args.since, max_tokens=args.max_tokens, workers=args.workers,
                                 include_recurring=args.include_recurring, deadline=deadline,
                                 order=args.price_order)
            progress.note(f"Precios: {n:,} puntos en esta corrida.")
        if args.snapshot_minutes:
            progress.note("Renovando la copia de lectura...")
            write_snapshot(store)
        progress.finish("Recolección terminada." if not deadline.reached else
                        "Corte por tiempo: vuelve a correr el mismo comando para seguir.")
        return 0
    except KeyboardInterrupt:
        progress.finish("Interrumpido. Vuelve a correr el mismo comando para seguir donde quedó.")
        return 130
    except ApiError as exc:
        progress.finish(f"Error de la API: {exc}. Lo hecho queda guardado; reintenta más tarde.")
        log.exception("Recolección detenida por la API")
        return 1
    except Exception as exc:
        # Ctrl+C during a DuckDB statement surfaces as an interrupt error, not KeyboardInterrupt.
        # The statement is rolled back and every write is idempotent, so resuming is safe.
        if "interrupt" not in f"{type(exc).__name__} {exc}".lower():
            raise
        progress.finish("Interrumpido. Vuelve a correr el mismo comando para seguir donde quedó.")
        return 130
    finally:
        store.close()
        http.close()
        lock.release()


def _fmt(v: object) -> str:
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, int):
        return f"{v:,}"
    return "-" if v is None else str(v)


def _print_progress(db: Path) -> None:
    status_file = status_file_for(db)
    print(f"Avance de la recolección según {status_file}:")
    try:
        print(json.dumps(json.loads(status_file.read_text(encoding="utf-8")), ensure_ascii=False, indent=2))
    except (OSError, ValueError):
        print("(sin archivo de avance)")


def _status(args: argparse.Namespace) -> int:
    try:
        store = open_for_reading(args.db)
    except FileNotFoundError:
        print(f"Todavía no hay almacén en {args.db}. Empieza con: "
              "uv run python -m pmidas.explorer.cli collect markets")
        return 0
    except StoreBusy:
        print("El almacén está en uso por una recolección y todavía no publicó su copia de lectura.")
        _print_progress(args.db)
        return 0
    with store:
        if store.snapshot_time is not None:
            print(f"Hay una recolección en curso. Lo que sigue es su copia de lectura del "
                  f"{store.snapshot_time:%Y-%m-%d %H:%M} UTC.")
            _print_progress(args.db)
        s = C.summary(store)
    print(f"Almacén: {store.path}")
    print("Filas por tabla:")
    for t, n in s["tablas"].items():
        print(f"  {t:<17} {n:>14,}")
    m = s["mercados"]
    print(f"Mercados: cierre de {_fmt(m['cierre_min'])} a {_fmt(m['cierre_max'])}; "
          f"resueltos {_fmt(m['resueltos'])}; recurrentes (fuera del conteo principal) {_fmt(m['recurrentes'])}")
    if s["versiones"]:
        print("Protocolo: " + ", ".join(f"V{v or '?'} {n:,}" for v, n in s["versiones"]))
    if s["recurrentes"]:
        print("Recurrentes: " + ", ".join(f"{k} {n:,}" for k, n in s["recurrentes"]))
    print("Por categoría (mercados principales / recurrentes / eventos principales):")
    for cat, main_n, rec_n, ev in s["categorias"]:
        print(f"  {cat:<12} {main_n:>10,} {rec_n:>10,} {ev:>10,}")
    tok, t0, t1 = s["precios"]
    print(f"Precios: {_fmt(tok)} tokens, de {_fmt(t0)} a {_fmt(t1)}")
    for cat, n in s["precios_por_categoria"]:
        print(f"  {cat:<12} {n:>10,} tokens")
    snap, boards, wallets = s["rankings"]
    print(f"Rankings: foto del {_fmt(snap)}, {_fmt(boards)} tablas, {_fmt(wallets)} wallets distintos")
    w, w0, w1 = s["wallets"]
    print(f"PnL por wallet: {_fmt(w)} wallets, de {_fmt(w0)} a {_fmt(w1)}")
    if s["unidades"]:
        print("Unidades de trabajo (hechas / a medias / con error):")
        for kind, d, r, e in s["unidades"]:
            print(f"  {kind:<12} {d:>8,} {r:>8,} {e:>8,}")
    return 0


# ------------------------------------------------------------------------ lenses and report


def _param_value(raw: str) -> object:
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _lens_params(items: Sequence[str], names: Sequence[str], single: str | None) -> dict[str, dict[str, object]]:
    """'clave=valor' (for a single lens, or for every lens) and 'lente.clave=valor'."""
    out: dict[str, dict[str, object]] = {n: {} for n in names}
    for item in items:
        if "=" not in item:
            raise ValueError(f"parámetro sin '=': {item!r} (usa clave=valor)")
        key, value = item.split("=", 1)
        lens, dot, k = key.partition(".")
        if dot and lens in out:
            out[lens][k] = _param_value(value)
        else:
            for n in ([single] if single else names):
                out[n][key] = _param_value(value)
    return out


def _open_data(db: Path):
    """The store or its snapshot, with a line saying which one; None (and a message) if absent."""
    try:
        store = open_for_reading(db)
    except FileNotFoundError:
        print(f"Todavía no hay almacén en {db}. Empieza con: uv run python -m pmidas.explorer.cli collect markets")
        return None
    except StoreBusy:
        print("El almacén está en uso por una recolección y todavía no publicó su copia de lectura.")
        return None
    if store.snapshot_time is not None:
        print(f"Datos: copia de lectura del {store.snapshot_time:%Y-%m-%d %H:%M} UTC ({store.path}).")
    else:
        print(f"Datos: el almacén {store.path} (no hay recolección en curso).")
    return store


def _pc(x: float) -> str:
    return "–" if x != x else f"{x:+.2%}"  # NaN-safe


def _print_result(result, path: Path | None) -> None:
    print(f"\n== {result.lens}: {result.question}")
    print(result.answer)
    for c in result.cards:
        e = c.edge_per_dollar
        print(f"  [{c.verdict}] {c.title}: {_pc(e.value)} por dólar (IC 95 % {_pc(e.ci_low)} a {_pc(e.ci_high)}), "
              f"{c.events:,} eventos")
    if path is not None:
        print(f"Guardado en {path}")


def _lens(args: argparse.Namespace) -> int:
    from pmidas.explorer import report as R
    from pmidas.explorer.lenses import discover

    names = list(discover())
    single = None if args.nombre == "all" else args.nombre
    if single and single not in names:
        print(f"No existe la lente {single!r}. Lentes disponibles: {', '.join(names) or '(ninguna)'}")
        return 2
    try:
        params = _lens_params(args.param, names, single)
    except ValueError as exc:
        print(f"Parámetro inválido: {exc}")
        return 2
    store = _open_data(args.db)
    if store is None:
        return 1
    with store:
        snap = store.snapshot_time
        results, errors = R.run_lenses(store, [single] if single else None, params)
    for r in results:
        _print_result(r, R.save_lens_result(r, snap, args.reports_dir / "lentes"))
    for name, err in errors.items():
        print(f"La lente {name} falló: {err}")
    return 1 if errors else 0


def _report(args: argparse.Namespace) -> int:
    from datetime import UTC

    from pmidas.explorer import report as R
    from pmidas.explorer.lenses import discover

    errors: dict[str, str] = {}
    cov = None
    if args.guardadas:
        results, snap = R.load_saved_results(args.reports_dir / "lentes")
        for r in results:  # the header's coverage, from a lens that reported it
            rows = r.tables.get("cobertura") or []
            first = rows[0] if isinstance(rows, list) and rows else {}
            if isinstance(first, dict) and "eventos_con_precio" in first:
                cov = {"mercados_con_precio": first.get("mercados_con_precio"),
                       "eventos_con_precio": first.get("eventos_con_precio"),
                       "fin_desde": first.get("fin_programado_desde"), "fin_hasta": first.get("fin_programado_hasta")}
                break
        print(f"Usando {len(results)} resultados guardados en {args.reports_dir / 'lentes'}"
              + (f" (datos del {snap:%Y-%m-%d %H:%M} UTC)." if snap else "."))
    else:
        names = list(discover())
        try:
            params = _lens_params(args.param, names, None)
        except ValueError as exc:
            print(f"Parámetro inválido: {exc}")
            return 2
        store = _open_data(args.db)
        if store is None:
            return 1
        with store:
            snap = store.snapshot_time
            cov = R.coverage(store)
            results, errors = R.run_lenses(store, None, params)
        for r in results:
            R.save_lens_result(r, snap, args.reports_dir / "lentes")
    cards, sources = R.load_backtest_cards(args.reports_dir / "backtests")
    meta = {"generated_at": datetime.now(UTC), "snapshot_time": snap, "coverage": cov, "backtest_sources": sources}
    md, js = R.write_report(results, cards, meta, errors, args.reports_dir)
    main_cards, speed = R.rank_cards([c for r in results for c in r.cards] + cards)
    for i, c in enumerate([c for c in main_cards if c.verdict != "descartada" and R.measured(c)][:15], 1):
        print(f"{i:>2}. [{c.verdict}] {c.title} ({c.lens}): {_pc(c.edge_per_dollar.value)} por dólar, "
              f"IC bajo {_pc(c.edge_per_dollar.ci_low)}")
    print(f"Informe: {md}\nDatos del informe: {js}")
    return 1 if errors else 0


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        # A console gets Unicode anyway; a pipe or file gets UTF-8 instead of the ANSI code page.
        if sys.stdout.isatty():
            sys.stdout.reconfigure(errors="replace")
        else:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    argv = list(sys.argv[1:] if argv is None else argv)
    command = next((a for a in argv if a in DELEGATED or a in ("collect", "status", "lens", "report")), None)
    if command in DELEGATED:
        if argv[0] == command:
            return int(importlib.import_module(DELEGATED[command][0]).main(argv[1:]) or 0)
        # `explore --db X backtest ...`: these commands take their own options, after the name.
        print(f"Las opciones de «{command}» van después del comando: pmidas explore {command} ... "
              f"(ver pmidas explore {command} --help).")
        return 2
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    if args.command == "collect":
        return _collect(args, Progress(status_file=status_file_for(args.db)))
    if args.command == "status":
        return _status(args)
    if args.command == "lens":
        return _lens(args)
    if args.command == "report":
        return _report(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
