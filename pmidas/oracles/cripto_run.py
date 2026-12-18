"""Command line for the crypto oracle: data, price histories, fit, backtest and report.

    uv run --frozen python -m pmidas.oracles.cripto_run datos      # market list, candles, DVOL
    uv run --frozen python -m pmidas.oracles.cripto_run precios    # Polymarket histories (slow)
    uv run --frozen python -m pmidas.oracles.cripto_run reglas     # Gamma rules vs the parser
    uv run --frozen python -m pmidas.oracles.cripto_run verdad     # outcomes rebuilt from Binance
    uv run --frozen python -m pmidas.oracles.cripto_run ajustar    # fit (k, nu) before the cutoff
    uv run --frozen python -m pmidas.oracles.cripto_run backtest   # frame, scoring, reports

Read only: public market data, no keys, no orders. Output in Spanish.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import time
from datetime import UTC, datetime

import numpy as np
import pandas as pd

from pmidas.oracles import cripto_data as D

__all__ = ["main", "price_targets"]

log = logging.getLogger(__name__)

CUTOFF = datetime(2026, 7, 1, tzinfo=UTC)
# Share of the events whose histories the explorer lacks that we download ourselves, per
# family: the Data API budget (RESEARCH_SAFETY, about one request a second) allows ~10k tokens
# in three hours. Events are picked by a hash of their id, never by outcome or price.
FETCH_SHARE = {"above": 0.5, "range": 0.5, "touch": 1.0}


def _share_ok(event_id: object, share: float) -> bool:
    h = int(hashlib.md5(str(event_id).encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return h < share


def price_targets(markets: pd.DataFrame, have: set[str], share: dict[str, float] = FETCH_SHARE) -> pd.DataFrame:
    """Markets whose Yes history must be fetched: not in the explorer, in a sampled event.
    Ordered event by event in a hash order, so a partial download is a random subset of events."""
    todo = markets[~markets["token_id"].astype(str).isin(have)].copy()
    todo["_fam"] = todo["kind"].map({"above": "above", "below": "range", "range": "range"}).fillna("touch").to_numpy()
    keep = np.array([_share_ok(e, share.get(f, 1.0)) for e, f in zip(todo["event_id"], todo["_fam"])], dtype=bool)
    todo = todo.loc[keep].copy()
    todo["_order"] = [hashlib.md5(f"o{e}".encode("utf-8")).hexdigest() for e in todo["event_id"]]
    return todo.sort_values(["_order", "condition_id"]).drop(columns=["_fam", "_order"]).reset_index(drop=True)


def cmd_datos(args: argparse.Namespace) -> None:
    mk, pts = D.load_universe(refresh=args.refrescar)
    start, end = D.history_span(mk)
    start = min(start, datetime(2024, 1, 1, tzinfo=UTC))  # the fit uses history before the markets
    D.ensure_all(D.coins_needed(mk), start, datetime.now(UTC))
    print(f"Mercados cripto: {len(mk):,}; puntos de precio del explorador: {len(pts):,}.")
    print(mk.groupby(["kind", "window"]).size().rename("mercados").to_string())


def cmd_precios(args: argparse.Namespace) -> None:
    from pmidas.oracles.prices import PriceCache

    mk, pts = D.load_universe()
    have = set(pts.loc[pts["bucket_seconds"] > 0, "token_id"].astype(str))
    todo = price_targets(mk, have)
    deadline = time.monotonic() + args.horas * 3600.0
    with PriceCache(D.CACHE_DIR / "prices.duckdb") as cache:
        missing = set(cache.missing(todo["token_id"].astype(str)))
        queue = [t for t in todo["token_id"].astype(str) if t in missing]
        print(f"Historias a descargar: {len(queue):,} de {len(todo):,} elegidas (tope {args.horas:g} h).")
        done = 0
        for i in range(0, len(queue), 50):
            if time.monotonic() > deadline:
                print("Se acabó el tiempo asignado; lo que falta queda para otra corrida.")
                break
            done += cache.fetch(queue[i:i + 50], log_every=1000)
            if (i // 50) % 20 == 0:
                log.info("Historias descargadas: %d/%d", done, len(queue))
        print(f"Descargadas {done:,} historias.")


def check_rules(markets: pd.DataFrame, per_series: int = 1) -> pd.DataFrame:
    """Gamma rules of the newest `per_series` events of each series against the parsed specs:
    the pair must be the coin's, and the field Close (fixed time), High (reach), Low (dip) or
    "High/Low" (one text for a reach-and-dip set)."""
    from pmidas.oracles.cripto_specs import COINS, parse_question, rule_terms

    picks = (markets.sort_values("end_time").groupby(markets["series_slug"].fillna("-"), group_keys=False)
             .apply(lambda g: g.drop_duplicates("event_slug").tail(per_series)))
    rows = []
    with D.research_client() as http:
        for _, m in picks.iterrows():
            body = D.fetch_event(str(m["event_slug"]), http=http)
            for ev in body:
                for gm in (ev.get("markets") or [])[:3]:
                    spec = parse_question(gm.get("question", ""))
                    if spec is None:
                        continue
                    terms = rule_terms(gm.get("description") or ev.get("description") or "")
                    want = ("Close" if spec.window == "instant" else
                            "Low" if spec.kind == "touch_down" else "High" if spec.verb != "hit" else terms["field"])
                    if spec.window != "instant" and terms["field"] == "High/Low":
                        want = "High/Low"
                    ok = (terms["binance"] and terms["pair"] == COINS[spec.coin].symbol and terms["field"] == want
                          and (terms["noon_et"] or spec.window != "instant")
                          and (terms["since_creation"] if spec.window == "since_creation"
                               else spec.window != "instant" or not terms["since_creation"]))
                    rows.append({"evento": m["event_slug"], "pregunta": gm.get("question"), "tipo": spec.kind,
                                 "ventana": spec.window, "par": terms["pair"], "campo": terms["field"], "ok": bool(ok)})
    return pd.DataFrame(rows)


def cmd_reglas(args: argparse.Namespace) -> None:
    mk, _ = D.load_universe()
    res = check_rules(mk, per_series=args.por_serie)
    with pd.option_context("display.width", 200, "display.max_colwidth", 60):
        print(res.to_string(index=False))
    print(f"Reglas coherentes con el analizador: {int(res['ok'].sum())} de {len(res)}.")


def truth_check(markets: pd.DataFrame) -> pd.DataFrame:
    """Each market's outcome rebuilt from Binance hourly candles, next to what it paid.

    Fixed-time kinds: the price at noon ET is the open of the hourly candle starting then (the
    rules use the close of the 1-minute candle starting at noon, one minute later), strictly
    above the strike, ranges [lo, hi). Touch kinds: hourly highs and lows over the window are
    the 1-minute extremes, except the first hour of a window that opens at a market's creation,
    which is only partly inside. `cerca`: the price or extreme within 0.2 % of the strike, where
    one minute can flip it, or an outcome that depends on that partial first hour."""
    out = []
    for code, g in markets.groupby("coin", sort=False):
        kl = D.klines(str(code))
        if kl.empty:
            continue
        opens = kl["open_time"].to_numpy(dtype="datetime64[ns]")
        o, hi, lo, c = (kl[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))

        def idx(ts: pd.Series) -> np.ndarray:
            return np.searchsorted(opens, ts.dt.tz_convert(None).to_numpy(dtype="datetime64[ns]"), side="left")

        a, b = idx(g["window_start"].dt.floor("h")), idx(g["end_time"])
        for (_, m), i, j in zip(g.iterrows(), a, b):
            kind, strike = m["kind"], (m["hi"] if m["kind"] == "below" else m["lo"])
            if m["window"] == "instant":
                if i >= len(opens) or opens[i] != m["end_time"].tz_convert(None).to_datetime64():
                    continue
                x = o[i]
                yes = (x > m["lo"] if kind == "above" else x < m["hi"] if kind == "below"
                       else m["lo"] <= x < m["hi"])
                near = min(abs(np.log(x / v)) for v in (m["lo"], m["hi"]) if np.isfinite(v)) < 0.002
            else:
                if j <= i or j > len(opens):
                    continue
                if m["verb"] == "hit" and i > 0 and m["lo"] < c[i - 1]:
                    kind = "touch_down"
                partial = m["window_start"] != m["window_start"].floor("h")
                k0 = i + 1 if partial else i
                if j <= k0:
                    continue
                x = hi[k0:j].max() if kind == "touch_up" else lo[k0:j].min()
                yes = x >= strike if kind == "touch_up" else x <= strike
                first = (hi[i] >= strike if kind == "touch_up" else lo[i] <= strike) if partial else yes
                near = abs(np.log(x / strike)) < 0.002 or (first and not yes)
            out.append({"condition_id": m["condition_id"], "pregunta": m["question"], "tipo": kind,
                        "ventana": m["window"], "pago": m["payout_yes"], "reconstruido": float(yes), "cerca": bool(near)})
    return pd.DataFrame(out)


def cmd_verdad(args: argparse.Namespace) -> None:
    mk, _ = D.load_universe()
    res = truth_check(mk[mk["payout_yes"].isin([0.0, 1.0])])
    res["acuerdo"] = res["pago"] == res["reconstruido"]
    tab = res.groupby(["ventana"]).agg(mercados=("acuerdo", "size"), acuerdo=("acuerdo", "mean"),
                                       desacuerdos=("acuerdo", lambda s: int((~s).sum())))
    far = res[~res["acuerdo"] & ~res["cerca"]]
    print(tab.to_string())
    print(f"Acuerdo total: {res['acuerdo'].mean():.2%} de {len(res):,}; desacuerdos lejos del umbral: {len(far)}.")
    if len(far):
        with pd.option_context("display.width", 200, "display.max_colwidth", 70):
            print(far.head(args.mostrar).to_string(index=False))


def cmd_ajustar(args: argparse.Namespace) -> None:
    from pmidas.oracles import cripto

    params = cripto.fit_and_save(CUTOFF)
    print(f"Ajuste con velas de Binance hasta {params.fitted_until} (k = escala, nu = cola):")
    for src, stats in params.table.items():
        for st, kv in stats.items():
            cells = "  ".join(f"{h:g}h k={k:.3f} nu={nu:.2f}" for h, (k, nu) in zip(params.horizons_h, kv))
            print(f"  {src:>4} {st:>5}: {cells}")


def cmd_backtest(args: argparse.Namespace) -> None:
    from pmidas.oracles import cripto_report

    cripto_report.run(sample=args.muestra)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="cripto_run", description="Oráculo cripto: datos, ajuste y backtest.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("datos", help="Lista de mercados (copia del explorador), velas de Binance y DVOL.")
    p.add_argument("--refrescar", action="store_true", help="Volver a leer la copia del explorador.")
    p = sub.add_parser("precios", help="Historias de precio que el explorador no tiene (lento, ~1 por segundo).")
    p.add_argument("--horas", type=float, default=3.0, help="Tope de tiempo de descarga (horas).")
    p = sub.add_parser("reglas", help="Comparar las reglas de Gamma de algunos eventos con el analizador.")
    p.add_argument("--por-serie", type=int, default=1, help="Eventos por serie.")
    p = sub.add_parser("verdad", help="Reconstruir el resultado de cada mercado con Binance y compararlo.")
    p.add_argument("--mostrar", type=int, default=20, help="Desacuerdos lejos del umbral a mostrar.")
    sub.add_parser("ajustar", help="Ajustar el perfil semanal y (k, nu) con Binance antes del corte.")
    p = sub.add_parser("backtest", help="Marco del backtest, puntuación y reportes.")
    p.add_argument("--muestra", type=int, default=0, help="Solo N mercados al azar (0 = todos).")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    {"datos": cmd_datos, "precios": cmd_precios, "reglas": cmd_reglas, "verdad": cmd_verdad,
     "ajustar": cmd_ajustar, "backtest": cmd_backtest}[args.cmd](args)


if __name__ == "__main__":
    main()
