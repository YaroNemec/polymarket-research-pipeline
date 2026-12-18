"""The outside view: how markets like this one ended, before anyone argues about this one.

Forecasters who start from the base rate of similar cases and only then adjust for the case at
hand beat those who start from the story. When the user records a judgment (`pmidas oracle
juicio`), this module answers two questions from the explorer's resolved markets:

1. Of the resolved markets of the same class (by the wording of the question), how many ended
   YES when they had about as many days left as this one has now?
2. Of those that, at that point, were priced like this one, how many ended YES?

Classes are deliberately coarse word patterns; a market may belong to none. Counts are per
market with event clusters reported, and the interval is Wilson's on markets (so it is too
narrow when one event holds many markets: read the event count).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from pmidas.explorer import history
from pmidas.explorer.stats import wilson

if TYPE_CHECKING:
    from pmidas.explorer.store import ExplorerStore

__all__ = ["CLASSES", "OutsideView", "classify", "outside_view"]

# Spanish name -> RE2/Python pattern on the question. First match wins: order matters.
CLASSES: dict[str, str] = {
    "líder o cargo fuera": (r"(?i)\b(out (as|by|before|in)|removed|resign|ousted|impeach|leave office|step down|"
                            r"cease to be|no longer)\b"),
    "alto el fuego o guerra": r"(?i)(ceasefire|invade|invasion|military action|\bwar\b|strike on|attack)",
    "elecciones": r"(?i)(election|primary|elected|popular vote|vote share|win the .*(race|seat|nomination))",
    "Fed y tasas": r"(?i)(\bfed\b|federal reserve|interest rate|\bbps\b|fomc)",
    "datos económicos": r"(?i)(\bcpi\b|inflation|unemployment|jobs report|payrolls|\bgdp\b|recession)",
    "leyes, cortes y gobierno": r"(?i)(\bbill\b|\blaw\b|signed|shutdown|supreme court|ruling|tariff|executive order)",
    "empresas": r"(?i)(earnings|revenue|\beps\b|market cap|\bipo\b|acquire|merger|layoffs)",
    "menciones": r"(?i)\b(say|mention|tweet|post)\b",
    "cultura y premios": r"(?i)(box office|oscar|grammy|emmy|award|album|billboard|spotify)",
}
HORIZON_DAYS = (1, 3, 7, 14, 30, 60, 90)
PRICE_EDGES = (0.0, 0.05, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 1.0001)


def classify(question: str) -> str | None:
    for name, pattern in CLASSES.items():
        if re.search(pattern, question or ""):
            return name
    return None


@dataclass(frozen=True)
class OutsideView:
    clase: str
    horizonte_dias: int
    mercados: int  # resolved markets of the class still open with a price at that horizon
    eventos: int
    si_todos: float  # share that ended YES, any price
    tramo: str  # price bucket of the market at hand
    mercados_tramo: int
    eventos_tramo: int
    precio_medio_tramo: float
    si_tramo: float
    ic_tramo: tuple[float, float]

    def lines(self) -> list[str]:
        out = [f"Vista de afuera (clase «{self.clase}», a {self.horizonte_dias} días del final):",
               f"  de {self.mercados} mercados parecidos ya resueltos ({self.eventos} eventos), terminó en SÍ el "
               f"{self.si_todos:.0%}."]
        if self.mercados_tramo:
            out.append(f"  los que cotizaban {self.tramo} ({self.mercados_tramo} mercados, {self.eventos_tramo} eventos, "
                       f"precio medio {self.precio_medio_tramo:.0%}) terminaron en SÍ el {self.si_tramo:.0%} "
                       f"(IC 95 % {self.ic_tramo[0]:.0%}–{self.ic_tramo[1]:.0%}).")
        else:
            out.append(f"  ninguno cotizaba {self.tramo} a esa distancia del final.")
        return out


def outside_view(store: ExplorerStore, question: str, price: float, days_left: float) -> OutsideView | None:
    """Base rates for a market with `question`, YES price `price` and `days_left` to its end.
    None when the question fits no class or no similar market has a price at that horizon."""
    name = classify(question)
    if name is None:
        return None
    h = min(HORIZON_DAYS, key=lambda d: abs(d - max(days_left, 0.0)))
    df = store.con.execute(
        f"SELECT * FROM ({history.universe(store)}) u WHERE regexp_matches(u.question, ?)", [CLASSES[name]]).df()
    if df.empty:
        return None
    for c in ("start_time", "end_time", "closed_time"):
        df[c] = pd.to_datetime(df[c], utc=True)
    df["t"] = df["end_time"] - timedelta(days=h)
    df = df[(df["t"] < df["closed_time"]) & (df["start_time"].isna() | (df["t"] >= df["start_time"]))]
    if df.empty:
        return None
    got = history.prices_at(store, df[["token_id", "t"]], max_age=timedelta(days=2))
    df = df.assign(price=got["price"].to_numpy()).dropna(subset=["price"])
    if df.empty:
        return None
    df["cluster"] = history.cluster_ids(df["event_id"], df["neg_risk_id"], df["condition_id"])
    yes = df["payout_yes"].to_numpy(dtype=float)
    i = int(np.searchsorted(PRICE_EDGES, price, side="right")) - 1
    lo, hi = PRICE_EDGES[max(i, 0)], PRICE_EDGES[min(i + 1, len(PRICE_EDGES) - 1)]
    band = df[(df["price"] >= lo) & (df["price"] < hi)]
    k, n = int((band["payout_yes"] >= 0.5).sum()), len(band)
    return OutsideView(
        clase=name, horizonte_dias=h, mercados=len(df), eventos=int(df["cluster"].nunique()),
        si_todos=float(yes.mean()), tramo=f"{lo * 100:.0f}–{min(hi, 1.0) * 100:.0f}¢", mercados_tramo=n,
        eventos_tramo=int(band["cluster"].nunique()), precio_medio_tramo=float(band["price"].mean()) if n else float("nan"),
        si_tramo=float(band["payout_yes"].mean()) if n else float("nan"), ic_tramo=wilson(k, n) if n else (0.0, 1.0),
    )
