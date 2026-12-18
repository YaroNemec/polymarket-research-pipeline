"""Lens "recompensas": what a passive participant could earn from Polymarket's reward programs.

Liquidity rewards (docs/polymarket-api/pages/programs__liquidity-rewards.md): each incentivized
market pays `rate_per_day` (USD) to resting orders within `rewards_max_spread` cents of the
midpoint and of at least `rewards_min_size` shares. An order scores ((v - s) / v)^2 x size;
a maker's score is min(bid side, ask side) (single-sided counts / 3 when the mid is in
[0.10, 0.90]); the day's pool is shared in proportion to the scores, sampled every minute.

What this lens estimates, from a snapshot of the public reward list and the current books:
a hypothetical maker who rests `rewards_min_size` shares on both sides one tick inside the
max spread gets score S x size; the rest of the book is the competition (the mean of the
book's bid and ask scores, a rough stand-in for the sum of everyone's min). Share x rate =
reward per day, divided by the capital the two bids lock (size x (1 - 2 s)).

What it does not know: fills. A resting order near the mid gets filled when the price moves
through it, usually right before the move continues (adverse selection). The lens reports the
break-even: how many cents per filled share the reward can absorb, with fills guessed from
the 24 h volume and our share of the depth. Treat it as an upper bound on the reward and a
crude guess on the cost.

Holding rewards: a documented 5% a year on the value of positions in eligible markets
(`holdingRewardsEnabled`), sampled hourly; variable and at Polymarket's discretion.

Collect a snapshot (read-only):  uv run --frozen python -m pmidas.explorer.lenses.rewards
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from pmidas.explorer.lenses.base import LensResult, StrategyCard
from pmidas.explorer.stats import Estimate
from pmidas.fsutil import write_json_atomic
from pmidas.models import OrderBook
from pmidas.paths import REPORTS_DIR

SCANS_DIR = REPORTS_DIR / "scans"
SINGLE_SIDED_DIVISOR = 3.0  # "c" in the docs
HOLDING_APR = 0.05


@dataclass(frozen=True)
class RewardMarket:
    condition_id: str
    question: str
    yes_token: str
    rate_per_day: float
    max_spread_c: float
    min_size: float
    volume_24h: float
    end_date: str | None


def parse_reward_market(row: Mapping[str, Any], today: str) -> RewardMarket | None:
    rate = sum(float(c.get("rate_per_day") or 0) for c in row.get("rewards_config") or ()
               if (c.get("start_date") or "") <= today <= (c.get("end_date") or "9999"))
    tokens = [t for t in row.get("tokens") or () if str(t.get("outcome", "")).lower() == "yes"] or (
        row.get("tokens") or [None])[:1]
    if rate <= 0 or not tokens or tokens[0] is None:
        return None
    return RewardMarket(str(row.get("condition_id") or ""), str(row.get("question") or ""),
                        str(tokens[0].get("token_id") or ""), rate, float(row.get("rewards_max_spread") or 0),
                        float(row.get("rewards_min_size") or 0), float(row.get("volume_24hr") or 0),
                        row.get("end_date"))


def side_scores(book: OrderBook, mid: float, v: float, min_size: float) -> tuple[float, float]:
    """(bid score, ask score) of the whole book: sum of ((v - s) / v)^2 x size over levels within
    v of the mid and of at least min_size (a level can hold several small orders: approximate)."""
    def score(levels: Sequence[Any], sign: float) -> float:
        out = 0.0
        for lvl in levels:
            s = sign * (mid - lvl.price)
            if s < v and lvl.size >= min_size:
                out += ((v - max(s, 0.0)) / v) ** 2 * lvl.size
        return out

    return score(book.bids, 1.0), score(book.asks, -1.0)


def evaluate(m: RewardMarket, book: OrderBook) -> dict[str, Any] | None:
    mid = book.mid
    if mid is None or m.max_spread_c <= 0 or m.min_size <= 0:
        return None
    v = m.max_spread_c / 100.0
    tick = book.tick_size or 0.01
    s = max(v - tick, tick) if v > 2 * tick else v / 2  # one tick inside the max spread
    if not (0.10 <= mid <= 0.90):
        s = min(s, v / 2)
    bid_q, ask_q = side_scores(book, mid, v, m.min_size)
    competition = (bid_q + ask_q) / 2.0
    mine = ((v - s) / v) ** 2 * m.min_size
    share = mine / (competition + mine)
    reward_day = m.rate_per_day * share
    capital = m.min_size * max(1.0 - 2 * s, 0.01)
    depth = sum(lvl.size for lvl in book.bids if mid - lvl.price < v) + sum(
        lvl.size for lvl in book.asks if lvl.price - mid < v)
    fills = 0.5 * (m.volume_24h / max(mid, 0.01)) * m.min_size / (depth + 2 * m.min_size)
    return {"condition_id": m.condition_id, "question": m.question[:140], "rate_per_day": m.rate_per_day,
            "mid": mid, "max_spread_c": m.max_spread_c, "min_size": m.min_size, "competition_score": competition,
            "my_score": mine, "share": share, "reward_day_usd": reward_day, "capital_usd": capital,
            "reward_per_dollar_day": reward_day / capital, "apr_simple": 365 * reward_day / capital,
            "fills_per_day_guess": fills, "breakeven_cents_per_fill": 100 * reward_day / fills if fills > 0 else None,
            "volume_24h": m.volume_24h, "end_date": m.end_date}


# ------------------------------------------------------------------------------- collection


def collect(out: Path | None = None, *, max_pages: int = 20, safety: float = 0.2) -> Path:
    """Public reward list + current books + holding-reward eligibility sample -> JSON."""
    from pmidas.venue.clob import ClobClient
    from pmidas.venue.gamma import GammaClient, MarketFilter
    from pmidas.venue.http import CLOB_URL, HttpClient, RateLimiter

    now = datetime.now(UTC)
    today = now.date().isoformat()
    out = out or SCANS_DIR / f"rewards_{now:%Y%m%dT%H%M}Z.json"
    with HttpClient(limiter=RateLimiter(safety=safety)) as http:
        rows: list[dict[str, Any]] = []
        cursor = None
        for _ in range(max_pages):
            params = {"order_by": "rate_per_day", "position": "DESC", "page_size": 500, "next_cursor": cursor}
            body = http.get_json(f"{CLOB_URL}/rewards/markets/multi", params) or {}
            rows.extend(body.get("data") or [])
            cursor = body.get("next_cursor")
            if not cursor or cursor == "LTE=" or not body.get("data"):
                break
        markets = [m for m in (parse_reward_market(r, today) for r in rows) if m]
        books = ClobClient(http).books([m.yes_token for m in markets])
        evals = [e for m in markets if (b := books.get(m.yes_token)) and (e := evaluate(m, b))]
        gamma = GammaClient(http)
        holding = total = 0
        cur = None
        for _ in range(10):  # 1000 liquid open markets is enough to estimate the eligible share
            page = gamma.markets_page(MarketFilter(closed=False, liquidity_min=10_000, include_tag=False), cur)
            total += len(page.markets)
            holding += sum(bool(m.raw.get("holdingRewardsEnabled")) for m in page.markets)
            cur = page.next_cursor
            if not cur:
                break
    write_json_atomic(out, {"generated_at": now.isoformat(), "reward_markets": len(rows), "with_rate": len(markets),
                            "evaluated": evals, "holding_sample": {"markets": total, "eligible": holding}})
    return out


def latest_snapshot(folder: Path = SCANS_DIR) -> Path | None:
    files = sorted(folder.glob("rewards_*.json"))
    return files[-1] if files else None


# ------------------------------------------------------------------------------------ lens


def analyze(snap: Mapping[str, Any], top: int = 20, min_rate: float = 1.0) -> LensResult:
    """Cards from a snapshot. Markets where no resting order qualifies at all ("vacíos") are kept
    apart: in theory the first maker takes the whole pool, in practice the snapshot is one
    instant and these are mostly mention or event markets that jump at once."""
    ev_all = [e for e in snap.get("evaluated", []) if e["rate_per_day"] >= min_rate]
    when = str(snap.get("generated_at", ""))[:10]
    empty = [e for e in ev_all if e["competition_score"] < e["min_size"]]
    ev = [e for e in ev_all if e["competition_score"] >= e["min_size"]]
    ev.sort(key=lambda e: -e["reward_per_dollar_day"])
    best = ev[:top]
    cards: list[StrategyCard] = []
    if best:
        rpd = np.array([e["reward_per_dollar_day"] for e in best])
        be = [e["breakeven_cents_per_fill"] for e in best if e["breakeven_cents_per_fill"] is not None]
        # n = 0: an estimate from one snapshot of books, with no measured fills or payouts.
        est = Estimate(float(np.median(rpd)), float(np.quantile(rpd, 0.1)), float(np.quantile(rpd, 0.9)), 0)
        cards.append(StrategyCard(
            lens="recompensas", name="recompensas.liquidez_poca_competencia",
            title="Premios de liquidez en mercados con poca competencia",
            description=(f"Hoja posible (maker): en los {top} mercados con más premio por dólar y al menos un "
                         "competidor, dejar rewards_min_size acciones compradas a ambos lados, un tick dentro del "
                         "spread máximo, y recotizar cuando el medio se mueve. Ventaja = premio diario estimado / "
                         "capital bloqueado, ANTES de la selección adversa de los llenados. El premio por mercado es "
                         "fijo: más capital en el mismo mercado reparte el mismo pozo."),
            edge_per_dollar=est, events=len(best), trades=0, hold_days_median=1.0,
            annualized_return=Estimate(365 * est.value, 365 * est.ci_low, 365 * est.ci_high, est.n),
            worst_case=("un movimiento de noticias que llena la orden y sigue de largo: pérdida de varios "
                        "centavos por acción, no acotada por el premio"),
            max_drawdown=None, capacity_usd_per_day=float(sum(e["capital_usd"] for e in best)),
            speed_dependence="alta", period=(when, when), verdict="dudosa",
            caveats=("Estimación, no medición: no hay llenados ni pagos observados (n = 0).",
                     "Foto de un momento: la competencia cambia minuto a minuto.",
                     "El rango de la ventaja es el p10-p90 entre esos mercados, no un intervalo de confianza.",
                     "La competencia se aproxima con la profundidad del libro; el premio real puede ser menor.",
                     f"Punto de equilibrio mediano: {np.median(be):.1f} centavos por acción llenada." if be else
                     "Sin estimación de llenados.",
                     f"Premio diario total de esos {len(best)} mercados con el tamaño mínimo: "
                     f"{sum(e['reward_day_usd'] for e in best):.0f} USD; más tamaño en el mismo mercado reparte "
                     "el mismo pozo.",
                     "Sin cotizar a ambos lados con un mid fuera de [0.10, 0.90] no se cobra nada."),
            details={"markets": [{k: e[k] for k in ("question", "rate_per_day", "reward_day_usd", "capital_usd",
                                                    "breakeven_cents_per_fill")} for e in best[:10]],
                     "empty_markets": len(empty), "empty_pool_usd_day": float(sum(e["rate_per_day"] for e in empty))},
        ))
    # The holding reward is a documented program yield, not a measured edge: it goes to the
    # tables, not to the cards, so it never competes with measured strategies in the ranking.
    hs = snap.get("holding_sample") or {}
    holding = [{"programa": "premio por tenencia", "tasa_anual_documentada": HOLDING_APR,
                "mercados_muestreados": hs.get("markets", 0), "mercados_elegibles": hs.get("eligible", 0),
                "medido": False,
                "nota": ("Mantener posiciones en mercados con holdingRewardsEnabled. Un set completo (SÍ + NO) vale "
                         "~1 USD pase lo que pase: si cuenta como valor de posiciones, rendiría la tasa sin riesgo de "
                         "precio. Sin verificar: es una hipótesis por comprobar, no un hecho. Tasa variable y "
                         "discrecional; sin datos públicos de pagos por wallet.")}] if hs.get("markets") else []
    day = [e["reward_day_usd"] for e in best]
    rpd_all = [e["reward_per_dollar_day"] for e in ev]
    answer = (f"Foto del {when}: {snap.get('with_rate', 0)} mercados con premio de liquidez activo; en "
              f"{len(empty)} ninguna orden calificaba en ese instante (pozo teórico de "
              f"{sum(e['rate_per_day'] for e in empty):,.0f} USD/día, tratado aparte). Entre los {len(ev)} con "
              f"competencia, el premio estimado por dólar bloqueado y por día tiene mediana "
              f"{100 * np.median(rpd_all) if rpd_all else float('nan'):.2f} %; en los {len(best)} mejores, un maker "
              f"con el tamaño mínimo cobraría {np.median(day) if day else float('nan'):.1f} USD/día por mercado "
              f"(mediana) sobre ~{np.median([e['capital_usd'] for e in best]) if best else float('nan'):.0f} USD, "
              "antes de pérdidas por llenados adversos. Exige recotizar rápido: dependencia de velocidad alta. "
              f"Premio por tenencia: 5 % anual documentado en {hs.get('eligible', 0)} de {hs.get('markets', 0)} "
              "mercados líquidos muestreados.")
    return LensResult(lens="recompensas", question=LENS.question, answer=answer, cards=tuple(cards),
                      tables={"mejores": best, "vacios": empty[:50], "tenencia": holding},
                      caveats=("Estimación de una foto; no es un backtest.",
                               "Los llenados se adivinan con el volumen de 24 h."))


class RewardsLens:
    name = "recompensas"
    question = "¿Cuánto podría ganar un participante pasivo con los premios de liquidez y de tenencia?"

    def run(self, store: Any, **params: Any) -> LensResult:
        path = Path(params["rewards_json"]) if params.get("rewards_json") else latest_snapshot()
        if path is None:
            if not params.get("live"):
                return LensResult(lens=self.name, question=self.question,
                                  answer="Sin foto de premios: corre python -m pmidas.explorer.lenses.rewards")
            path = collect()
        snap = json.loads(path.read_text(encoding="utf-8"))
        return analyze(snap, top=int(params.get("top", 20)))


LENS = RewardsLens()

if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    saved = collect()
    print(f"Foto de premios guardada en {saved}")
    print(analyze(json.loads(saved.read_text(encoding="utf-8"))).answer)
