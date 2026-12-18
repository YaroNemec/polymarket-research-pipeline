"""Command line for the US sports oracles: data, price histories, measurement.

    uv run --frozen python -m pmidas.oracles.deportes_run kalshi    # Kalshi markets and hourly candles
    uv run --frozen python -m pmidas.oracles.deportes_run espn      # ESPN scoreboards, pairing, DraftKings odds
    uv run --frozen python -m pmidas.oracles.deportes_run precios   # Polymarket histories the explorer lacks (~1/s)
    uv run --frozen python -m pmidas.oracles.deportes_run medir     # frames, scoring, diagnostics, reports

Read only: public data, no keys, no orders. Every download is cached and resumable. Output in
Spanish.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
import time
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

import pandas as pd

from pmidas.oracles import deportes_data as D
from pmidas.oracles import deportes_match as M

__all__ = ["LEAGUE_ORDER", "SINCE", "load_scoreboards", "main", "paired_games"]

log = logging.getLogger(__name__)

SINCE = datetime(2025, 10, 25, tzinfo=UTC)
LEAGUE_ORDER = ("nba", "nfl", "mlb", "nhl", "wnba", "cfb", "cbb")  # by Polymarket volume, college last
PAIRS_PATH = D.DEPORTES_DIR / "partidos.parquet"
PRICES_PATH = D.DEPORTES_DIR / "prices.duckdb"


def _today() -> datetime:
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def load_scoreboards(store: D.JsonlCache, leagues: tuple[str, ...] = LEAGUE_ORDER) -> dict[tuple[str, date], list]:
    out = {}
    for key, row in store.rows().items():
        lg, _, day = key.partition("|")
        if lg in leagues:
            out[(lg, datetime.strptime(day, "%Y%m%d").date())] = row["events"]
    return out


def load_kalshi(store: D.JsonlCache, leagues: tuple[str, ...] = LEAGUE_ORDER) -> pd.DataFrame:
    """Kalshi game events of the settled listings in the cache, every page of every series."""
    series_league = {s: code for code, lg in D.LEAGUES.items() for s in lg.kalshi if code in leagues}
    markets: dict[str, list] = defaultdict(list)
    for key, row in store.rows().items():
        parts = key.split("|")
        series = parts[1] if len(parts) > 1 else ""
        if series in series_league and parts[0] in ("settled", "hist"):
            markets[series_league[series]] += row["markets"]
    parts = [M.kalshi_events(list({m["ticker"]: m for m in ms}.values()), lg) for lg, ms in markets.items()]
    return pd.concat(parts, ignore_index=True) if parts else M.kalshi_events([], "")


def paired_games(refresh: bool = False) -> pd.DataFrame:
    """Polymarket games with their ESPN and Kalshi pairings, from the caches."""
    if PAIRS_PATH.exists() and not refresh:
        return pd.read_parquet(PAIRS_PATH)
    games = D.polymarket_games()
    espn = M.espn_frame(load_scoreboards(D.cache("espn_scoreboard")))
    out = M.match_polymarket(games, espn)
    out = M.match_kalshi(out, espn, load_kalshi(D.cache("kalshi_mercados")))
    out.loc[out["espn_id"].notna() & out["k0"].isna() & (out["reason"] == ""), "reason"] = "sin_kalshi"
    out["espn_id"] = out["espn_id"].astype("string")
    out["home0"] = out["home0"].astype("boolean")
    PAIRS_PATH.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(PAIRS_PATH, index=False)
    return out


# --------------------------------------------------------------------------------- commands


def cmd_kalshi(args: argparse.Namespace) -> int:
    mk, cd = D.cache("kalshi_mercados"), D.cache("kalshi_velas")
    until = _today()
    with D.research_client() as http:
        for code in args.ligas:
            for series in D.LEAGUES[code].kalshi:
                markets = D.kalshi_markets(http, series, mk, status="settled", min_close=SINCE, max_close=until)
                by_day: dict[date, list[str]] = defaultdict(list)
                for m in markets:
                    d = M.kalshi_event_date(m.get("event_ticker") or "")
                    if d is not None and d >= SINCE.date():
                        by_day[d].append(m["ticker"])
                print(f"{series}: {len(markets)} mercados en {len(by_day)} días.", flush=True)
                for i, d in enumerate(sorted(by_day), 1):
                    start = datetime(d.year, d.month, d.day, tzinfo=UTC) - timedelta(days=2)
                    D.kalshi_candles(http, by_day[d], start, start + timedelta(days=3, hours=12), cd, final=True)
                    if i % 25 == 0:
                        print(f"  {series}: velas de {i}/{len(by_day)} días", flush=True)
        _kalshi_history(http, args.ligas, mk, cd)
    return 0


def _kalshi_history(http, leagues, mk: D.JsonlCache, cd: D.JsonlCache) -> None:
    """Games settled before Kalshi's historical cutoff: listing, then one market per game (the
    rival's book is its mirror) and only on dates with Polymarket games of the league."""
    games = D.polymarket_games()
    for code in leagues:
        days = set(games.loc[games["league"] == code, "slug_date"])
        markets = [m for s in D.LEAGUES[code].kalshi for m in D.kalshi_markets(http, s, mk, historical=True)]
        ev = M.kalshi_events(markets, code)
        ev = ev[ev["day"].isin(days)]
        ev = ev.assign(_h=ev["event_ticker"].map(_stable_hash)).sort_values("_h")  # a cut run leaves a random sample
        print(f"{code}: {len(markets)} mercados históricos de Kalshi, {len(ev)} partidos en días con Polymarket.",
              flush=True)
        for i, r in enumerate(ev.itertuples(index=False), 1):
            ticker = sorted(t["ticker"] for t in r.teams)[0]
            start = datetime(r.day.year, r.day.month, r.day.day, tzinfo=UTC) - timedelta(days=2)
            D.kalshi_history_candles(http, ticker, start, start + timedelta(days=3, hours=12), cd)
            if i % 250 == 0:
                print(f"  {code}: velas históricas de {i}/{len(ev)} partidos", flush=True)


def cmd_espn(args: argparse.Namespace) -> int:
    games = D.polymarket_games(refresh=args.refrescar)
    games = games[games["league"].isin(args.ligas)]
    sb, od = D.cache("espn_scoreboard"), D.cache("espn_odds")
    with D.research_client() as http:
        for code in args.ligas:
            days = sorted(set(games.loc[games["league"] == code, "slug_date"]))
            for d in days:
                D.scoreboard(http, D.LEAGUES[code], d, sb)
            print(f"{code}: marcadores de {len(days)} días.", flush=True)
        pairs = paired_games(refresh=True)
        miss = pairs[pairs["espn_id"].isna() & pairs["league"].isin(args.ligas)]
        extra = sorted({(r.league, r.slug_date + timedelta(days=k)) for r in miss.itertuples() for k in (-1, 1)})
        for code, d in extra:
            D.scoreboard(http, D.LEAGUES[code], d, sb)
        pairs = paired_games(refresh=True)
        print(M.coverage(pairs).to_string(), flush=True)
        for code in args.ligas:
            # hash order: if the download is cut short, what is there is a random sample of the
            # season (both periods), not its first months
            part = pairs[(pairs["league"] == code) & pairs["espn_id"].notna()]
            part = part.assign(_h=part["espn_id"].map(_stable_hash)).sort_values("_h")
            ids = list(dict.fromkeys(part["espn_id"]))
            final_cut = datetime.now(UTC) - timedelta(days=2)
            for i, (eid, start) in enumerate(zip(part["espn_id"], part["espn_start"]), 1):
                D.espn_odds(http, D.LEAGUES[code], str(eid), od, final=pd.Timestamp(start) < final_cut)
                if i % 250 == 0:
                    print(f"  {code}: cuotas de {i}/{len(part)} partidos", flush=True)
            print(f"{code}: cuotas de {len(ids)} partidos.", flush=True)
    return 0


def cmd_precios(args: argparse.Namespace) -> int:
    from pmidas.oracles.prices import PriceCache

    games = D.polymarket_games()
    todo = games[~games["explorer_prices"].astype(bool) & games["league"].isin(args.ligas)]
    order = {c: i for i, c in enumerate(LEAGUE_ORDER)}
    todo = todo.assign(_o=todo["league"].map(order)).sort_values(["_o", "game_start_time"])
    tokens = list(dict.fromkeys(todo["token_id"]))
    print(f"Historias que faltan: {len(tokens)} (de {len(games)} partidos).", flush=True)
    done = 0
    for i in range(0, len(tokens), args.lote):
        pc = _open_cache(PriceCache)
        try:  # closed between batches, with a pause, so `medir` can read the file meanwhile
            done += pc.fetch(tokens[i:i + args.lote], safety=args.safety)
        finally:
            pc.close()
        print(f"  {min(i + args.lote, len(tokens))}/{len(tokens)} revisadas, {done} bajadas", flush=True)
        time.sleep(4.0)
    return 0


def _stable_hash(x: object) -> str:
    return hashlib.md5(str(x).encode("utf-8")).hexdigest()


def _open_cache(cls, tries: int = 150):
    """A PriceCache on PRICES_PATH, waiting while a reader holds the file (DuckDB on Windows
    lets no writer in meanwhile)."""
    import duckdb

    for _ in range(tries):
        try:
            return cls(PRICES_PATH)
        except duckdb.IOException:
            time.sleep(2.0)
    raise RuntimeError(f"{PRICES_PATH} sigue ocupado")


def cmd_medir(args: argparse.Namespace) -> int:
    from pmidas.oracles.deportes_report import measure

    return measure(args)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="deportes_run", description="Oráculos de deportes de EE. UU. (solo lectura).")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn, help_ in (("kalshi", cmd_kalshi, "mercados y velas horarias de Kalshi"),
                            ("espn", cmd_espn, "marcadores de ESPN, emparejado y cuotas de DraftKings"),
                            ("precios", cmd_precios, "historias de Polymarket que el explorador no tiene"),
                            ("medir", cmd_medir, "marcos, puntaje, diagnósticos e informes")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--ligas", nargs="+", default=list(LEAGUE_ORDER), choices=list(D.LEAGUES))
        s.set_defaults(func=fn)
        if name == "espn":
            s.add_argument("--refrescar", action="store_true", help="vuelve a leer los partidos del almacén")
        if name == "precios":
            s.add_argument("--safety", type=float, default=0.05)
            s.add_argument("--lote", type=int, default=50)
        if name == "medir":
            s.add_argument("--boot", type=int, default=1000)
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not sys.stdout.isatty():
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
