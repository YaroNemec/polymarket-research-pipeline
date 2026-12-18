"""Command line for the football oracle: data, price histories, backtest and report.

    uv run --frozen python -m pmidas.oracles.futbol_run datos      # football-data CSVs + Polymarket markets
    uv run --frozen python -m pmidas.oracles.futbol_run precios    # Polymarket histories (slow, ~1/s)
    uv run --frozen python -m pmidas.oracles.futbol_run backtest   # frame, scoring, reports

Read only: public data, no keys, no orders. Output in Spanish.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import UTC, datetime

import pandas as pd

from pmidas.oracles import futbol_data as D
from pmidas.oracles import futbol_frame as F

__all__ = ["FETCH_SHARE", "main", "price_targets"]

log = logging.getLogger(__name__)

CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)
# Share of the matched events whose histories the explorer lacks that we download ourselves,
# per league group: the Data API budget (RESEARCH_SAFETY, about one request a second) allows
# ~10k tokens in three hours. Events are picked by a hash of their id, never by outcome or price.
FETCH_SHARE = {"top5": 1.0, "europa": 0.40, "nuevas": 0.25}
GROUP_ORDER = ("top5", "europa", "nuevas")


def price_targets(rows: pd.DataFrame, share: dict[str, float] = FETCH_SHARE) -> pd.DataFrame:
    """Markets (one YES token each) to fetch: matched events in the sample, not held by the
    explorer, top-5 leagues first; events stay whole so a partial run leaves complete matches."""
    r = rows[~rows["explorer_prices"].astype(bool)].drop_duplicates("token_id")
    r = r[[F.event_share_ok(e, share.get(g, 0.0)) for e, g in zip(r["event_id"], r["group"])]]
    order = {g: i for i, g in enumerate(GROUP_ORDER)}
    r = r.assign(_g=r["group"].map(order), _k=[hash_key(e) for e in r["event_id"]])
    return r.sort_values(["_g", "_k", "event_id", "outcome"]).drop(columns=["_g", "_k"]).reset_index(drop=True)


def hash_key(event_id: object) -> str:
    import hashlib

    return hashlib.md5(str(event_id).encode("utf-8")).hexdigest()


def load_rows() -> tuple[F.MatchResult, pd.DataFrame]:
    odds = D.load_odds(since=F.POLY_START.to_pydatetime().replace(tzinfo=UTC))
    markets = D.load_market_cache()
    res = F.match_all(odds, markets)
    return res, F.outcome_rows(res.matches, markets)


def cmd_datos(args: argparse.Namespace) -> int:
    paths = D.fetch_all(max_age_hours=args.max_horas)
    print(f"Archivos de football-data listos: {len(paths)} (en {D.FUTBOL_DIR / 'csv'}).")
    mk = D.refresh_market_cache()
    print(f"Mercados de partidos de Polymarket: {len(mk)} en {mk['event_id'].nunique()} eventos.")
    return 0


def cmd_precios(args: argparse.Namespace) -> int:
    from pmidas.oracles.prices import PriceCache

    _, rows = load_rows()
    targets = price_targets(rows)
    if args.max_tokens:
        targets = targets.head(args.max_tokens)
    tokens = targets["token_id"].tolist()
    path = D.FUTBOL_DIR / "prices.duckdb"
    print(f"Historias a revisar: {len(tokens)} (las ya bajadas se saltan).", flush=True)
    done, started = 0, time.monotonic()
    for i in range(0, len(tokens), args.lote):
        chunk = tokens[i:i + args.lote]
        for attempt in range(120):  # the backtest may be reading the file: wait for it
            try:
                cache = PriceCache(path)
                break
            except Exception:  # noqa: BLE001 - duckdb lock
                time.sleep(5)
        else:
            print("La caché de precios sigue ocupada; corto aquí.")
            return 1
        try:
            done += cache.fetch(chunk, log_every=10**9)
        finally:
            cache.close()
        mins = (time.monotonic() - started) / 60
        print(f"{min(i + args.lote, len(tokens))}/{len(tokens)} revisadas, {done} bajadas, {mins:.0f} min.", flush=True)
        time.sleep(args.pausa)
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    from pmidas.oracles import futbol_report as R

    return R.run(args)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    p = argparse.ArgumentParser(prog="futbol_run", description="Oráculo de fútbol: datos, precios y backtest.")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("datos", help="baja los CSV de football-data y lee los mercados de Polymarket")
    d.add_argument("--max-horas", type=float, default=24.0, help="reusar CSV más nuevos que esto (horas)")
    d.set_defaults(func=cmd_datos)
    pr = sub.add_parser("precios", help="baja historias de precios que el explorador no tiene (lento)")
    pr.add_argument("--max-tokens", type=int, default=0)
    pr.add_argument("--lote", type=int, default=100)
    pr.add_argument("--pausa", type=float, default=10.0, help="segundos libres entre lotes para que otros lean")
    pr.set_defaults(func=cmd_precios)
    b = sub.add_parser("backtest", help="arma el marco, lo puntúa y escribe los reportes")
    b.add_argument("--n-boot", type=int, default=1000)
    b.set_defaults(func=cmd_backtest)
    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
