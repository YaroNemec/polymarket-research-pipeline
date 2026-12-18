"""Lens "calibracion": are Polymarket prices right, and where are they wrong in a way a
patient trader (no speed, no market making) can exploit?

Method, in short:
1. Price of the Yes token (outcome 0) known at horizons before the SCHEDULED end (end_time),
   for markets still open then (history.horizon_prices handles every look-ahead trap).
2. Cells: horizon x price bucket (fine at the extremes) x category. Per cell: realized
   frequency vs mean price, with intervals that resample whole events.
3. Trade test: buy the side the discovery period says is underpriced, at a modelled ask
   (price + half-spread on the tick) plus the taker fee, hold to resolution.
4. Time holdout + Benjamini-Hochberg: a cell becomes a card only if its edge survives the
   multiple-testing filter on discovery data (markets closed before the cutoff) and stays
   positive on later decisions it never saw.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from pmidas.explorer.evaluation import evaluate_trades, holdout_masks, parse_horizons, side_returns
from pmidas.explorer.history import horizon_prices
from pmidas.explorer.lenses.base import LensResult, StrategyCard
from pmidas.explorer.stats import benjamini_hochberg, holdout_verdict, one_sided_p, ratio_estimate, tail_aware_estimate

NAME = "calibracion"
QUESTION = "¿Aciertan los precios de Polymarket? ¿Dónde se equivocan de forma sistemática y aprovechable?"

EDGES_CENTS = (0, 2, 5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 98, 100)
FOLD_EDGES_CENTS = (0, 2, 5, 10, 20, 30, 40, 50)

CATEGORY_ES = {
    "sports": "deportes", "esports": "esports", "politics": "política", "geopolitics": "geopolítica",
    "crypto": "cripto", "economics": "economía", "finance": "finanzas", "tech": "tecnología",
    "culture": "cultura", "weather": "clima", "mentions": "menciones", "other": "otras", "todas": "todas",
}

DEFAULTS: dict[str, Any] = {
    "horizons": "1d,3d,7d,30d",
    "max_age_hours": 24.0,
    "cutoff": "2026-07-01",
    "min_volume": 5_000.0,
    "half_spreads": (0.005, 0.01, 0.02),
    "half_spread": 0.01,  # the one used for decisions and verdicts
    "q": 0.10,
    "min_events": 30,
    "n_boot": 1000,
    "capital": 1000.0,
    "max_fraction": 0.05,
    "participation": 0.05,
    "include_recurring": False,
}


def resolve_params(params: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """Defaults overridden by `params` (values may arrive as CLI strings). Unknown keys fail."""
    unknown = set(params) - set(defaults)
    if unknown:
        raise ValueError(f"parámetros desconocidos: {', '.join(sorted(unknown))}; válidos: {', '.join(sorted(defaults))}")
    out = dict(defaults)
    for k, v in params.items():
        d = defaults[k]
        if isinstance(d, bool):
            out[k] = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "si", "sí", "yes")
        elif isinstance(d, int):
            out[k] = int(v)
        elif isinstance(d, float):
            out[k] = float(v)
        elif isinstance(d, tuple):
            items = v.split(",") if isinstance(v, str) else list(v)
            out[k] = tuple(float(x) for x in items)
        else:
            out[k] = v if not isinstance(v, (list, tuple)) else ",".join(map(str, v))
    return out


def cutoff_time(value: Any) -> datetime:
    t = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def bucket_labels(price: np.ndarray, edges_cents: tuple[int, ...] = EDGES_CENTS) -> np.ndarray:
    """"02-05" style labels; the last bucket includes 100."""
    edges = np.asarray(edges_cents, dtype=float) / 100.0
    idx = np.clip(np.searchsorted(edges, np.asarray(price, dtype=float), side="right") - 1, 0, len(edges) - 2)
    names = np.array([f"{edges_cents[i]:02d}-{edges_cents[i + 1]:02d}" for i in range(len(edges) - 1)])
    return names[idx]


def horizon_es(label: str) -> str:
    n, u = label[:-1], label[-1]
    word = {"h": ("hora", "horas"), "d": ("día", "días"), "w": ("semana", "semanas"), "m": ("minuto", "minutos")}[u]
    return f"{n} {word[0] if n in ('1', '1.0') else word[1]}"


def _with_all(df: pd.DataFrame) -> pd.DataFrame:
    """Rows once per category and once more under "todas"."""
    return pd.concat([df, df.assign(category="todas")], ignore_index=True)


def _est_cols(prefix: str, est) -> dict[str, float]:
    return {prefix: est.value, f"{prefix}_ic_bajo": est.ci_low, f"{prefix}_ic_alto": est.ci_high}


def calibration_table(df: pd.DataFrame, n_boot: int) -> pd.DataFrame:
    rows = []
    for (h, b, cat), g in _with_all(df).groupby(["horizon", "bucket", "category"], sort=False):
        ones = np.ones(len(g))
        cl = g["cluster"].to_numpy()
        freq = ratio_estimate(g["payout_yes"].to_numpy(), ones, cl, n_boot=n_boot)
        gap = ratio_estimate((g["payout_yes"] - g["price"]).to_numpy(), ones, cl, n_boot=n_boot)
        rows.append({"horizonte": h, "tramo_centavos": b, "categoria": cat, "mercados": len(g), "eventos": freq.n,
                     "precio_medio": float(g["price"].mean()), **_est_cols("frecuencia", freq),
                     **_est_cols("brecha", gap), "brecha_p": gap.p_value,
                     "ventaja_neta_mejor_lado": float(max(g["ret_si"].mean(), g["ret_no"].mean()))})
    return pd.DataFrame(rows)


def longshot_table(df: pd.DataFrame, n_boot: int) -> pd.DataFrame:
    """Favorite-longshot: fold each market onto its cheaper side and compare price and hits."""
    p = np.minimum(df["price"].to_numpy(), 1 - df["price"].to_numpy())
    pay = np.where(df["price"].to_numpy() <= 0.5, df["payout_yes"].to_numpy(), 1 - df["payout_yes"].to_numpy())
    f = pd.DataFrame({"horizon": df["horizon"], "cluster": df["cluster"], "p": p, "pay": pay,
                      "bucket": bucket_labels(p, FOLD_EDGES_CENTS)})
    rows = []
    for (h, b), g in f.groupby(["horizon", "bucket"], sort=False):
        ones = np.ones(len(g))
        freq = ratio_estimate(g["pay"].to_numpy(), ones, g["cluster"].to_numpy(), n_boot=n_boot)
        rows.append({"horizonte": h, "tramo_lejano_centavos": b, "mercados": len(g), "eventos": freq.n,
                     "precio_medio": float(g["p"].mean()), **_est_cols("frecuencia", freq),
                     "frecuencia_sobre_precio": freq.value / float(g["p"].mean()) if g["p"].mean() > 0 else np.nan})
    return pd.DataFrame(rows).sort_values(["horizonte", "tramo_lejano_centavos"]).reset_index(drop=True)


CAVEATS = (
    "Universo: mercados binarios resueltos, no recurrentes, con volumen final ≥ 5 000 USD y con su historial ya "
    "bajado (la recolección sigue). Los mercados chicos y las series recurrentes no están.",
    "Un precio del historial no es un precio operable: el ask se modela como precio + medio spread (0,5, 1 y 2¢), "
    "redondeado hacia arriba al tick (0,01; 0,001 fuera de 4–96¢), más la comisión taker del mercado (en 2025 no "
    "había comisión). Sin profundidad: no se sabe cuánto se llena a ese precio.",
    "Cada precio se toma como conocido al final de su bucket; antes de julio de 2026 los puntos vienen cada 12 h, "
    "así que el precio usado puede tener casi un día.",
    "Las decisiones se anclan en la fecha de fin PROGRAMADA y solo cuentan mercados todavía abiertos; los que "
    "cerraron antes porque el hecho ocurrió no aparecen a esos horizontes (y eso es correcto).",
    "Intervalos de confianza al 95 % remuestreando eventos enteros (un evento y su conjunto negRisk cuentan una vez).",
    "El resultado 0 es «Sí» en casi todo, pero en deportes suele ser un equipo.",
)


def card_caveats(P: dict) -> tuple[str, ...]:
    return (
        f"Cifras de la ficha: período de confirmación (decisiones desde {P['cutoff']}, que el descubrimiento no vio), "
        f"con {P['half_spread'] * 100:g}¢ de medio spread y la comisión taker de cada mercado.",
        f"Capacidad aproximada: {P['participation']:.0%} del volumen diario medio de cada mercado (volumen final / "
        "días de vida), por día del período.",
        "El capital queda inmovilizado hasta el cierre; el cobro puede tardar más (resolución de UMA o disputa).",
        f"Cartera simulada: {P['capital']:,.0f} USD, hasta {P['max_fraction']:.0%} por evento, en orden cronológico.",
    )


def _card(key: tuple, side: str, P: dict, ev: dict, disc, sens: dict, mean_price: float, verdict: str) -> StrategyCard:
    h, b, cat = key
    lo, hi = b.split("-")
    side_es = "SÍ" if side == "si" else "NO"
    hs = P["half_spread"] * 100
    title = f"Comprar {side_es} cuando el Sí cotiza {int(lo)}–{int(hi)}¢ a {horizon_es(h)} del final ({CATEGORY_ES.get(cat, cat)})"
    scope = "de cualquier categoría" if cat == "todas" else f"de la categoría {CATEGORY_ES.get(cat, cat)}"
    desc = (f"{horizon_es(h).capitalize()} antes de la fecha de fin programada de un mercado binario no recurrente "
            f"{scope} que siga abierto, si el último precio conocido del primer resultado («Sí») está entre "
            f"{int(lo)} y {int(hi)}¢ (conocido hace ≤ {P['max_age_hours']:g} h), comprar {side_es} como taker al ask "
            f"(precio + {hs:g}¢ de medio spread, redondeado al tick) pagando la comisión del mercado, y mantener hasta "
            f"la resolución. Precio medio del Sí en la confirmación: {mean_price * 100:.1f}¢.")
    port = ev["portfolio"]
    worst = ev["worst_trades"][0] if ev["worst_trades"] else None
    worst_txt = (f"Peor operación: {worst['retorno']:+.0%} de lo apostado («{worst['pregunta'][:80]}», {worst['cierre']}). "
                 if worst else "Sin operaciones perdedoras. ")
    worst_txt += f"Peor mes: {ev['worst_month_return']:+.1%} por dólar ({ev['worst_month']})."
    details = {
        "horizonte": h, "tramo_centavos": b, "categoria": cat, "lado": side,
        "descubrimiento": {"ventaja": disc.value, "ic_bajo": disc.ci_low, "ic_alto": disc.ci_high,
                           "eventos": disc.n, "p": disc.p_value, "sobrevive_bh": True, "q": P["q"]},
        "sensibilidad_medio_spread": sens,
        "acierto": ev["hit_rate"].value, "tasa_perdidas": ev["loss_rate"], "perdida_media": ev["mean_loss"],
        "dias_bloqueo_p90": ev["hold_days_p90"], "cartera": port, "peores": ev["worst_trades"],
        "corte": str(P["cutoff"]),
    }
    return StrategyCard(
        lens=NAME, name=f"{NAME}.h{h}.p{b.replace('-', '_')}.{cat}.{side}", title=title, description=desc,
        edge_per_dollar=ev["edge"], events=ev["events"], trades=ev["trades"],
        hold_days_median=ev["hold_days_median"], annualized_return=ev["annualized"], worst_case=worst_txt,
        max_drawdown=port.get("max_drawdown"), capacity_usd_per_day=ev["capacity_usd_per_day"],
        speed_dependence="ninguna", period=ev["period"], verdict=verdict,  # type: ignore[arg-type]
        caveats=card_caveats(P),
        details=details,
    )


def scan(df: pd.DataFrame, P: dict) -> tuple[pd.DataFrame, list[StrategyCard]]:
    """Test every cell on discovery data, correct with BH, confirm survivors out of sample."""
    cutoff = cutoff_time(P["cutoff"])
    all_rows = _with_all(df)
    disc_mask, oos_mask = holdout_masks(all_rows, cutoff)
    tested: list[dict] = []
    for key, g in all_rows[disc_mask].groupby(["horizon", "bucket", "category"], sort=False):
        if g["cluster"].nunique() < P["min_events"]:
            continue
        side = "si" if (g["payout_yes"] - g["price"]).mean() > 0 else "no"
        est = tail_aware_estimate(g[f"ret_{side}"].to_numpy(), g["cluster"].to_numpy(), n_boot=P["n_boot"])
        tested.append({"key": key, "side": side, "disc": est})
    keep = benjamini_hochberg([one_sided_p(c["disc"]) for c in tested], q=P["q"]) if tested else np.zeros(0, bool)
    oos_groups = {k: g for k, g in all_rows[oos_mask].groupby(["horizon", "bucket", "category"], sort=False)}
    rows, cards = [], []
    for c, bh in zip(tested, keep):
        survived = bool(bh and c["disc"].value > 0)
        h, b, cat = c["key"]
        row = {"horizonte": h, "tramo_centavos": b, "categoria": cat, "lado": c["side"],
               "eventos_desc": c["disc"].n, **_est_cols("ventaja_desc", c["disc"]), "p_desc": one_sided_p(c["disc"]),
               "sobrevive_bh": survived, "eventos_conf": 0, "ventaja_conf": np.nan, "ventaja_conf_ic_bajo": np.nan,
               "ventaja_conf_ic_alto": np.nan, "veredicto": ""}
        g = oos_groups.get(c["key"])
        if not survived and g is not None and g["cluster"].nunique() >= 2:  # shown, never a card
            e = tail_aware_estimate(g[f"ret_{c['side']}"].to_numpy(), g["cluster"].to_numpy(), n_boot=P["n_boot"])
            row.update({"eventos_conf": e.n, **_est_cols("ventaja_conf", e), "veredicto": "sin filtro"})
        if survived and g is not None and g["cluster"].nunique() >= 2:
            g = g.assign(price_side=g["price"] if c["side"] == "si" else 1 - g["price"],
                         payout_side=g["payout_yes"] if c["side"] == "si" else 1 - g["payout_yes"])
            ev = evaluate_trades(g, g[f"ret_{c['side']}"].to_numpy(), n_boot=P["n_boot"], capital=P["capital"],
                                 max_fraction=P["max_fraction"], participation=P["participation"])
            sens = {}
            for hs in P["half_spreads"]:
                r = side_returns(g["price_side"].to_numpy(), g["payout_side"].to_numpy(), hs,
                                 g["taker_rate"].to_numpy(), g["fee_exponent"].to_numpy())
                e = tail_aware_estimate(r, g["cluster"].to_numpy(), n_boot=P["n_boot"])
                sens[f"{hs * 100:g}c"] = {"ventaja": e.value, "ic_bajo": e.ci_low, "ic_alto": e.ci_high}
            verdict = holdout_verdict(ev["edge"], True)
            row.update({"eventos_conf": ev["events"], **_est_cols("ventaja_conf", ev["edge"]), "veredicto": verdict})
            if verdict in ("prometedora", "dudosa"):
                cards.append(_card(c["key"], c["side"], P, ev, c["disc"], sens, float(g["price"].mean()), verdict))
        rows.append(row)
    return pd.DataFrame(rows), cards


class CalibrationLens:
    name = NAME
    question = QUESTION

    def run(self, store, **params: Any) -> LensResult:
        P = resolve_params(params, DEFAULTS)
        hz = parse_horizons(P["horizons"])
        raw = horizon_prices(store, hz, max_age=timedelta(hours=P["max_age_hours"]), min_volume=P["min_volume"],
                             include_recurring=P["include_recurring"])
        coverage = {"mercados_universo": int(raw["condition_id"].nunique()) if len(raw) else 0,
                    "filas_con_precio": int(raw["price"].notna().sum()) if len(raw) else 0,
                    "filas_sin_precio_fresco": int(raw["price"].isna().sum()) if len(raw) else 0}
        df = raw[raw["price"].notna()].copy()
        if df.empty:
            return LensResult(NAME, QUESTION, "Todavía no hay precios suficientes en el almacén para medir la "
                              "calibración.", tables={"cobertura": [coverage]}, caveats=CAVEATS)
        df["bucket"] = bucket_labels(df["price"].to_numpy())
        price, pay = df["price"].to_numpy(), df["payout_yes"].to_numpy()
        rate, expo = df["taker_rate"].to_numpy(), df["fee_exponent"].to_numpy()
        df["ret_si"] = side_returns(price, pay, P["half_spread"], rate, expo)
        df["ret_no"] = side_returns(1 - price, 1 - pay, P["half_spread"], rate, expo)
        calib = calibration_table(df, P["n_boot"])
        longshot = longshot_table(df, P["n_boot"])
        cells, cards = scan(df, P)
        coverage.update({"mercados_con_precio": int(df["condition_id"].nunique()),
                         "eventos_con_precio": int(df["cluster"].nunique()),
                         "fin_programado_desde": df["end_time"].min().date().isoformat(),
                         "fin_programado_hasta": df["end_time"].max().date().isoformat()})
        answer = _answer(df, calib, longshot, cells, cards, P, coverage)
        return LensResult(NAME, QUESTION, answer, cards=tuple(sorted(cards, key=lambda c: -c.edge_per_dollar.ci_low)),
                          tables={"cobertura": [coverage], "calibracion": calib, "favorito_lejano": longshot,
                                  "celdas_probadas": cells}, caveats=CAVEATS)


def _answer(df, calib, longshot, cells, cards, P, coverage) -> str:
    parts = [f"Con {coverage['mercados_con_precio']:,} mercados ({coverage['eventos_con_precio']:,} eventos "
             f"independientes, fin programado entre {coverage['fin_programado_desde']} y "
             f"{coverage['fin_programado_hasta']}) con precio conocido antes del final."]
    allc = calib[calib["categoria"] == "todas"]
    for h in ("7d", *[x for x in allc["horizonte"].unique() if x != "7d"]):
        sub = allc[allc["horizonte"] == h]
        if sub.empty:
            continue
        err = float(np.average(np.abs(sub["brecha"]), weights=sub["mercados"]))
        parts.append(f"A {horizon_es(h)} del final, la diferencia media entre precio y frecuencia real es "
                     f"{err * 100:.1f} puntos.")
        break
    for h in [x for x in ("1d", "7d") if x in set(longshot["horizonte"])][:2]:
        sub = longshot[longshot["horizonte"] == h].set_index("tramo_lejano_centavos")
        bits = [f"{int(b[:2])}–{int(b[3:])}¢ gana {sub.loc[b, 'frecuencia'] * 100:.1f} % "
                f"(paga {sub.loc[b, 'precio_medio'] * 100:.1f} %)" for b in ("02-05", "05-10", "10-20", "20-30")
                if b in sub.index]
        if bits:
            parts.append(f"Favorito–lejano a {horizon_es(h)}: el lado barato de {', '.join(bits)}.")
    n_tested = len(cells)
    n_bh = int(cells["sobrevive_bh"].sum()) if n_tested else 0
    prom = sum(c.verdict == "prometedora" for c in cards)
    dud = sum(c.verdict == "dudosa" for c in cards)
    parts.append(f"Se probaron {n_tested} celdas (horizonte × tramo × categoría con ≥ {P['min_events']} eventos en "
                 f"el descubrimiento, antes de {P['cutoff']}); {n_bh} sobreviven a Benjamini-Hochberg (q = "
                 f"{P['q']:g}) con {P['half_spread'] * 100:g}¢ de medio spread y comisión.")
    pos = cells[(cells["ventaja_desc"] > 0) & cells["ventaja_conf"].notna()] if n_tested else cells
    if len(pos):
        held = int((pos["ventaja_conf"] > 0).sum())
        parts.append(f"De las {len(pos)} celdas con ventaja neta positiva en el descubrimiento y datos posteriores, "
                     f"{held} siguen positivas fuera de muestra (sin filtro de pruebas múltiples: solo orientativo).")
    if prom or dud:
        best = max(cards, key=lambda c: c.edge_per_dollar.ci_low)
        parts.append(f"Fuera de muestra: {prom} prometedoras y {dud} dudosas. La mejor: «{best.title}», "
                     f"{best.edge_per_dollar.value:+.1%} por dólar (IC 95 % {best.edge_per_dollar.ci_low:+.1%} a "
                     f"{best.edge_per_dollar.ci_high:+.1%}, {best.events} eventos).")
    else:
        parts.append("Con los datos de hoy ninguna celda queda con ventaja neta confirmada fuera de muestra: con "
                     "estos costos, la calibración no deja (todavía) una regla simple aprovechable.")
    return " ".join(parts)


LENS = CalibrationLens()
