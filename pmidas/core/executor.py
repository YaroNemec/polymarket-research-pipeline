"""Send what risk allowed: cancels first, then each order on its own.

The lesson from Midas for Binance (2026-07-07): one exception in the first order aborted the
whole run and the remaining legs were never even looked at. Here every cancel and every order
runs in its own try: a failure is recorded with its reason and the rest continue. The run
ends with ok=False and the process exits non-zero, so the scheduler marks it as failed.

Order of operations
1. Cancels: they release cash and stop stale quotes before new ones go out.
2. Sells, then buys (the plan already comes in that order).
3. Last line of defence: an order above the per-order cap is never sent, whatever upstream did.

In dry mode nothing reaches the broker at all.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Sequence

from pmidas.models import OrderResult, PlannedOrder
from pmidas.venue.base import Broker

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CancelResult:
    order_id: str
    ok: bool
    error: str = ""


@dataclass(frozen=True, slots=True)
class Execution:
    cancels: tuple[CancelResult, ...] = ()
    orders: tuple[OrderResult, ...] = ()
    sent: bool = False  # False in dry mode: nothing reached the broker

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.cancels) and all(o.ok for o in self.orders)

    @property
    def failures(self) -> list[str]:
        out = [f"cancelar {c.order_id}: {c.error}" for c in self.cancels if not c.ok]
        out += [f"{o.order.side} {o.order.shares:g} @ {o.order.price:g} {o.order.token_id}: {o.error}"
                for o in self.orders if not o.ok]
        return out


def _describe(o: PlannedOrder) -> str:
    return f"{o.side} {o.shares:,.2f} @ {o.price:g} (${o.notional_usd:.2f}) {o.token_id[:16]}"


def execute(
    broker: Broker,
    cancels: Sequence[str],
    orders: Sequence[PlannedOrder],
    *,
    dry: bool,
    max_order_usd: float,
    out: Callable[[str], None] = print,
) -> Execution:
    if dry:
        return Execution(sent=False)

    cancel_results: list[CancelResult] = []
    for oid in cancels:
        try:
            ok = bool(broker.cancel(oid))
            err = "" if ok else "el venue no la canceló (¿ya llenada, vencida o inexistente?)"
        except Exception as e:  # noqa: BLE001 - isolate every cancel
            ok, err = False, f"{type(e).__name__}: {e}"
            log.exception("Falló la cancelación de %s", oid)
        cancel_results.append(CancelResult(oid, ok, err))
        out(f"    cancelar {oid} {'OK' if ok else 'FALLÓ: ' + err}")

    results: list[OrderResult] = []
    for o in sorted(orders, key=lambda x: x.side != "SELL"):
        if o.notional_usd > max_order_usd + 1e-6:
            r = OrderResult(o, ok=False, status="blocked", error="supera el tope por orden; no se envió")
        else:
            try:
                r = broker.place(o)
            except Exception as e:  # noqa: BLE001 - network or bug: record it, the rest continue
                log.exception("Falló el envío de %s", _describe(o))
                r = OrderResult(o, ok=False, status="error", error=f"{type(e).__name__}: {e}")
        results.append(r)
        if r.ok:
            fill = f", llenadas {r.filled_shares:g}" if r.filled_shares else ""
            out(f"    {_describe(o)} OK -> {r.order_id} ({r.status}{fill})")
        else:
            out(f"    {_describe(o)} FALLÓ: {r.error} (las demás siguen)")
    return Execution(tuple(cancel_results), tuple(results), sent=True)
