"""Command line of the wallet sample: `pmidas explore sample [recolectar|estado] [opciones]`.

Collection is resumable (run the same command again), polite (a fifth of the documented rate
limits, at most 3 workers) and read only: public data, nothing is signed or traded.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import date
from pathlib import Path
from typing import Sequence

from pmidas.explorer.jobs import Deadline
from pmidas.explorer.progress import Progress
from pmidas.explorer.sample import (
    SAMPLE_DB, build_frame, collect_pool, collect_wallets, ensure_draw, open_sample, open_sample_for_reading,
    publish_copy,
)
from pmidas.explorer.store import DEFAULT_DB
from pmidas.venue.data_api import DataApiClient
from pmidas.venue.http import HttpClient, RateLimiter

__all__ = ["build_parser", "main"]


def _status(path: Path) -> int:
    try:
        store = open_sample_for_reading(path)
    except FileNotFoundError:
        print(f"Todavía no hay muestra en {path}.")
        return 0
    with store:
        if store.snapshot_time is not None:
            print(f"Recolección en curso; copia del {store.snapshot_time:%Y-%m-%d %H:%M} UTC.")
        meta = dict(store.query("SELECT key, value FROM sample_meta"))
        print(f"Muestra: {path}")
        print(f"Ventana de cierre: {meta.get('since')} a {meta.get('until')}; semilla {meta.get('seed')}; "
              f"marco de {meta.get('frame_size')} mercados")
        for st, n in store.query("SELECT status, count(*) FROM sample_markets GROUP BY 1 ORDER BY 1"):
            print(f"  mercados {st:<8} {n:>8,}")
        print(f"  pozo: {meta.get('pool_size', '(sin sortear)')} wallets")
        for st, n in store.query("SELECT status, count(*) FROM sample_wallets GROUP BY 1 ORDER BY 1"):
            print(f"  wallets {st:<9} {n:>8,}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pmidas explore sample",
                                description="Muestra aleatoria de control de wallets (solo lectura, datos públicos).")
    p.add_argument("accion", nargs="?", default="recolectar", choices=("recolectar", "estado"))
    p.add_argument("--db", type=Path, default=SAMPLE_DB, help=f"almacén de la muestra ({SAMPLE_DB})")
    p.add_argument("--source", type=Path, default=DEFAULT_DB, help="almacén principal (se lee su copia)")
    p.add_argument("--since", type=date.fromisoformat, default=date(2026, 7, 1), help="cierre desde (2026-07-01)")
    p.add_argument("--until", type=date.fromisoformat, default=date(2026, 12, 1), help="cierre antes de (2026-12-01)")
    p.add_argument("--markets", type=int, default=600, help="mercados a muestrear (600)")
    p.add_argument("--min-per-stratum", type=int, default=2, help="mínimo de mercados por estrato (2)")
    p.add_argument("--wallets", type=int, default=200, help="wallets a completar en orden de sorteo (200 = piloto)")
    p.add_argument("--seed", type=int, default=20261211)
    p.add_argument("--max-trade-pages", type=int, default=5, help="páginas de 1000 trades por mercado (5)")
    p.add_argument("--max-positions", type=int, default=2000, help="posiciones cerradas por wallet (2000)")
    p.add_argument("--max-trades", type=int, default=1000, help="trades por wallet y modo (1000)")
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--safety", type=float, default=0.2, help="fracción de los límites documentados (0.2)")
    p.add_argument("--max-minutes", type=float, default=None)
    p.add_argument("--snapshot-minutes", type=float, default=10.0, help="copia de lectura cada N min (10)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.accion == "estado":
        return _status(args.db)
    from filelock import FileLock, Timeout

    lock = FileLock(str(Path(args.db).with_suffix(".lock")))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        print("Ya hay una recolección de la muestra corriendo sobre ese archivo.")
        return 2
    progress = Progress(status_file=Path(str(args.db) + ".progress.json"))
    deadline = Deadline(args.max_minutes)
    http = HttpClient(limiter=RateLimiter(safety=args.safety))
    data = DataApiClient(http)
    store = open_sample(args.db)
    last = [time.monotonic()]

    def maybe_copy() -> None:
        if args.snapshot_minutes and time.monotonic() - last[0] > args.snapshot_minutes * 60:
            last[0] = time.monotonic()
            publish_copy(store)

    store.after_write = maybe_copy
    workers = max(1, min(args.workers, 3))
    try:
        build_frame(store, args.source, args.since, args.until, args.markets, args.seed, args.min_per_stratum,
                    progress)
        if not collect_pool(store, data, progress, workers=workers, max_trade_pages=args.max_trade_pages,
                            deadline=deadline):
            progress.finish("Quedan mercados por leer (corte o errores): vuelve a correr el mismo comando.")
            return 0 if deadline.reached else 1
        ensure_draw(store, args.seed, progress)
        n = collect_wallets(store, data, progress, target=args.wallets, workers=workers,
                            max_positions=args.max_positions, max_trades=args.max_trades, deadline=deadline)
        publish_copy(store)
        progress.finish(f"Listo: {n} wallets nuevos en esta corrida." if not deadline.reached else
                        f"Corte por tiempo tras {n} wallets: vuelve a correr el mismo comando para seguir.")
        return 0
    except KeyboardInterrupt:
        progress.finish("Interrumpido; vuelve a correr el mismo comando para seguir.")
        return 130
    finally:
        store.close()
        http.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
