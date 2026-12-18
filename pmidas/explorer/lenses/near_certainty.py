"""Lens "casi_seguros": does buying the near-certain side (90-99c) shortly before the end pay
after costs, and what does the tail cost?

Variants: threshold x horizon before the SCHEDULED end x category. At decision time t the
side (Yes, or No = 1 - Yes) priced at or above the threshold is bought at a modelled ask
(price + half-spread on the tick, capped at 99.9c) plus the taker fee, and held to
resolution (50/50 resolutions pay 0.50). The same discovery/confirmation holdout and
Benjamini-Hochberg filter as the calibration lens decide the verdicts.

Two extras: the demo leaf's rule replayed on history (what its parameters would need to be),
and a time-decay variant: "Will X happen by <date>?" markets, where buying No late bets that
the clock runs out.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any, Callable, Iterator

import numpy as np
import pandas as pd

from pmidas.explorer.evaluation import buy_cost, evaluate_trades, holdout_masks, parse_horizons, side_returns
from pmidas.explorer.history import horizon_prices
from pmidas.explorer.lenses.base import LensResult, StrategyCard
from pmidas.explorer.lenses.calibration import CATEGORY_ES, CAVEATS as CALIB_CAVEATS, bucket_labels, card_caveats
from pmidas.explorer.lenses.calibration import cutoff_time, horizon_es, resolve_params
from pmidas.explorer.stats import annualize, benjamini_hochberg, holdout_verdict, one_sided_p, tail_aware_estimate, wilson

NAME = "casi_seguros"
QUESTION = "¿Comprar lo casi seguro (90–99¢) poco antes del final deja ganancia neta, y cuánto cuesta la cola?"

DEFAULTS: dict[str, Any] = {
    "thresholds": (0.90, 0.95, 0.97, 0.99),
    "horizons": "6h,1d,3d,7d",
    "decay_horizons": "1d,3d,7d,30d",
    "max_age_hours": 24.0,
    "cutoff": "2026-07-01",
    "min_volume": 5_000.0,
    "half_spreads": (0.005, 0.01, 0.02),
    "half_spread": 0.01,
    "q": 0.10,
    "min_events": 30,
    "n_boot": 1000,
    "capital": 1000.0,
    "max_fraction": 0.05,
    "participation": 0.05,
    "settle_lag_days": 2.0,
    "include_recurring": False,
}

PRICE_EDGES = (90, 93, 95, 97, 98, 99, 100)
DECAY_EDGES = (3, 10, 20, 35, 50)

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
BY_DATE = re.compile(
    r"\b(?:by|before|until|no later than)\s+(?:the\s+)?(?:end\s+of\s+(?:the\s+)?(?:year|month|week|day|q[1-4]|\d{4}|"
    + _MONTH + r")|" + _MONTH + r"\s*\d{1,2}|\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH + r"|" + _MONTH
    + r"(?:\s+\d{4})?|\d{4}|q[1-4]|\d{1,2}/\d{1,2}|(?:mon|tues|wednes|thurs|fri|satur|sun)day|tomorrow|tonight"
    r"|midnight|year[- ]end|eoy)", re.I)
NEGATED = re.compile(r"^\s*will\s+(?:there\s+be\s+)?no\b|\bnot\b|\bbetween\b", re.I)


def is_deadline_question(question: str) -> bool:
    """"Will X happen by <date>?" (validated on real questions; margins such as "win by 5%"
    do not match). Negated ("Will there be no...") and range questions are left out: there
    buying No is not a bet that the clock runs out."""
    return bool(BY_DATE.search(question or "")) and not NEGATED.search(question or "")


def _by_category(df: pd.DataFrame, cols: list[str]) -> Iterator[tuple[tuple, pd.DataFrame]]:
    """Groups by `cols` + category, then the same without category under "todas"."""
    for key, g in df.groupby([*cols, "category"], sort=False):
        yield key, g
    for key, g in df.groupby(cols, sort=False):
        yield (*(key if isinstance(key, tuple) else (key,)), "todas"), g


def holdout_scan(df: pd.DataFrame, cols: list[str], P: dict, wanted: Callable[[tuple], bool]) -> list[dict]:
    """Discovery test per cell (tail-aware), BH over the family, confirmation on later data for
    survivors and for cells `wanted` regardless (the headline variants)."""
    disc, oos = holdout_masks(df, cutoff_time(P["cutoff"]))
    cells: dict[tuple, dict] = {}
    for key, g in _by_category(df[disc], cols):
        if g["cluster"].nunique() >= P["min_events"]:
            cells[key] = {"key": key, "disc": tail_aware_estimate(g["ret"].to_numpy(), g["cluster"].to_numpy(),
                                                                   n_boot=P["n_boot"])}
    tested = list(cells.values())
    keep = benjamini_hochberg([one_sided_p(c["disc"]) for c in tested], q=P["q"]) if tested else []
    for c, k in zip(tested, keep):
        c["survived"] = bool(k and c["disc"].value > 0)
    for key, g in _by_category(df[oos], cols):
        c = cells.setdefault(key, {"key": key, "disc": None, "survived": False})
        if g["cluster"].nunique() < 2:
            continue
        if not (c["survived"] or wanted(key)):  # shown in the table, never a card
            c["oos"] = tail_aware_estimate(g["ret"].to_numpy(), g["cluster"].to_numpy(), n_boot=P["n_boot"])
            continue
        c["ev"] = evaluate_trades(g, g["ret"].to_numpy(), n_boot=P["n_boot"], capital=P["capital"],
                                  max_fraction=P["max_fraction"], participation=P["participation"])
        c["sens"] = {}
        for hs in P["half_spreads"]:
            r = side_returns(g["price_side"].to_numpy(), g["payout_side"].to_numpy(), hs, g["taker_rate"].to_numpy(),
                             g["fee_exponent"].to_numpy())
            e = tail_aware_estimate(r, g["cluster"].to_numpy(), n_boot=P["n_boot"])
            c["sens"][f"{hs * 100:g}c"] = {"ventaja": e.value, "ic_bajo": e.ci_low, "ic_alto": e.ci_high}
        c["verdict"] = holdout_verdict(c["ev"]["edge"], c["survived"])
        c["mean_price"] = float(g["price_side"].mean())
    return list(cells.values())


def _row(c: dict, names: list[str]) -> dict:
    d, ev = c.get("disc"), c.get("ev")
    row = dict(zip(names, c["key"]))
    row.update({"eventos_desc": d.n if d else 0, "ventaja_desc": d.value if d else np.nan,
                "p_desc": one_sided_p(d) if d else np.nan, "sobrevive_bh": c.get("survived", False)})
    if not ev and c.get("oos") is not None:
        o = c["oos"]
        row.update({"eventos_conf": o.n, "ventaja_conf": o.value, "ventaja_conf_ic_bajo": o.ci_low,
                    "ventaja_conf_ic_alto": o.ci_high, "veredicto": "sin filtro"})
    if ev:
        e = ev["edge"]
        row.update({"eventos_conf": ev["events"], "operaciones_conf": ev["trades"], "ventaja_conf": e.value,
                    "ventaja_conf_ic_bajo": e.ci_low, "ventaja_conf_ic_alto": e.ci_high,
                    "acierto": ev["hit_rate"].value, "tasa_perdidas": ev["loss_rate"], "perdida_media": ev["mean_loss"],
                    "dias_bloqueo_mediana": ev["hold_days_median"],
                    "anualizado": ev["annualized"].value if ev["annualized"] else np.nan,
                    "max_drawdown": ev["portfolio"].get("max_drawdown"), "veredicto": c["verdict"],
                    **{f"ventaja_conf_{k}": v["ventaja"] for k, v in c["sens"].items()}})
    return row


def _card(c: dict, name: str, title: str, desc: str, P: dict, speed: str, extra: dict) -> StrategyCard:
    ev, d = c["ev"], c.get("disc")
    w = ev["worst_trades"][0] if ev["worst_trades"] else None
    worst = (f"Peor operación: {w['retorno']:+.0%} («{w['pregunta'][:80]}», {w['cierre']}, comprado a "
             f"{w['precio'] * 100:.1f}¢). " if w else "Ninguna operación perdió. ")
    worst += (f"Pierde el {ev['loss_rate']:.1%} de las veces, {ev['mean_loss']:+.0%} en promedio. "
              f"Peor mes: {ev['worst_month_return']:+.1%} por dólar ({ev['worst_month']}).")
    lagged = annualize(ev["edge"].value, ev["hold_days_median"] + P["settle_lag_days"])
    details = {**extra, "descubrimiento": ({"ventaja": d.value, "ic_bajo": d.ci_low, "ic_alto": d.ci_high,
                                             "eventos": d.n, "p": d.p_value, "sobrevive_bh": c["survived"],
                                             "q": P["q"]} if d else None),
               "sensibilidad_medio_spread": c["sens"], "acierto": ev["hit_rate"].value,
               "tasa_perdidas": ev["loss_rate"], "perdida_media": ev["mean_loss"], "peores": ev["worst_trades"],
               "dias_bloqueo_p90": ev["hold_days_p90"], "cartera": ev["portfolio"],
               f"anualizado_con_{P['settle_lag_days']:g}_dias_de_cobro": lagged, "corte": str(P["cutoff"])}
    return StrategyCard(
        lens=NAME, name=name, title=title, description=desc, edge_per_dollar=ev["edge"], events=ev["events"],
        trades=ev["trades"], hold_days_median=ev["hold_days_median"], annualized_return=ev["annualized"],
        worst_case=worst, max_drawdown=ev["portfolio"].get("max_drawdown"),
        capacity_usd_per_day=ev["capacity_usd_per_day"], speed_dependence=speed,  # type: ignore[arg-type]
        period=ev["period"], verdict=c["verdict"], caveats=card_caveats(P), details=details,  # type: ignore[arg-type]
    )


def _rule(h: str, cat: str, P: dict) -> str:
    scope = "de cualquier categoría" if cat == "todas" else f"de la categoría {CATEGORY_ES.get(cat, cat)}"
    return (f"{horizon_es(h).capitalize()} antes de la fecha de fin programada de un mercado binario no recurrente "
            f"{scope} que siga abierto (último precio conocido hace ≤ {P['max_age_hours']:g} h)")


def _buy(P: dict) -> str:
    return (f"como taker al ask (precio + {P['half_spread'] * 100:g}¢ de medio spread, redondeado al tick, tope "
            "99,9¢) pagando la comisión del mercado, y mantener hasta la resolución (un 50/50 paga 0,50).")


def near_certainty(df: pd.DataFrame, P: dict) -> tuple[pd.DataFrame, list[StrategyCard]]:
    rows, cards = [], []
    for th in P["thresholds"]:
        sub = df[df["price_side"] >= th].assign(threshold=th)
        for c in holdout_scan(sub, ["threshold", "horizon"], P, wanted=lambda k: k[-1] == "todas"):
            rows.append(_row(c, ["umbral", "horizonte", "categoria"]))
            if "ev" not in c:
                continue
            _, h, cat = c["key"]
            cards.append(_card(
                c, f"{NAME}.p{th * 100:g}.h{h}.{cat}",
                f"Comprar lo que cotiza ≥ {th * 100:g}¢ a {horizon_es(h)} del final ({CATEGORY_ES.get(cat, cat)})",
                f"{_rule(h, cat, P)}, si uno de los dos lados cotiza ≥ {th * 100:g}¢, comprar ese lado {_buy(P)}",
                P, "baja" if parse_horizons(h)[h] < timedelta(days=1) else "ninguna",
                {"umbral": th, "horizonte": h, "categoria": cat}))
    return pd.DataFrame(rows), cards


def by_price(df: pd.DataFrame, P: dict) -> pd.DataFrame:
    """Measured win rate of the favourite by price bucket and horizon: the "fair" a leaf should use."""
    out = []
    near = df[df["price_side"] >= PRICE_EDGES[0] / 100].copy()
    near["tramo"] = bucket_labels(near["price_side"].to_numpy(), PRICE_EDGES)
    for (h, b), g in near.groupby(["horizon", "tramo"], sort=False):
        won = g.groupby("cluster")["payout_side"].mean()
        lo, hi = wilson(int((won >= 0.999).sum()), len(won))
        row = {"horizonte": h, "tramo_centavos": b, "mercados": len(g), "eventos": len(won),
               "precio_medio": float(g["price_side"].mean()), "acierto_eventos": float((won >= 0.999).mean()),
               "acierto_ic_bajo": lo, "acierto_ic_alto": hi}
        for hs in P["half_spreads"]:
            r = side_returns(g["price_side"].to_numpy(), g["payout_side"].to_numpy(), hs, g["taker_rate"].to_numpy(),
                             g["fee_exponent"].to_numpy())
            row[f"ventaja_{hs * 100:g}c"] = float(r.mean())
        out.append(row)
    return pd.DataFrame(out).sort_values(["horizonte", "tramo_centavos"]).reset_index(drop=True) if out else pd.DataFrame()


def demo_leaf(df: pd.DataFrame, P: dict) -> tuple[pd.DataFrame, str]:
    """Replay the demo leaf's defaults: ask 0.90-0.98 within 72 h of the end, no sports, no
    negRisk, volume >= 10k, edge vs an ASSUMED 0.97 of at least 0.02 after the taker fee."""
    from pmidas.stratia.leaves.demo_near_certainty import DemoParams

    d = DemoParams()
    hz = [h for h in df["horizon"].unique() if timedelta(hours=d.min_hours_to_close) <= parse_horizons(h)[h]
          <= timedelta(hours=d.max_hours_to_close)]
    u = df[df["horizon"].isin(hz) & ~df["category"].isin(d.exclude_categories) & ~df["neg_risk"]
           & (df["volume_usd"] >= d.min_volume_usd)].copy()
    ask, cost = buy_cost(u["price_side"].to_numpy(), P["half_spread"], u["taker_rate"].to_numpy(),
                         u["fee_exponent"].to_numpy())
    u["ask"], u["fair_edge"] = ask, d.assumed_fair - cost
    u = u[(u["ask"] >= d.min_price) & (u["ask"] <= d.max_price)]
    rows = []
    for b, g in u.groupby(bucket_labels(u["ask"].to_numpy(), (90, 92, 94, 96, 98)), sort=True):
        e = tail_aware_estimate(g["ret"].to_numpy(), g["cluster"].to_numpy(), n_boot=P["n_boot"])
        won = g.groupby("cluster")["payout_side"].mean()
        rows.append({"tramo_ask_centavos": b, "operaciones": len(g), "eventos": e.n, "ask_medio": float(g["ask"].mean()),
                     "justo_medido": float(won.mean()), "ventaja": e.value, "ventaja_ic_bajo": e.ci_low,
                     "ventaja_ic_alto": e.ci_high})
    table = pd.DataFrame(rows)
    fires = u[u["fair_edge"] >= d.min_edge].sort_values("t").drop_duplicates("condition_id")
    if fires.empty or table.empty:
        return table, "La regla de la hoja demo no encontró compras en estos datos."
    e = tail_aware_estimate(fires["ret"].to_numpy(), fires["cluster"].to_numpy(), n_boot=P["n_boot"])
    fair = float(fires.groupby("cluster")["payout_side"].mean().mean())
    good = table[table["ventaja_ic_bajo"] > 0]["tramo_ask_centavos"].tolist()
    need = (f"Solo los asks de {', '.join(good)}¢ muestran ventaja con IC por encima de 0." if good else
            "Ningún tramo de ask entre 90 y 98¢ muestra ventaja con IC por encima de 0: no hay min_price/max_price "
            "que la vuelvan rentable con estos datos.")
    text = (f"Hoja demo con sus valores por defecto (assumed_fair {d.assumed_fair:g}, min_edge {d.min_edge:g}, es decir "
            f"ask + comisión ≤ {d.assumed_fair - d.min_edge:g}): {len(fires):,} compras en {e.n:,} eventos; gana el "
            f"{fair:.1%} (el justo medido, no {d.assumed_fair:g}) y rinde {e.value:+.2%} por dólar (IC 95 % "
            f"{e.ci_low:+.2%} a {e.ci_high:+.2%}). Para ventaja neta, assumed_fair debería ser el justo medido de su "
            f"tramo de ask (tabla hoja_demo) y la ventaja pedida, mayor que el spread. {need}")
    return table, text


def deadline_decay(df: pd.DataFrame, P: dict) -> tuple[pd.DataFrame, list[StrategyCard], int]:
    """Buy No in "Will X happen by <date>?" markets late, by horizon and Yes price bucket."""
    dl = df[df["question"].map(is_deadline_question) & (df["price"] >= DECAY_EDGES[0] / 100)
            & (df["price"] < DECAY_EDGES[-1] / 100)].copy()
    if dl.empty:
        return pd.DataFrame(), [], 0
    dl["price_side"], dl["payout_side"] = 1 - dl["price"], 1 - dl["payout_yes"]
    dl["ret"] = side_returns(dl["price_side"].to_numpy(), dl["payout_side"].to_numpy(), P["half_spread"],
                             dl["taker_rate"].to_numpy(), dl["fee_exponent"].to_numpy())
    dl["tramo_si"] = bucket_labels(dl["price"].to_numpy(), DECAY_EDGES)
    rows, cards = [], []
    for c in holdout_scan(dl, ["horizon", "tramo_si"], P, wanted=lambda k: False):
        rows.append(_row(c, ["horizonte", "tramo_si_centavos", "categoria"]))
        if "ev" not in c or c["verdict"] == "descartada":  # decay cells are cards only when they hold up
            continue
        h, b, cat = c["key"]
        lo, hi = b.split("-")
        cards.append(_card(
            c, f"{NAME}.plazo.h{h}.p{b.replace('-', '_')}.{cat}",
            f"Comprar NO en «¿pasará X antes de <fecha>?» con el Sí a {int(lo)}–{int(hi)}¢, a {horizon_es(h)} del plazo "
            f"({CATEGORY_ES.get(cat, cat)})",
            f"{_rule(h, cat, P)} cuya pregunta pone un plazo («by <fecha>», «before <año>»...), si el Sí cotiza entre "
            f"{int(lo)} y {int(hi)}¢, comprar NO {_buy(P)}", P, "ninguna",
            {"variante": "plazo", "horizonte": h, "tramo_si": b, "categoria": cat}))
    return pd.DataFrame(rows), cards, int(dl["condition_id"].nunique())


class NearCertaintyLens:
    name = NAME
    question = QUESTION

    def run(self, store, **params: Any) -> LensResult:
        P = resolve_params(params, DEFAULTS)
        hz = {**parse_horizons(P["horizons"]), **parse_horizons(P["decay_horizons"])}
        raw = horizon_prices(store, hz, max_age=timedelta(hours=P["max_age_hours"]), min_volume=P["min_volume"],
                             include_recurring=P["include_recurring"])
        df = raw[raw["price"].notna()].copy()
        if df.empty:
            return LensResult(NAME, QUESTION, "Todavía no hay precios suficientes en el almacén.", caveats=CALIB_CAVEATS)
        yes = df["price"].to_numpy() >= 0.5
        df["price_side"] = np.where(yes, df["price"], 1 - df["price"])
        df["payout_side"] = np.where(yes, df["payout_yes"], 1 - df["payout_yes"])
        df["ret"] = side_returns(df["price_side"].to_numpy(), df["payout_side"].to_numpy(), P["half_spread"],
                                 df["taker_rate"].to_numpy(), df["fee_exponent"].to_numpy())
        near = df[df["horizon"].isin(list(parse_horizons(P["horizons"])))]
        variants, cards = near_certainty(near, P)
        prices = by_price(near, P)
        demo_table, demo_text = demo_leaf(near, P)
        decay_df = df[df["horizon"].isin(list(parse_horizons(P["decay_horizons"])))]
        decay_table, decay_cards, n_deadline = deadline_decay(decay_df, P)
        cards += decay_cards
        coverage = {"mercados_con_precio": int(df["condition_id"].nunique()), "eventos": int(df["cluster"].nunique()),
                    "mercados_con_plazo": n_deadline, "fin_programado_desde": df["end_time"].min().date().isoformat(),
                    "fin_programado_hasta": df["end_time"].max().date().isoformat()}
        answer = _answer(cards, variants, demo_text, decay_table, coverage, P)
        caveats = (*CALIB_CAVEATS,
                   "El capital queda inmovilizado desde la compra hasta el cierre del mercado; el cobro puede tardar "
                   f"más: cada ficha trae el anualizado con {P['settle_lag_days']:g} días extra.",
                   "Las variantes se solapan (≥ 90¢ incluye ≥ 95¢): no son estrategias independientes.",
                   "Plazos: la pregunta se reconoce con una expresión regular («by <fecha>», «before <año>»...); "
                   "revisada a mano sobre una muestra, puede fallar en casos raros.")
        ordered = tuple(sorted(cards, key=lambda c: -(c.edge_per_dollar.ci_low if np.isfinite(c.edge_per_dollar.ci_low)
                                                      else -9)))
        return LensResult(NAME, QUESTION, answer, cards=ordered, caveats=caveats,
                          tables={"cobertura": [coverage], "variantes": variants, "acierto_por_precio": prices,
                                  "hoja_demo": demo_table, "plazo_fijo": decay_table})


def _answer(cards, variants, demo_text, decay_table, coverage, P) -> str:
    parts = [f"Con {coverage['mercados_con_precio']:,} mercados ({coverage['eventos']:,} eventos, fin programado entre "
             f"{coverage['fin_programado_desde']} y {coverage['fin_programado_hasta']})."]
    heads = [c for c in cards if c.details.get("categoria") == "todas" and "umbral" in c.details]
    if heads:
        best = max(heads, key=lambda c: c.edge_per_dollar.value)
        worst = min(heads, key=lambda c: c.edge_per_dollar.value)
        parts.append(f"Fuera de muestra, con {P['half_spread'] * 100:g}¢ de medio spread y comisión, la mejor variante "
                     f"general es «{best.title}»: {best.edge_per_dollar.value:+.2%} por dólar (IC 95 % "
                     f"{best.edge_per_dollar.ci_low:+.2%} a {best.edge_per_dollar.ci_high:+.2%}), pierde el "
                     f"{best.details['tasa_perdidas']:.1%} de las veces con {best.details['perdida_media']:+.0%} en "
                     f"promedio; la peor, «{worst.title}»: {worst.edge_per_dollar.value:+.2%}.")
    n = {v: sum(c.verdict == v for c in cards) for v in ("prometedora", "dudosa", "descartada")}
    parts.append(f"Fichas: {n['prometedora']} prometedoras, {n['dudosa']} dudosas y {n['descartada']} descartadas.")
    parts.append(demo_text)
    if len(decay_table) and "ventaja_conf" in decay_table:
        t = decay_table[(decay_table["categoria"] == "todas") & (decay_table["eventos_conf"].fillna(0) >= 30)]
        t = t.dropna(subset=["ventaja_conf"])
        n_cards = sum(1 for c in cards if c.details.get("variante") == "plazo")
        if len(t):
            r = t.loc[t["ventaja_conf"].idxmax()]
            parts.append(f"Plazos («¿X antes de <fecha>?», {coverage['mercados_con_plazo']:,} mercados): comprar NO "
                         f"tarde rinde fuera de muestra entre {t['ventaja_conf'].min():+.1%} y "
                         f"{t['ventaja_conf'].max():+.1%} por dólar según horizonte y precio (celdas generales con ≥ 30 "
                         f"eventos); la mejor, a {horizon_es(r['horizonte'])} con el Sí a {r['tramo_si_centavos']}¢, "
                         f"tiene IC {r['ventaja_conf_ic_bajo']:+.1%} a {r['ventaja_conf_ic_alto']:+.1%}. "
                         f"{n_cards} fichas de plazo pasan el filtro.")
    return " ".join(parts)


LENS = NearCertaintyLens()
