"""Command line for the post-count oracle: data, price histories, rules check and backtest.

    uv run --frozen python -m pmidas.oracles.posts_run datos      # universe, posts, trackings, Gamma rules
    uv run --frozen python -m pmidas.oracles.posts_run precios    # Polymarket histories (slow, resumable)
    uv run --frozen python -m pmidas.oracles.posts_run reglas     # windows and counts vs. resolutions
    uv run --frozen python -m pmidas.oracles.posts_run backtest   # model choice, frame, scoring, reports

Read only: public data, no keys, no orders. Output in Spanish.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from pmidas.fsutil import write_json_atomic
from pmidas.oracles import posts_data as D
from pmidas.oracles.politica_data import Fetcher

__all__ = ["load_all_posts", "main", "price_targets", "rules_check"]

log = logging.getLogger(__name__)

PRICES_PATH = D.CACHE_DIR / "prices.duckdb"
PRIORITY = {"elonmusk": 0, "realDonaldTrump": 1}  # then every other tracked account


def load_all_posts(f: Fetcher, users: list[str] | None = None) -> dict[str, pd.DataFrame]:
    """Full post history of every tracked account (cached after the first call)."""
    out = {}
    for handle in users or list(D.USERS):
        try:
            out[handle] = D.load_posts(f, handle)
        except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
            log.warning("Sin publicaciones de %s: %s", handle, exc)
    return out


def measurable(mk: pd.DataFrame, f: Fetcher) -> pd.DataFrame:
    """Markets whose window the tracker followed live (D.covered)."""
    return mk[D.covered(mk, D.live_since(D.users(f, max_age_hours=None)))].copy()


def cmd_datos(args: argparse.Namespace) -> int:
    mk, pts = D.load_universe(refresh=args.refrescar)
    with Fetcher(D.CACHE_DIR) as f:
        posts = load_all_posts(f)
        D.trackings(f)
        D.users(f)
        for u, p in posts.items():
            print(f"{u}: {len(p):,} publicaciones, {p['created_at'].min():%Y-%m-%d} a {p['created_at'].max():%Y-%m-%d}")
        cov = measurable(mk, f)
        print(f"Mercados de conteo: {len(mk):,} ({mk['window_id'].nunique()} ventanas); con la fuente cubriendo la "
              f"ventana: {len(cov):,} ({cov['window_id'].nunique()} ventanas).")
        if args.reglas:
            slugs = cov.sort_values("end_time")["event_slug"].dropna().unique().tolist()
            for i, slug in enumerate(slugs, 1):
                try:
                    D.gamma_event(f, slug)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Gamma %s: %s", slug, exc)
                if i % 100 == 0:
                    print(f"Reglas de Gamma: {i}/{len(slugs)}", flush=True)
    return 0


def _order(event: object) -> str:
    return hashlib.md5(f"posts{event}".encode("utf-8")).hexdigest()


def price_targets(mk: pd.DataFrame, have: set[str]) -> list[str]:
    """Yes tokens the explorer lacks, Elon and Trump first, then event by event in a hash order
    (so a partial download is a random subset of windows, never chosen by outcome)."""
    todo = mk[~mk["token_id"].astype(str).isin(have)].copy()
    todo["_p"] = todo["user"].map(PRIORITY).fillna(9)
    todo["_o"] = todo["window_id"].map(_order)
    return todo.sort_values(["_p", "_o", "condition_id"])["token_id"].astype(str).tolist()


def cmd_precios(args: argparse.Namespace) -> int:
    from pmidas.oracles.prices import PriceCache

    mk, pts = D.load_universe()
    with Fetcher(D.CACHE_DIR) as f:
        cov = measurable(mk, f)
    have = set(pts.loc[pts["bucket_seconds"] > 0, "token_id"].astype(str))
    tokens = price_targets(cov, have)
    print(f"Historias a revisar: {len(tokens):,} (las ya bajadas se saltan).", flush=True)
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


def rules_check(mk: pd.DataFrame, posts: dict[str, pd.DataFrame], f: Fetcher | None = None) -> dict[str, Any]:
    """Windows and counts against what Polymarket resolved.

    - window: the parsed window vs. the rules text (Gamma, where cached) and the scheduled end;
    - count: posts created in the window, as the API holds them today, vs. the winning range
      (and the count known at the window's end, importedAt <= end, for the late imports);
    - tiling of each event's ranges and of each window's union of events."""
    out: dict[str, Any] = {}
    rows = []
    for wid, g in mk.groupby("window_id", sort=False):
        u, ws, we = g["user"].iloc[0], g["window_start"].iloc[0], g["window_end"].iloc[0]
        p = posts.get(u)
        if p is None or p.empty:
            continue
        c = p["created_at"]
        inwin = (c >= ws) & (c < we)
        final = int(inwin.sum())
        at_end = int((inwin & (p["imported_at"] <= we)).sum())
        win = g[g["payout_yes"] >= 0.999]
        lo, hi = (int(win["low"].iloc[0]), int(win["high"].iloc[0])) if len(win) == 1 else (None, None)
        rows.append({"window_id": wid, "user": u, "kind": g["window_kind"].iloc[0], "end": we, "final": final,
                     "at_end": at_end, "late": final - at_end, "win_low": lo, "win_high": hi,
                     "winners": int(len(win)), "reposts": int((inwin & (p["kind"] == "repost")).sum()),
                     "replies": int((inwin & (p["kind"] == "reply")).sum()),
                     "match": bool(lo is not None and lo <= final <= hi),
                     "off_by": (0 if lo is None or lo <= final <= hi else (final - hi if final > hi else final - lo))})
    w = pd.DataFrame(rows)
    out["ventanas"] = w
    legs = []
    if f is not None:
        chk = []
        for slug, g in mk.groupby("event_slug"):
            if not f.has(f"gamma/{slug}.json"):
                continue
            ev = D.gamma_event(f, str(slug)) or {}
            desc = ev.get("description") or next((m.get("description") for m in ev.get("markets") or []), "")
            for m in ev.get("markets") or []:
                spec = D.parse_question(str(m.get("question") or ""), m.get("endDate"))
                legs.append({"event_slug": slug, "question": m.get("question"), "parsed": spec is not None,
                             "low": spec["low"] if spec else None, "high": spec["high"] if spec else None})
            got = D.window_from_rules(desc or "")
            if got is None:
                chk.append({"event_slug": slug, "status": "sin ventana en las reglas"})
                continue
            ok = (abs((got[0] - g["window_start"].iloc[0]).total_seconds()) < 120
                  and abs((got[1] - g["window_end"].iloc[0]).total_seconds()) < 120)
            chk.append({"event_slug": slug, "status": "igual" if ok else f"distinta: {got[0]} a {got[1]}",
                        "replies_rule": "Replies will NOT count" in (desc or ""),
                        "deleted_rule": "Deleted posts will count" in (desc or "")})
        out["reglas"] = pd.DataFrame(chk)
    lg = pd.DataFrame(legs)
    out["patas_gamma"] = lg
    if len(lg):
        out["tiling_gamma"] = D.tiling_report(lg[lg["parsed"]].astype({"low": int, "high": int}), "event_slug")
    out["tiling_eventos"] = D.tiling_report(mk, "event_slug")
    out["tiling_ventanas"] = D.tiling_report(mk, "window_id")
    return out


def cmd_reglas(args: argparse.Namespace) -> int:
    mk, _ = D.load_universe()
    with Fetcher(D.CACHE_DIR, offline=True) as f:
        posts = load_all_posts(f)
        cov = measurable(mk, f)
        res = rules_check(cov, posts, f)
    w = res["ventanas"]
    print("Conteo de la API (createdAt en la ventana) contra el rango ganador:")
    print(w.groupby("user").agg(ventanas=("match", "size"), coinciden=("match", "sum"),
                                tardias=("late", "sum"), reposts=("reposts", "sum"), respuestas=("replies", "sum"))
          .to_string())
    bad = w[~w["match"]]
    if len(bad):
        print("No coinciden:")
        print(bad[["window_id", "final", "at_end", "win_low", "win_high", "winners", "off_by"]].to_string(index=False))
    if "reglas" in res and len(res["reglas"]):
        print("Ventana de las reglas (Gamma) contra la del texto de la pregunta:")
        print(res["reglas"]["status"].value_counts().to_string())
    lg = res.get("patas_gamma")
    if lg is not None and len(lg):
        print(f"Patas en Gamma: {len(lg)}; sin leer: {int((~lg['parsed']).sum())} "
              f"{lg.loc[~lg['parsed'], 'question'].head(5).tolist()}")
    for key in ("tiling_gamma", "tiling_eventos", "tiling_ventanas"):
        if key not in res:
            continue
        t = res[key]
        print(f"{key}: {int(t['ok'].sum())}/{len(t)} cubren 0..infinito sin huecos ni solapes.")
        print(t[~t["ok"]].head(15).to_string(index=False))
    gaps = cov.groupby("window_id")["end_gap_h"].agg(["min", "max"])
    print(f"Fin programado menos fin de la ventana (horas): {gaps['min'].min():+.2f} a {gaps['max'].max():+.2f}")
    D.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    w.to_csv(D.CACHE_DIR / "reglas_ventanas.csv", index=False, encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    p = argparse.ArgumentParser(prog="posts_run", description="Oráculo de conteo de publicaciones (XTracker).")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("datos", help="universo, publicaciones, ventanas activas y reglas de Gamma")
    s.add_argument("--refrescar", action="store_true", help="releer el universo de la copia del explorador")
    s.add_argument("--reglas", action="store_true", help="bajar también las reglas de cada evento (Gamma)")
    s.set_defaults(fn=cmd_datos)
    s = sub.add_parser("precios", help="historias de precio que el explorador no tiene (lento, reanudable)")
    s.add_argument("--lote", type=int, default=50)
    s.add_argument("--safety", type=float, default=0.05)
    s.add_argument("--pausa", type=float, default=0.5)
    s.set_defaults(fn=cmd_precios)
    s = sub.add_parser("reglas", help="ventanas y conteos contra las resoluciones")
    s.set_defaults(fn=cmd_reglas)
    s = sub.add_parser("backtest", help="elegir el modelo, armar el marco, puntuar y escribir reportes")
    s.add_argument("--sin-precios-propios", action="store_true", help="solo historias del explorador")
    s.set_defaults(fn=lambda a: _backtest(a))
    args = p.parse_args(argv)
    return int(args.fn(args) or 0)


def _backtest(args: argparse.Namespace) -> int:
    from pmidas.oracles import posts_report

    return posts_report.run(own_prices=not args.sin_precios_propios)


if __name__ == "__main__":
    sys.exit(main())
