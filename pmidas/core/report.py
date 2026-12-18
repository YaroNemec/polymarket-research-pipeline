"""The run report: `logs/last_run.json` (machine-readable) and the lines the CLI prints.

`last_run.json` is what monitoring reads: `ok`, `exit_code`, `errors` (something failed),
`warnings` (structural: a token that cannot trade with the current caps, foreign orders...),
`halt` (a guard stopped the run), the exact plan, the risk verdict and every result.
"""

from __future__ import annotations

from typing import Any, Sequence

from pmidas.core.executor import Execution
from pmidas.core.planner import Plan
from pmidas.core.reconciler import ReconcileReport
from pmidas.core.risk import RiskOutcome
from pmidas.models import PlannedOrder, Portfolio


def _order(o: PlannedOrder) -> dict[str, Any]:
    return {"token_id": o.token_id, "condition_id": o.condition_id, "side": o.side, "price": o.price,
            "shares": o.shares, "usd": round(o.notional_usd, 4), "post_only": o.post_only,
            "tif": o.time_in_force, "strategy": o.strategy}


def portfolio_dict(pf: Portfolio, equity_usd: float) -> dict[str, Any]:
    return {
        "cash_usd": round(pf.cash_usd, 4), "free_cash_usd": round(pf.free_cash_usd, 4),
        "equity_usd": round(equity_usd, 4),
        "positions": [{"token_id": p.token_id, "condition_id": p.condition_id, "shares": p.shares,
                       "avg_price": p.avg_price} for p in pf.positions.values()],
        "open_orders": [{"order_id": o.order_id, "token_id": o.token_id, "side": o.side, "price": o.price,
                         "shares": o.shares, "strategy": o.strategy} for o in pf.open_orders],
    }


def plan_dict(plan: Plan) -> list[dict[str, Any]]:
    return [{"token_id": lg.token_id, "condition_id": lg.condition_id, "action": lg.action, "reason": lg.reason,
             "current_shares": lg.current_shares, "target_shares": lg.target_shares,
             "orders": [_order(o) for o in lg.orders], "cancels": list(lg.cancels), "warning": lg.warning}
            for lg in plan.legs]


def risk_dict(r: RiskOutcome) -> dict[str, Any]:
    return {
        "halt": r.verdict.halt, "reason": r.verdict.reason, "equity_usd": round(r.equity_usd, 4),
        "drawdown_pct": round(r.drawdown_pct, 3), "daily_pnl_usd": round(r.daily_pnl_usd, 4),
        "peak_equity_usd": r.state.peak_equity, "allowed": [_order(o) for o in r.verdict.allowed],
        "blocked": [{**_order(o), "why": why} for o, why in r.verdict.blocked], "notes": list(r.notes),
    }


def execution_dict(ex: Execution) -> dict[str, Any]:
    return {
        "sent": ex.sent,
        "cancels": [{"order_id": c.order_id, "ok": c.ok, "error": c.error} for c in ex.cancels],
        "orders": [{**_order(r.order), "ok": r.ok, "order_id": r.order_id, "status": r.status,
                    "filled_shares": r.filled_shares, "error": r.error} for r in ex.orders],
    }


def reconcile_dict(rec: ReconcileReport) -> dict[str, Any]:
    return {"orphan_orders": [o.order_id for o in rec.orphan_orders],
            "unexpected_positions": [p.token_id for p in rec.unexpected_positions]}


def risk_lines(r: RiskOutcome) -> list[str]:
    v = r.verdict
    lines = [f"    equity ${r.equity_usd:.2f} · pico ${(r.state.peak_equity or 0):.2f} · drawdown "
             f"{r.drawdown_pct:.1f}% · resultado del día ${r.daily_pnl_usd:+.2f}"]
    if v.halt:
        lines.append(f"    DETENIDO: {v.reason}")
        return lines
    lines.append(f"    permitidas {len(v.allowed)} · bloqueadas {len(v.blocked)}")
    for o, why in v.blocked:
        lines.append(f"      bloqueada {o.side} {o.shares:g} @ {o.price:g} {o.token_id[:16]}: {why}")
    for note in r.notes:
        lines.append(f"      {note}")
    return lines


def summary_line(report: dict[str, Any]) -> str:
    ex = report.get("execution") or {}
    risk = report.get("risk") or {}
    blocked = len(risk.get("blocked", []))
    state = "OK" if report.get("ok") else "CON PROBLEMAS"
    eq = risk.get("equity_usd")
    eq_txt = f" · equity ${eq:.2f}" if isinstance(eq, (int, float)) else ""
    if report.get("dry"):
        what = f"{len(risk.get('allowed', []))} orden(es) en el plan, no enviadas"
    else:
        orders = ex.get("orders", [])
        what = f"{len(orders)} orden(es) enviadas ({sum(1 for o in orders if o.get('ok'))} ok)"
    return f"{report.get('started_utc', '?')} · {report.get('mode', '?')} · {state} · {what} · {blocked} bloqueadas{eq_txt}"


def warnings_of(plan: Plan | None, rec: ReconcileReport | None, extra: Sequence[str]) -> list[str]:
    out = list(extra)
    if plan is not None:
        out += plan.warnings
    if rec is not None:
        out += rec.lines()
    return out
