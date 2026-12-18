"""Lens "ganadores": what do consistent winners do, and does the behavior itself pay?

Winners are the wallets the "consistencia" lens flags (consistent by the primary rule, or
with a total PnL that the zero-skill null does not explain, Benjamini-Hochberg at 10%), in
the random control sample. For every sampled wallet the lens measures behavior features
(categories, entry prices, holding time, activity, stake and capital, win rate, how
concentrated its PnL is, maker share, timing against game start / close / market creation)
and sorts wallets into a few archetypes with simple rules, in priority order:

  maker          >= 60% of fills as maker (resting orders)
  en_vivo        >= 40% of buy notional while a sports game is being played
  rapido         >= 30% of buy notional in the first hour of a market's life
  favoritos      cost-weighted entry price >= 0.80
  longshots      cost-weighted entry price <= 0.30
  especialista   >= 70% of cost in one category
  generalista    everything else

Why both winners and everyone: the edge of winners inside an archetype is selected on the
outcome (they are winners because they won). The fair estimate of what a BEHAVIOR earns is
its PnL per dollar across ALL sampled wallets that show it, weighted back to the population.
Each card reports that fair edge; the winners-only edge goes to `details`.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from pmidas.explorer.lenses.base import LensResult, SpeedDependence, StrategyCard
from pmidas.explorer.stats import Estimate, ratio_estimate

NO_CATEGORY = "sin categoría"  # markets the main store does not have yet


def weighted_median(values: np.ndarray, weights: np.ndarray) -> float:
    ok = np.isfinite(values) & (weights > 0)
    v, w = values[ok], weights[ok]
    if not len(v):
        return float("nan")
    order = np.argsort(v)
    cum = np.cumsum(w[order])
    return float(v[order][np.searchsorted(cum, cum[-1] / 2)])


def annual_on_peak(group: pd.DataFrame, weights: pd.Series, seed: int = 0, n_boot: int = 300) -> Estimate:
    """Annual return on peak capital across the wallets of a group: 12 x mean monthly PnL / peak
    concurrent capital per wallet, weighted median across wallets, with a wallet bootstrap
    (Poisson weights) for the interval. Unlike edge x 365 / hold days, it does not assume the
    capital turns over all year: it divides by the most the wallet ever had at stake at once."""
    from pmidas.explorer.lenses.consistency import capital_profile  # noqa: PLC0415

    need = {"first_entry", "resolved_at", "cost", "month", "pnl"}
    if not need <= set(group.columns) or group.empty:
        return Estimate(float("nan"), float("nan"), float("nan"), 0)
    cap = capital_profile(group)
    cap = cap[cap["peak_capital"] > 0]
    if cap.empty:
        return Estimate(float("nan"), float("nan"), float("nan"), 0)
    r = (12 * cap["mean_month_pnl"] / cap["peak_capital"]).to_numpy()
    w = cap["wallet"].map(weights).fillna(1.0).to_numpy()
    rng = np.random.default_rng(seed)
    boots = [weighted_median(r, w * rng.poisson(1.0, len(r))) for _ in range(n_boot)]
    lo, hi = np.nanquantile(boots, [0.025, 0.975]) if np.isfinite(boots).any() else (np.nan, np.nan)
    return Estimate(weighted_median(r, w), float(lo), float(hi), int(len(r)))

ARCHETYPES: tuple[tuple[str, str, SpeedDependence], ...] = (
    ("maker", "Creador de mercado: órdenes en reposo, cobra el spread", "alta"),
    ("en_vivo", "Apuestas en vivo durante los partidos", "alta"),
    ("rapido", "Entra en la primera hora de vida del mercado", "alta"),
    ("favoritos", "Compra favoritos caros (precio medio >= 0.80)", "baja"),
    ("longshots", "Compra sorpresas baratas (precio medio <= 0.30)", "ninguna"),
    ("especialista", "Especialista en una categoría", "baja"),
    ("generalista", "Generalista sin un patrón dominante", "baja"),
)


# ------------------------------------------------------------------------------ features


def _maker_share(sw: pd.DataFrame, trades: pd.DataFrame) -> pd.Series:
    """1 - taker fills / all fills over the window both feeds cover (both are capped)."""
    out = {}
    counts = trades.groupby("wallet")["ts"]
    for r in sw.itertuples():
        n_all, n_tak = r.trades_n or 0, r.taker_n or 0
        if not n_all:
            continue
        t_all = pd.to_datetime(r.trades_oldest, utc=True) if r.trades_oldest is not None else None
        t_tak = pd.to_datetime(r.taker_oldest, utc=True) if r.taker_oldest is not None else None
        if t_tak is not None and t_all is not None and t_tak > t_all and r.wallet in counts.groups:
            ts = pd.to_datetime(counts.get_group(r.wallet), utc=True)
            n_all = int((ts >= t_tak).sum())  # every taker fill is also in the full feed
        out[r.wallet] = float(np.clip(1.0 - n_tak / max(n_all, 1), 0.0, 1.0))
    return pd.Series(out, dtype=float)


def features(pos: pd.DataFrame, trades: pd.DataFrame, sw: pd.DataFrame | None = None) -> pd.DataFrame:
    """One row per wallet. pos: resolved positions (wallet, cost, pnl, avg_price, month,
    category, first_entry, last_event, resolved_at). trades: fills joined with market metadata
    (side, price, shares, ts, game_start_time, closed_time, end_time, market_start)."""
    p = pos.copy()
    p["cost"] = p["avg_price"] * p["shares"]
    p["hold_days"] = (pd.to_datetime(p["last_event"], utc=True) - pd.to_datetime(p["first_entry"], utc=True)
                      ).dt.total_seconds() / 86400
    g = p.groupby("wallet")
    f = pd.DataFrame({
        "positions": g.size(),
        "months": g["month"].nunique(),
        "cost": g["cost"].sum(),
        "pnl": g["pnl"].sum(),
        "median_stake": g["cost"].median(),
        "win_rate": g["pnl"].apply(lambda s: float((s > 0).mean())),
        "hold_days": g["hold_days"].median(),
        "markets": g["condition_id"].nunique() if "condition_id" in p else g.size(),
    })
    f["roi"] = f["pnl"] / f["cost"].replace(0, np.nan)
    f["positions_per_month"] = f["positions"] / f["months"]
    f["avg_entry"] = (p["avg_price"] * p["cost"]).groupby(p["wallet"]).sum() / f["cost"].replace(0, np.nan)
    f["fav_share"] = p["cost"].where(p["avg_price"] >= 0.85, 0.0).groupby(p["wallet"]).sum() / f["cost"]
    f["long_share"] = p["cost"].where(p["avg_price"] <= 0.20, 0.0).groupby(p["wallet"]).sum() / f["cost"]
    cat = p.assign(category=p["category"].fillna(NO_CATEGORY)).groupby(["wallet", "category"])["cost"].sum()
    top = cat.groupby(level=0).idxmax().map(lambda x: x[1])
    f["top_category"] = top
    f["top_category_share"] = cat.groupby(level=0).max() / f["cost"]
    gains = p[p["pnl"] > 0].groupby("wallet")["pnl"]
    f["top5_gain_share"] = gains.apply(lambda s: float(s.nlargest(5).sum() / s.sum())) if len(gains) else np.nan
    f["live_share"] = f["fast_share"] = f["mins_before_close"] = np.nan
    if len(trades):
        b = trades[trades["side"] == "BUY"].copy()
        b["usd"] = b["price"] * b["shares"]
        ts = pd.to_datetime(b["ts"], utc=True)
        close = pd.to_datetime(b["closed_time"], utc=True).fillna(pd.to_datetime(b["end_time"], utc=True))
        gst = pd.to_datetime(b["game_start_time"], utc=True)
        b["live"] = (gst.notna() & (ts >= gst) & (ts <= close)).astype(float)
        b["fast"] = ((ts - pd.to_datetime(b["market_start"], utc=True)).dt.total_seconds() <= 3600).astype(float)
        b["mins"] = (close - ts).dt.total_seconds() / 60
        bg = b.groupby("wallet")
        usd = bg["usd"].sum().replace(0, np.nan)
        f["live_share"] = (b["live"] * b["usd"]).groupby(b["wallet"]).sum() / usd
        f["fast_share"] = (b["fast"] * b["usd"]).groupby(b["wallet"]).sum() / usd
        f["mins_before_close"] = bg["mins"].median()
    f["maker_share"] = _maker_share(sw, trades) if sw is not None and len(sw) else np.nan
    return f


def archetype(row: pd.Series) -> str:
    """First matching rule, in the priority order of the module docstring."""
    def ge(col: str, x: float) -> bool:
        v = row.get(col)
        return v is not None and not pd.isna(v) and v >= x

    if ge("maker_share", 0.6):
        return "maker"
    if ge("live_share", 0.4):
        return "en_vivo"
    if ge("fast_share", 0.3):
        return "rapido"
    if ge("avg_entry", 0.8):
        return "favoritos"
    if not pd.isna(row.get("avg_entry")) and row["avg_entry"] <= 0.3:
        return "longshots"
    if ge("top_category_share", 0.7):
        return "especialista"
    return "generalista"


# ---------------------------------------------------------------------------------- cards


def _describe(key: str, sub_f: pd.DataFrame) -> str:
    """The rule in words, with the winners' own medians as starting parameters."""
    def med(c: str) -> float:
        return float(sub_f[c].median()) if c in sub_f and sub_f[c].notna().any() else float("nan")

    cats = ", ".join(sub_f["top_category"].value_counts().head(3).index.astype(str)) if len(sub_f) else "-"
    base = (f"Parámetros de los ganadores de este grupo (medianas): precio de entrada {med('avg_entry'):.2f}, "
            f"{med('positions_per_month'):.0f} posiciones al mes, apuesta {med('median_stake'):,.0f} USD, "
            f"tenencia {med('hold_days'):.1f} días, entrada {med('mins_before_close') / 60:,.1f} h antes del "
            f"cierre; categorías: {cats}. ")
    rule = {
        "maker": "Hoja posible: órdenes limitadas post-only a ambos lados alrededor del medio, con cancelación "
                 "rápida ante noticias. Exige cotizar sin pausa: no es una hoja de corrida cada N minutos.",
        "en_vivo": "No es programable como hoja de este sistema: depende de reaccionar a lo que pasa en el "
                   "partido en segundos.",
        "rapido": "No es programable sin un vigía de mercados nuevos y un valor justo propio al abrir.",
        "favoritos": "Hoja programable: comprar el resultado con precio >= 0.80 dentro de la ventana previa al "
                     "cierre indicada, en esas categorías, con tope por evento (una sorpresa borra muchas ganancias).",
        "longshots": "Hoja programable solo con un valor justo propio: comprar resultados <= 0.30 cuando el modelo "
                     "los vea baratos. La regla sin modelo no tiene ventaja esperada.",
        "especialista": "Hoja programable solo con un modelo de la categoría (el conocimiento es la ventaja).",
        "generalista": "Sin patrón claro: no se puede programar como regla.",
    }[key]
    return base + rule


def make_cards(f: pd.DataFrame, pos: pd.DataFrame, winners: set[str], weights: pd.Series,
               period: tuple[str, str], seed: int = 0) -> tuple[list[StrategyCard], list[dict[str, Any]]]:
    cards, table = [], []
    p = pos.copy()
    p["cost"] = p["avg_price"] * p["shares"]
    p["arch"] = p["wallet"].map(f["arch"])
    p["wt"] = p["wallet"].map(weights).fillna(1.0)
    for key, title, speed in ARCHETYPES:
        everyone = p[p["arch"] == key]
        win = everyone[everyone["wallet"].isin(winners)]
        n_all, n_win = everyone["wallet"].nunique(), win["wallet"].nunique()
        row = {"arquetipo": key, "wallets": int(n_all), "ganadores": int(n_win),
               "pct_ganadores": 100 * n_win / n_all if n_all else 0.0}
        if n_all >= 2:
            fair = ratio_estimate(everyone["pnl"] * everyone["wt"], everyone["cost"] * everyone["wt"],
                                  everyone["wallet"], seed=seed)
            row["roi_todos"] = fair.value
            row["roi_todos_ic"] = [fair.ci_low, fair.ci_high]
            per_w = everyone.groupby("wallet").agg(pnl=("pnl", "sum"), cost=("cost", "sum"), wt=("wt", "first"))
            per_w = per_w[per_w["cost"] > 0]
            roi_w = (per_w["pnl"] / per_w["cost"]).to_numpy()
            order = np.argsort(roi_w)
            cum = np.cumsum(per_w["wt"].to_numpy()[order])
            row["roi_wallet_mediano"] = float(roi_w[order][np.searchsorted(cum, cum[-1] / 2)]) if len(cum) else None
            row["pct_wallets_rentables"] = (float(100 * (per_w["wt"] * (per_w["pnl"] > 0)).sum() / per_w["wt"].sum())
                                            if per_w["wt"].sum() > 0 else None)
            wc = per_w["cost"] * per_w["wt"]
            row["peso_wallet_mayor"] = float(wc.max() / wc.sum()) if wc.sum() > 0 else None
        table.append(row)
        if n_win == 0 or n_all < 2:
            continue
        sel = ratio_estimate(win["pnl"], win["cost"], win["wallet"], seed=seed)
        row["roi_ganadores"] = sel.value
        sub_f = f[f.index.isin(win["wallet"].unique())]
        hold = float(np.nanmedian(sub_f["hold_days"])) if len(sub_f) else None
        top_share = row.get("peso_wallet_mayor") or 0.0
        verdict = ("prometedora" if fair.ci_low > 0 and n_all >= 20 and top_share < 0.5
                   else "dudosa" if fair.value > 0 else "descartada")
        monthly = everyone.groupby(["wallet", "month"]).agg(pnl=("pnl", "sum"), cost=("cost", "sum"))
        worst = (monthly["pnl"] / monthly["cost"]).groupby(level=0).min().median()
        cards.append(StrategyCard(
            lens="ganadores", name=f"ganadores.{key}", title=title,
            description=_describe(key, sub_f), edge_per_dollar=fair,
            events=int(everyone["event_id"].nunique()) if "event_id" in everyone else int(len(everyone)),
            trades=int(len(everyone)), hold_days_median=hold,
            annualized_return=annual_on_peak(everyone, weights, seed=seed),
            worst_case=f"peor mes de un wallet mediano del grupo: {100 * worst:+.0f} % del costo del mes",
            max_drawdown=None,
            capacity_usd_per_day=float(sub_f["cost"].sum() / max(1, sub_f["months"].sum()) / 30) if len(sub_f) else None,
            speed_dependence=speed, period=period, verdict=verdict,
            caveats=(f"Ventaja de TODOS los wallets de la muestra con este patrón ({n_all}), ponderada; la de los "
                     f"{n_win} ganadores ({100 * sel.value:+.1f} %) está seleccionada por resultado.",
                     "Muestra chica: el intervalo es ancho." if n_all < 30 else "Intervalo entre wallets.",
                     f"Concentración: el wallet más grande pesa {100 * top_share:.0f} % del costo ponderado; el "
                     f"wallet mediano del grupo gana {100 * (row.get('roi_wallet_mediano') or 0):+.1f} % por dólar y "
                     f"{row.get('pct_wallets_rentables') or 0:.0f} % de los wallets ganan.",
                     "El costo es precio medio x acciones compradas; sin premios de liquidez.",
                     "Retorno anual = mediana entre wallets de 12 x PnL mensual medio / capital pico simultáneo; "
                     "no supone que el capital rota todo el año."),
            details={"roi_ganadores": sel.value, "roi_ganadores_ic": [sel.ci_low, sel.ci_high],
                     "wallets": int(n_all), "ganadores": int(n_win), "peso_wallet_mayor": top_share,
                     "roi_wallet_mediano": row.get("roi_wallet_mediano"),
                     "pct_wallets_rentables": row.get("pct_wallets_rentables")},
        ))
    return cards, table


# ------------------------------------------------------------------------------- the lens


class WinnersLens:
    name = "ganadores"
    question = "¿Qué hacen distinto los que ganan de forma consistente, y ese comportamiento rinde por sí mismo?"

    def run(self, store: Any, **params: Any) -> LensResult:
        from pmidas.explorer.lenses import consistency as C

        data, cons = C.run_cached(store, params)  # same replays as the "consistencia" lens
        if data is None or "wallets" not in cons.tables:
            return C.no_data(self.name, self.question, cons.answer.removeprefix("Sin datos: "))
        return analyze(data, cons.tables["wallets"], seed=int(params.get("seed", 0)))


LENS = WinnersLens()


def analyze(data: dict[str, Any], wallet_flags: pd.DataFrame, seed: int = 0) -> LensResult:
    pos, trades = data["positions"], data.get("trades", pd.DataFrame())
    f = features(pos, trades, data.get("wallets"))
    f["arch"] = f.apply(archetype, axis=1)
    flags = wallet_flags.set_index("wallet")
    skill = flags["habilidad_bh"] | (flags["habilidad_bh_mixto"] if "habilidad_bh_mixto" in flags else False)
    winners = set(flags.index[flags["consistente"] | skill])
    f["ganador"] = f.index.isin(winners)
    cards, arch_table = make_cards(f, pos, winners, data["weights"], tuple(map(str, data.get("period", ("", "")))),
                                   seed)
    cols = ["avg_entry", "fav_share", "long_share", "hold_days", "positions_per_month", "median_stake",
            "win_rate", "top5_gain_share", "maker_share", "live_share", "fast_share", "mins_before_close",
            "top_category_share", "markets", "roi"]
    compare = []
    for c in cols:
        a, b = f.loc[f["ganador"], c].dropna(), f.loc[~f["ganador"], c].dropna()
        compare.append({"rasgo": c, "ganadores_mediana": float(a.median()) if len(a) else None,
                        "resto_mediana": float(b.median()) if len(b) else None, "n_ganadores": int(len(a)),
                        "n_resto": int(len(b))})
    cats = f[f["ganador"]]["top_category"].value_counts().head(5).to_dict()
    best = max(arch_table, key=lambda r: r.get("roi_todos", -9)) if arch_table else {}
    answer = (
        f"{len(winners)} ganadores (consistentes o con habilidad estadística) entre {len(f)} wallets de la muestra. "
        f"Frente al resto: precio de entrada mediano {_m(compare, 'avg_entry', 'ganadores_mediana'):.2f} contra "
        f"{_m(compare, 'avg_entry', 'resto_mediana'):.2f}, {_m(compare, 'positions_per_month', 'ganadores_mediana'):.0f} "
        f"contra {_m(compare, 'positions_per_month', 'resto_mediana'):.0f} posiciones al mes, acierto "
        f"{100 * _m(compare, 'win_rate', 'ganadores_mediana'):.0f} % contra {100 * _m(compare, 'win_rate', 'resto_mediana'):.0f} %, "
        f"parte maker {100 * _m(compare, 'maker_share', 'ganadores_mediana'):.0f} % contra "
        f"{100 * _m(compare, 'maker_share', 'resto_mediana'):.0f} %. Categorías de los ganadores: {cats}. "
        f"Arquetipo con mejor PnL por dólar entre TODOS sus wallets: {best.get('arquetipo', '-')} "
        f"({100 * best.get('roi_todos', float('nan')):+.1f} %).")
    return LensResult(
        lens="ganadores", question=LENS.question, answer=answer, cards=tuple(cards),
        tables={"comparacion": compare, "arquetipos": arch_table,
                "rasgos": f.reset_index().rename(columns={"index": "wallet"})},
        caveats=("Pocos ganadores: las medianas de los ganadores son ruidosas.",
                 "La parte maker compara dos feeds con tope de 1000 trades; es aproximada para los muy activos.",
                 "Los arquetipos son reglas simples, no agrupamiento estadístico; un wallet cae en el primero que cumple."),
    )


def _m(rows: list[dict[str, Any]], feat: str, col: str) -> float:
    for r in rows:
        if r["rasgo"] == feat and r[col] is not None:
            return float(r[col])
    return float("nan")
