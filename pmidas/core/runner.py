"""One complete run (docs/ARQUITECTURA.md, "Una corrida"), the loop, and the run lock.

Like `scripts/rp_hmm.py` in Midas for Binance:
- dry run by default: it reads everything and prints the EXACT plan, and sends nothing;
- data guards: an empty universe, no books or a skewed clock mean no trading today;
- `logs/last_run.json` written atomically after paper and live runs (a dry run writes
  `logs/last_dry_run.json` and never overwrites the report of the last real run);
- exit code: 0 ok, 1 something failed or a guard stopped the run, 2 bad configuration,
  3 another run holds the lock. The scheduler marks non-zero runs as failed.

Accounts: "virtual" (dry run from scratch with the paper starting cash), "paper"
(state/paper.json) and "live" (the real account through the SDK). `dry=True` sends nothing
whatever the account; dry runs against paper or live read that account as it is.
"""

from __future__ import annotations

import importlib
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from pmidas.config import ConfigError, Settings
from pmidas.core.executor import Execution, execute
from pmidas.core.exposure import equity
from pmidas.core.journal import Journal, new_run_id, write_last_run
from pmidas.core.planner import Plan, PlannerParams, build_plan, format_plan
from pmidas.core.reconciler import ReconcileReport, reconcile, tag_open_orders
from pmidas.core.report import (execution_dict, plan_dict, portfolio_dict, reconcile_dict, risk_dict,
                                risk_lines, warnings_of)
from pmidas.core.risk import (RiskLimits, RiskState, evaluate, fair_by_token, load_state, paused_cancels,
                               read_switch, save_state)
from pmidas.fsutil import write_text_atomic
from pmidas.models import Forecast, Market, Signal, Snapshot
from pmidas.stratia.registry import Strategies, build_strategies, make_budget
from pmidas.venue.base import Broker, MarketData

log = logging.getLogger(__name__)

EXIT_OK, EXIT_FAIL, EXIT_CONFIG, EXIT_BUSY = 0, 1, 2, 3
ACCOUNT_LABEL = {
    "virtual": "cuenta virtual (sin claves)",
    "paper": "cuenta de PAPEL (state/paper.json)",
    "live": "cuenta REAL",
}


@dataclass
class RunDeps:
    settings: Settings
    market_data: MarketData
    broker: Broker
    strategies: Strategies
    journal: Journal
    account: str  # virtual | paper | live
    dry: bool  # True: nothing is sent
    out: Callable[[str], None] = print
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)  # local clock, for the skew check


@dataclass(frozen=True)
class RunOutcome:
    run_id: str
    ok: bool
    exit_code: int
    report: dict[str, Any] = field(default_factory=dict)


def run_label(account: str, dry: bool) -> str:
    if account == "virtual":
        return "dry"
    return f"dry-{account}" if dry else account


def data_problems(*, venue_now: datetime, local_now: datetime, n_markets: int, n_tokens: int,
                  n_books: int, max_skew_s: float) -> list[str]:
    """Reasons NOT to trade with what was read (empty = fine). Pure."""
    out: list[str] = []
    if n_markets == 0:
        out.append("el universo de mercados operables llegó vacío (¿API caída o filtro roto?)")
    if n_tokens > 0 and n_books == 0:
        out.append(f"se pidieron {n_tokens} libros y no llegó ninguno")
    skew = abs((venue_now - local_now).total_seconds())
    if skew > max_skew_s:
        out.append(f"el reloj del venue y el local difieren {skew:.0f} s (máximo {max_skew_s:.0f} s)")
    return out


def _collect_markets(deps: RunDeps, universe: list[Market], now: datetime, errors: list[str]) -> dict[str, Market]:
    selected: dict[str, Market] = {}
    for leaf in deps.strategies.leaves:
        try:
            chosen = leaf.select(universe, now)
        except Exception as e:  # noqa: BLE001 - one broken leaf must not stop the others
            log.exception("La hoja %s falló en select()", leaf.name)
            errors.append(f"hoja {leaf.name}: select() falló ({type(e).__name__}: {e})")
            continue
        for m in chosen:
            selected.setdefault(m.condition_id, m)
    return selected


def _load_forecasts(deps: RunDeps, now: datetime, errors: list[str]) -> tuple[Forecast, ...]:
    """Fresh forecasts of the oracles some leaf trades (a leaf names them in `forecast_oracles`),
    from the oracle journal in the state directory. Unreadable journal = no forecasts, noted."""
    names = sorted({str(n) for leaf in deps.strategies.leaves for n in (getattr(leaf, "forecast_oracles", ()) or ())})
    if not names:
        return ()
    try:
        from pmidas.oracles.journal import OracleJournal

        with OracleJournal(deps.settings.paths.state_dir / "oracle_journal.sqlite") as j:
            return j.fresh(now, names)
    except Exception as e:  # noqa: BLE001 - a broken journal must not stop the other leaves
        log.exception("No se pudieron leer los pronósticos de los oráculos")
        errors.append(f"oráculos: no se pudieron leer los pronósticos ({type(e).__name__}: {e})")
        return ()


def _collect_signals(deps: RunDeps, snap: Snapshot, errors: list[str]) -> list[Signal]:
    out: list[Signal] = []
    for leaf in deps.strategies.leaves:
        try:
            out += leaf.signals(snap)
        except Exception as e:  # noqa: BLE001
            log.exception("La hoja %s falló en signals()", leaf.name)
            errors.append(f"hoja {leaf.name}: signals() falló ({type(e).__name__}: {e})")
    return out


def run_once(deps: RunDeps) -> RunOutcome:
    """Read, decide, guard, send (unless dry), record. Never raises for venue or data trouble."""
    s, out, md, broker, journal = deps.settings, deps.out, deps.market_data, deps.broker, deps.journal
    safety = s.require_valid()
    paths = s.paths
    started = datetime.now(timezone.utc)
    label = run_label(deps.account, deps.dry)
    run_id = new_run_id(label, started)
    errors: list[str] = []
    report: dict[str, Any] = {"run_id": run_id, "mode": label, "account": deps.account, "dry": deps.dry,
                              "ok": False, "exit_code": EXIT_FAIL, "started_utc": started.isoformat(timespec="seconds"),
                              "errors": errors, "problems": [], "warnings": [], "halt": False}
    extra_warnings = list(s.warnings) + list(deps.strategies.warnings)
    plan: Plan | None = None
    rec: ReconcileReport | None = None
    journal.start_run(run_id, label, started)
    what = "DRY-RUN, no se opera" if deps.dry else ("REAL, dinero de verdad" if deps.account == "live" else "PAPEL, simulado")
    out(f"=== pmidas · {run_id} · {what} · {ACCOUNT_LABEL[deps.account]} ===")
    exit_code = EXIT_FAIL
    try:
        kill, halt = read_switch(paths.kill_file), read_switch(paths.halt_file)
        if kill is not None:
            exit_code = _kill_run(deps, kill, report)
            return RunOutcome(run_id, exit_code == EXIT_OK, exit_code, report)

        preflight = getattr(broker, "preflight", None)
        if callable(preflight) and deps.account == "live":
            extra_warnings += preflight()

        now = md.now()
        universe = md.markets()
        selected = _collect_markets(deps, universe, now, errors)
        pf_raw = broker.portfolio()
        modes = (deps.account,)  # paper and live never vouch for each other's orders
        known = journal.known_orders(modes)
        rec = reconcile(pf_raw, known, journal.traded_tokens(modes))
        pf = tag_open_orders(pf_raw, known)

        by_cid = {m.condition_id: m for m in universe}
        markets = dict(selected)
        forecasts = _load_forecasts(deps, now, errors)
        wanted = ({p.condition_id for p in pf.positions.values()} | {o.condition_id for o in pf.open_orders}
                  | {f.condition_id for f in forecasts})
        for cid in sorted(wanted - set(markets)):
            m = by_cid.get(cid) or md.market(cid)
            if m is not None:
                markets[cid] = m
        tokens = sorted({t for m in markets.values() for t in m.token_ids} | set(pf.positions)
                        | {o.token_id for o in pf.open_orders})
        books = md.books(tokens) if tokens else {}
        snap = Snapshot(now=now, markets=markets, books=books, portfolio=pf, forecasts=forecasts)
        eq0 = equity(snap)
        journal.record_portfolio(run_id, "before", pf, eq0)
        report["portfolio_before"] = portfolio_dict(pf, eq0)
        out(f"  datos: {len(universe)} mercados operables · {len(selected)} elegidos por las hojas · "
            f"{len(books)}/{len(tokens)} libros · reloj del venue {now:%Y-%m-%d %H:%M} UTC")
        out(f"  cuenta: efectivo ${pf.cash_usd:.2f} (libre ${pf.free_cash_usd:.2f}) · {len(pf.positions)} "
            f"posición(es) · {len(pf.open_orders)} orden(es) abierta(s) · equity ${eq0:.2f}")
        for ev in getattr(broker, "events", None) or getattr(getattr(broker, "inner", None), "events", None) or []:
            out(f"    papel: {ev}")

        problems = data_problems(venue_now=now, local_now=deps.clock(), n_markets=len(universe),
                                 n_tokens=len(tokens), n_books=len(books), max_skew_s=s.risk.max_clock_skew_s)
        report["problems"] = problems
        if problems:
            out("  NO se opera: los datos son dudosos")
            for p in problems:
                out(f"    x {p}")
            return RunOutcome(run_id, False, EXIT_FAIL, report)

        signals = _collect_signals(deps, snap, errors)
        journal.record_signals(run_id, signals)
        budget = make_budget(s, deps.strategies.budgets, snap)
        targets = deps.strategies.trunk.targets(signals, snap, budget)
        journal.record_targets(run_id, targets)
        out(f"  señales: {len(signals)} · objetivos: {len(targets)}")

        ttl = timedelta(minutes=s.planner.order_ttl_minutes) if s.planner.order_ttl_minutes else None
        params = PlannerParams(max_order_usd=safety.max_order_usd, price_policy=s.planner.price_policy,  # type: ignore[arg-type]
                               reprice_ticks=s.planner.reprice_ticks, order_ttl=ttl, post_only=s.planner.post_only)
        plan = build_plan(targets, snap, params)
        journal.record_plan(run_id, plan.legs)
        report["plan"] = plan_dict(plan)
        out(f"  --- plan ({'DRY-RUN, no se opera' if deps.dry else 'se envía'}) ---")
        for line in format_plan(plan, snap):
            out(line)

        state_path = paths.risk_state(deps.account)
        state = RiskState() if deps.account == "virtual" else load_state(state_path)
        risk = evaluate(plan.orders, snap, limits=RiskLimits.from_settings(safety, s.risk), state=state,
                        fair=fair_by_token(signals), cancels=plan.cancels, halt=halt)
        journal.record_verdict(run_id, risk.verdict)
        report["risk"] = risk_dict(risk)
        report["halt"] = risk.verdict.halt
        out("  --- guardas ---")
        for line in risk_lines(risk):
            out(line)

        cancels = list(plan.cancels)
        if risk.verdict.halt:  # paused: stop adding exposure, keep the exits resting
            cancels = paused_cancels(pf)
        elif s.reconcile.cancel_orphans and rec.orphan_orders:
            cancels += [o.order_id for o in rec.orphan_orders if o.order_id not in cancels]
            out(f"  [reconcile] cancel_orphans = true: se cancelan {len(rec.orphan_orders)} orden(es) ajena(s)")
        if not deps.dry:
            out("  --- ejecución ---")
            if not cancels and not risk.verdict.allowed:
                out("    nada que enviar")
        ex = execute(broker, cancels, risk.verdict.allowed, dry=deps.dry, max_order_usd=safety.max_order_usd, out=out)
        journal.record_execution(run_id, ex)
        report["execution"] = execution_dict(ex)
        errors += ex.failures

        if not deps.dry:
            save_state(state_path, risk.state, now=now)
            if risk.write_halt:
                write_text_atomic(paths.halt_file, f"{now.isoformat(timespec='seconds')} {risk.write_halt}\n")
                out(f"  se escribió {paths.halt_file.name}: {risk.write_halt}")
            if ex.sent and (ex.orders or ex.cancels):
                after = broker.portfolio()
                report["portfolio_after"] = portfolio_dict(after, equity(Snapshot(now, markets, books, after)))
                journal.record_portfolio(run_id, "after", after, report["portfolio_after"]["equity_usd"])
        ok = not errors and not risk.verdict.halt
        exit_code = EXIT_OK if ok else EXIT_FAIL
        return RunOutcome(run_id, ok, exit_code, report)
    except ConfigError as e:
        errors += list(e.problems)
        exit_code = EXIT_CONFIG
        return RunOutcome(run_id, False, exit_code, report)
    except Exception as e:  # noqa: BLE001 - record it, exit non-zero; the traceback goes to the log
        log.exception("La corrida %s falló", run_id)
        errors.append(f"{type(e).__name__}: {e}")
        exit_code = EXIT_FAIL
        return RunOutcome(run_id, False, exit_code, report)
    finally:
        report["warnings"] = warnings_of(plan, rec, extra_warnings)
        if rec is not None:
            report["reconcile"] = reconcile_dict(rec)
        report["exit_code"] = exit_code
        report["ok"] = exit_code == EXIT_OK
        report["finished_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _finish(deps, run_id, report)


def _kill_run(deps: RunDeps, kill: str, report: dict[str, Any]) -> int:
    """KILL: no plan, no orders; cancel every open order on the account (in dry: list them)."""
    out = deps.out
    out(f"  KILL activo ({kill}): no se opera; se cancelan todas las órdenes abiertas")
    report["halt"] = True
    report["kill"] = kill
    pf = deps.broker.portfolio()
    ids = [o.order_id for o in pf.open_orders]
    for oid in ids if deps.dry else ():
        out(f"    cancelaría {oid}")
    ex: Execution = execute(deps.broker, ids, [], dry=deps.dry, max_order_usd=0.0, out=out)
    deps.journal.record_execution(report["run_id"], ex)
    report["execution"] = execution_dict(ex)
    report["errors"] += ex.failures
    return EXIT_OK if ex.ok else EXIT_FAIL


def _finish(deps: RunDeps, run_id: str, report: dict[str, Any]) -> None:
    paths = deps.settings.paths
    try:
        deps.journal.finish_run(run_id, datetime.now(timezone.utc), report["ok"], report["exit_code"],
                                {k: report.get(k) for k in ("mode", "errors", "problems", "warnings", "halt")})
    except Exception:  # noqa: BLE001
        log.exception("No se pudo cerrar la corrida en el journal")
    target = paths.last_dry_run if deps.dry else paths.last_run
    try:
        write_last_run(target, report)
    except OSError as e:
        deps.out(f"  (!) no se pudo escribir {target}: {e}")
    out = deps.out
    for w in report["warnings"]:
        out(f"  aviso: {w}")
    for e in report["errors"]:
        out(f"  error: {e}")
    out(f"  resultado: {'OK' if report['ok'] else 'CON PROBLEMAS'} (código {report['exit_code']}) · {target.name}")


# ------------------------------------------------------------------------ runtime wiring


def default_market_data(settings: Settings) -> MarketData:
    """The public-data adapter (pmidas/venue/polymarket.py), imported lazily."""
    try:
        mod = importlib.import_module("pmidas.venue.polymarket")
    except ModuleNotFoundError as e:
        if e.name == "pmidas.venue.polymarket":
            raise RuntimeError("falta pmidas/venue/polymarket.py (la capa de lectura de datos públicos)") from e
        raise
    factory = getattr(mod, "from_settings", None)
    if callable(factory):
        return factory(settings)
    d = settings.data
    return mod.PolymarketMarketData(
        min_volume_usd=d.min_volume_usd or None, min_liquidity_usd=d.min_liquidity_usd or None,
        universe_ttl_s=d.universe_ttl_s,
    )


def make_broker(settings: Settings, md: MarketData, *, account: str, dry: bool) -> Broker:
    from pmidas.venue.dry import DryBroker
    from pmidas.venue.paper import PaperBroker

    cash = settings.paper.initial_cash_usd
    if account == "virtual":
        return DryBroker(PaperBroker(md, state_path=None, initial_cash=cash, persist=False))
    if account == "paper":
        pb = PaperBroker(md, state_path=settings.paths.paper_state, initial_cash=cash, persist=not dry)
        return DryBroker(pb) if dry else pb
    if account == "live":
        from pmidas.venue.live import LiveBroker, LiveCredentials

        lb = LiveBroker(LiveCredentials.from_secrets(settings.secrets))
        return DryBroker(lb) if dry else lb
    raise ValueError(f"cuenta desconocida: {account}")


def run_locked(settings: Settings, fn: Callable[[], int], out: Callable[[str], None] = print) -> int:
    """Only one run at a time, on Windows and Linux (filelock; no fcntl)."""
    from filelock import FileLock, Timeout

    settings.paths.ensure()
    lock = FileLock(str(settings.paths.lock_file), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        out(f"otra corrida de pmidas está en curso ({settings.paths.lock_file}); esta no hace nada")
        return EXIT_BUSY
    try:
        return fn()
    finally:
        lock.release()


def run_loop(every: timedelta, run: Callable[[], int], *, out: Callable[[str], None] = print,
             max_runs: int | None = None, sleep: Callable[[float], None] = time.sleep,
             clock: Callable[[], float] = time.monotonic) -> int:
    """Call `run` every `every`, measured start to start. A failed run does not stop the loop."""
    n, last = 0, EXIT_OK
    while True:
        start = clock()
        try:
            last = run()
        except Exception:  # noqa: BLE001
            log.exception("La corrida del bucle falló")
            last = EXIT_FAIL
        n += 1
        if max_runs is not None and n >= max_runs:
            return last
        wait = max(every.total_seconds() - (clock() - start), 0.0)
        out(f"próxima corrida en {wait / 60:.1f} min (Ctrl+C para salir)")
        sleep(wait)
