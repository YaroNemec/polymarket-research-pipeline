"""Live READ-ONLY scans of current order books for structural mispricings.

Two families, both checked against the books at the time of the scan (never placing anything):

(a) negRisk events: exactly one outcome wins, so buying YES on every outcome pays 1 and buying
    NO on every outcome pays n - 1. If the best asks (plus taker fees) cost less than that, the
    set is underpriced. Augmented negRisk events (placeholders, an explicit "Other" whose meaning
    shrinks as placeholders get named) are NOT exhaustive: reported apart, never as riskless.
(b) Ladders: threshold markets of one event ("above 100k", "above 110k") must be monotone:
    P(> 110k) <= P(> 100k). If YES on the lower threshold plus NO on the higher one cost less
    than 1, the pair pays at least 1 whatever happens.

Repeating the scan every few minutes measures how long each opportunity lives: a gap that
lasts seconds needs a bot; one that lasts an hour does not.

    uv run --frozen python -m pmidas.explorer.scan --rounds 20 --every-minutes 2
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from pmidas.fsutil import write_json_atomic
from pmidas.models import EPS, Market, OrderBook
from pmidas.paths import REPORTS_DIR
from pmidas.venue.clob import ClobClient
from pmidas.venue.http import GAMMA_URL, HttpClient, RateLimiter
from pmidas.venue.parse import parse_market

log = logging.getLogger("pmidas.explorer.scan")

SCANS_DIR = REPORTS_DIR / "scans"
EVENTS_PAGE = 100


@dataclass(frozen=True)
class Group:
    """Markets that belong together: one negRisk event, or one ladder (same direction)."""

    kind: str  # negrisk | ladder_up | ladder_down
    event_id: str
    title: str
    markets: tuple[Market, ...]
    thresholds: tuple[float, ...] = ()
    exhaustive: bool = True
    note: str = ""


@dataclass(frozen=True)
class Opportunity:
    kind: str  # negrisk_yes | negrisk_no | ladder
    event_id: str
    title: str
    legs: tuple[str, ...]  # token ids bought
    cost_per_set: float  # sum of best asks
    fees_per_set: float
    payout_per_set: float  # guaranteed minimum
    edge_per_set: float  # payout - cost - fees
    size_sets: float  # sets available at the best levels
    exhaustive: bool
    note: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.kind}|{self.event_id}|{'+'.join(sorted(self.legs))}"


# ---------------------------------------------------------------------------- grouping (pure)

_NUM = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([kKmMbBtT](?![a-zA-Z]))?")
# Only explicit comparatives: "hit"/"reach" can go either way ("how low will X go?").
_UP = re.compile(r"\b(above|greater than|more than|higher than|at least|exceeds?)\b|↑|>", re.I)
_DOWN = re.compile(r"\b(below|less than|lower than|fewer than|under)\b|↓|<", re.I)
_TOKEN = re.compile(r"[$€]?\d[\d,]*(?:\.\d+)?\s*(?:[kKmMbBtT](?![a-zA-Z])|%)?")
_RANGE = re.compile(r"\bbetween\b|\d\s*[-–]\s*\$?\d", re.I)


def threshold(text: str) -> tuple[str, float] | None:
    """('up' | 'down', K) from a ladder label such as '↑ $120,000' or 'above 4.5%'; None for
    ranges, ambiguous or number-free labels."""
    if not text or _RANGE.search(text):
        return None
    up, down = bool(_UP.search(text)), bool(_DOWN.search(text))
    if up == down:
        return None
    m = _NUM.search(text.replace("$", ""))
    if not m:
        return None
    k = float(m.group(1).replace(",", ""))
    k *= {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}.get((m.group(2) or "").lower(), 1.0)
    return ("up" if up else "down", k)


def template(question: str) -> str:
    """The question with its numbers blanked: rungs of one ladder share it, different subjects
    ("Le Pen above 23%" vs "Zemmour above 7%") do not."""
    return _TOKEN.sub("#", question.strip().lower())


def _tradable(m: Market) -> bool:
    return m.active and not m.closed and m.accepting_orders and len(m.outcomes) == 2


def groups_from_events(events: Sequence[Mapping[str, Any]]) -> list[Group]:
    out: list[Group] = []
    for ev in events:
        raws = ev.get("markets") or []
        eid, title = str(ev.get("id") or ""), str(ev.get("title") or "")
        markets = [(r, parse_market(r)) for r in raws]
        if ev.get("negRisk") or ev.get("enableNegRisk"):
            live = [m for r, m in markets if _tradable(m)]
            # Every outcome must be tradable now or already closed; one paused or not yet
            # deployed outcome makes the set incomplete.
            complete = all(_tradable(m) or m.closed for _, m in markets)
            if len(live) >= 2:
                augmented = bool(ev.get("negRiskAugmented")) or any(r.get("negRiskOther") for r, _ in markets)
                note = "aumentado: no exhaustivo" if augmented else ("" if complete else "faltan resultados operables")
                out.append(Group("negrisk", eid, title, tuple(live), exhaustive=complete and not augmented, note=note))
            continue
        ladders: dict[tuple[str, str], list[tuple[float, Market]]] = {}
        for r, m in markets:
            if not _tradable(m):
                continue
            th = threshold(m.question) or threshold(str(r.get("groupItemTitle") or ""))
            if th:
                ladders.setdefault((th[0], template(m.question)), []).append((th[1], m))
        for (direction, _), items in ladders.items():
            items.sort(key=lambda x: x[0])
            if len(items) >= 2 and len({k for k, _ in items}) == len(items):
                out.append(Group(f"ladder_{direction}", eid, title, tuple(m for _, m in items),
                                 tuple(k for k, _ in items)))
    return out


# -------------------------------------------------------------------------- evaluation (pure)


def _fee(m: Market, p: float) -> float:
    if m.fee_exponent not in (None, 1.0) and m.fee_rate is not None:
        return m.fee_rate * (p * (1 - p)) ** m.fee_exponent
    return m.fees.taker_fee(1.0, p)


def _ask(books: Mapping[str, OrderBook], token: str) -> tuple[float, float] | None:
    b = books.get(token)
    if b is None or not b.asks:
        return None
    return b.asks[0].price, b.asks[0].size


def evaluate_negrisk(g: Group, books: Mapping[str, OrderBook]) -> list[Opportunity]:
    out = []
    for side, idx, payout in (("negrisk_yes", 0, 1.0), ("negrisk_no", 1, float(len(g.markets) - 1))):
        legs = [(m, m.outcomes[idx].token_id, _ask(books, m.outcomes[idx].token_id)) for m in g.markets]
        if any(a is None for _, _, a in legs):
            continue
        cost = sum(a[0] for _, _, a in legs)  # type: ignore[index]
        fees = sum(_fee(m, a[0]) for m, _, a in legs)  # type: ignore[index]
        size = min(a[1] for _, _, a in legs)  # type: ignore[index]
        out.append(Opportunity(side, g.event_id, g.title, tuple(t for _, t, _ in legs), cost, fees, payout,
                               payout - cost - fees, size, g.exhaustive, g.note, {"outcomes": len(g.markets)}))
    return out


def evaluate_ladder(g: Group, books: Mapping[str, OrderBook]) -> list[Opportunity]:
    """Best violating pair: 'up' ladders buy YES(low K) + NO(high K); 'down' ladders buy
    YES(high K) + NO(low K). Either pair pays >= 1 in every state of the world."""
    best: Opportunity | None = None
    ms, ks = g.markets, g.thresholds
    for i in range(len(ms)):
        for j in range(i + 1, len(ms)):
            yes_m, no_m = (ms[i], ms[j]) if g.kind == "ladder_up" else (ms[j], ms[i])
            y, n = _ask(books, yes_m.outcomes[0].token_id), _ask(books, no_m.outcomes[1].token_id)
            if y is None or n is None:
                continue
            fees = _fee(yes_m, y[0]) + _fee(no_m, n[0])
            edge = 1.0 - y[0] - n[0] - fees
            if best is None or edge > best.edge_per_set:
                best = Opportunity("ladder", g.event_id, g.title, (yes_m.outcomes[0].token_id, no_m.outcomes[1].token_id),
                                   y[0] + n[0], fees, 1.0, edge, min(y[1], n[1]), True, g.kind,
                                   {"k_yes": ks[i] if g.kind == "ladder_up" else ks[j],
                                    "k_no": ks[j] if g.kind == "ladder_up" else ks[i],
                                    "yes_q": yes_m.question[:120], "no_q": no_m.question[:120]})
    return [best] if best else []


def evaluate(groups: Sequence[Group], books: Mapping[str, OrderBook], now: datetime | None = None) -> list[Opportunity]:
    """All opportunities, each with the days until its last leg is due to resolve and the edge
    annualized over that wait (capital is locked until then: 2c on a set due in two years is
    ~1 % a year)."""
    now = now or datetime.now(UTC)
    out: list[Opportunity] = []
    for g in groups:
        ends = [m.end_time for m in g.markets if m.end_time is not None]
        # Past its scheduled end and still open: waiting for resolution, wait unknown.
        days = (max(ends) - now).total_seconds() / 86400 if ends else None
        days = None if days is None or days <= 0 else max(days, 1.0)
        for o in evaluate_negrisk(g, books) if g.kind == "negrisk" else evaluate_ladder(g, books):
            o.extra["days_to_end"] = days
            o.extra["past_end"] = bool(ends) and days is None
            o.extra["edge_annualized"] = (o.edge_per_set / (o.cost_per_set + o.fees_per_set) * 365 / days
                                          if days and o.cost_per_set + o.fees_per_set > 0 else None)
            out.append(o)
    return out


def lifetimes(rounds: Sequence[tuple[datetime, Sequence[Opportunity]]], min_edge: float = 0.0) -> list[dict[str, Any]]:
    """How long each positive-edge opportunity stayed (consecutive rounds where it was seen)."""
    open_: dict[str, dict[str, Any]] = {}
    done: list[dict[str, Any]] = []
    for ts, opps in rounds:
        seen = {o.key: o for o in opps if o.edge_per_set > min_edge + EPS}
        for key in list(open_):
            if key not in seen:
                done.append(open_.pop(key))
        for key, o in seen.items():
            rec = open_.setdefault(key, {"key": key, "kind": o.kind, "title": o.title, "exhaustive": o.exhaustive,
                                         "note": o.note, "first": ts, "last": ts, "rounds": 0,
                                         "max_edge": o.edge_per_set, "max_size_sets": o.size_sets,
                                         "cost_per_set": o.cost_per_set, "days_to_end": o.extra.get("days_to_end"),
                                         "edge_annualized": o.extra.get("edge_annualized"), "open_at_end": False})
            rec["last"], rec["rounds"] = ts, rec["rounds"] + 1
            rec["max_edge"] = max(rec["max_edge"], o.edge_per_set)
            rec["max_size_sets"] = max(rec["max_size_sets"], o.size_sets)
    for rec in open_.values():
        rec["open_at_end"] = True
        done.append(rec)
    for rec in done:
        rec["minutes_seen"] = (rec["last"] - rec["first"]).total_seconds() / 60
        rec["first"], rec["last"] = rec["first"].isoformat(), rec["last"].isoformat()
    return sorted(done, key=lambda r: -r["max_edge"])


# ----------------------------------------------------------------------------------- I/O


def fetch_events(http: HttpClient, *, liquidity_min: float, max_pages: int) -> list[dict[str, Any]]:
    """Open events with their markets, from /events/keyset (offset paging stops at ~2000)."""
    events: list[dict[str, Any]] = []
    cursor = None
    for _ in range(max_pages):
        body = http.get_json(f"{GAMMA_URL}/events/keyset", {"closed": "false", "liquidity_min": liquidity_min,
                                                            "limit": EVENTS_PAGE, "after_cursor": cursor})
        body = body if isinstance(body, dict) else {}
        events.extend(body.get("events") or [])
        cursor = body.get("next_cursor")
        if not cursor:
            break
    return events


def _summary(opps: Sequence[Opportunity]) -> dict[str, Any]:
    pos = [o for o in opps if o.edge_per_set > EPS]
    ranked = sorted(pos, key=lambda o: -o.edge_per_set)
    return {"evaluated": len(opps), "positive": len(pos),
            "positive_exhaustive": len([o for o in pos if o.exhaustive]),
            "edge_usd_exhaustive": sum(o.edge_per_set * o.size_sets for o in pos if o.exhaustive),
            "best": [asdict(o) | {"key": o.key} for o in ranked[:15]],
            "best_exhaustive": [asdict(o) | {"key": o.key} for o in ranked if o.exhaustive][:30]}


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="python -m pmidas.explorer.scan",
                                description="Escaneo en vivo, solo lectura: negRisk y escaleras de umbrales.")
    p.add_argument("--rounds", type=int, default=1, help="rondas de libros (1)")
    p.add_argument("--every-minutes", type=float, default=2.0, help="minutos entre rondas (2)")
    p.add_argument("--liquidity-min", type=float, default=1000.0, help="liquidez mínima del evento en USD (1000)")
    p.add_argument("--max-pages", type=int, default=120, help="páginas de 100 eventos (120)")
    p.add_argument("--refresh-events-minutes", type=float, default=30.0, help="releer eventos cada N min (30)")
    p.add_argument("--safety", type=float, default=0.2)
    p.add_argument("--out", type=Path, default=None, help="archivo JSON (reports/scans/scan_<fecha>.json)")
    args = p.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    started = datetime.now(UTC)
    out = args.out or SCANS_DIR / f"scan_{started:%Y%m%dT%H%M}Z.json"
    http = HttpClient(limiter=RateLimiter(safety=args.safety))
    clob = ClobClient(http)
    rounds: list[tuple[datetime, list[Opportunity]]] = []
    summaries: list[dict[str, Any]] = []
    groups: list[Group] = []
    loaded_at = 0.0
    try:
        for r in range(args.rounds):
            t0 = time.monotonic()
            if not groups or t0 - loaded_at > args.refresh_events_minutes * 60:
                events = fetch_events(http, liquidity_min=args.liquidity_min, max_pages=args.max_pages)
                groups, loaded_at = groups_from_events(events), t0
                print(f"[{datetime.now():%H:%M:%S}] {len(events)} eventos; {len(groups)} grupos "
                      f"({sum(g.kind == 'negrisk' for g in groups)} negRisk, "
                      f"{sum(g.kind != 'negrisk' for g in groups)} escaleras)", flush=True)
            tokens = [o.token_id for g in groups for m in g.markets for o in m.outcomes]
            books = clob.books(tokens)
            now = datetime.now(UTC)
            opps = evaluate(groups, books, now)
            rounds.append((now, opps))
            s = _summary(opps) | {"round": r + 1, "at": now.isoformat(), "books": len(books)}
            summaries.append(s)
            print(f"[{datetime.now():%H:%M:%S}] ronda {r + 1}: {s['evaluated']} evaluadas, {s['positive']} con "
                  f"ventaja > 0 ({s['positive_exhaustive']} exhaustivas)", flush=True)
            write_json_atomic(out, {"generated_at": now.isoformat(), "started_at": started.isoformat(),
                                    "params": vars(args) | {"out": str(out)}, "rounds": summaries,
                                    "lifetimes": lifetimes(rounds)})
            wait = args.every_minutes * 60 - (time.monotonic() - t0)
            if r + 1 < args.rounds and wait > 0:
                time.sleep(wait)
    except KeyboardInterrupt:
        print("Interrumpido; lo hecho quedó guardado.")
    finally:
        http.close()
    print(f"Resultados en {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
