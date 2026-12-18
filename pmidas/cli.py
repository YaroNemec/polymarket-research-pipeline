"""Command line: pmidas run | loop | status | kill | unkill | explore | oracle. Output in Spanish.

    pmidas run                  dry run on a virtual account: reads public data, prints the exact plan
    pmidas run --paper          paper trading against real books (state/paper.json)
    pmidas run --paper --dry    the plan the paper account would execute, without simulating it
    pmidas run --live           REAL money: needs PMIDAS_LIVE=1 in the environment, keys and SAFETY_*
    pmidas run --live --dry     reads the real account and prints the exact plan, sends nothing
    pmidas loop --every 15m [--paper|--live]
    pmidas status [--live]
    pmidas kill [--motivo TEXTO] / pmidas unkill
    pmidas explore ...          the explorer (pmidas/explorer/cli.py)
    pmidas oracle ...           the oracles and their forecast journal (pmidas/oracles/cli.py)

Global options go before the command: `pmidas --log-file logs/run.log -v run --paper`.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, TextIO

from pmidas.config import ConfigError, Settings, describe_safety, load_settings, parse_duration
from pmidas.core.runner import (EXIT_BUSY, EXIT_CONFIG, EXIT_FAIL, EXIT_OK, RunDeps, default_market_data,
                                make_broker, run_locked, run_loop, run_once)
from pmidas.fsutil import read_json, write_text_atomic

log = logging.getLogger("pmidas")
Out = Callable[[str], None]

# Replaced in tests with a factory of fakes; the real one imports pmidas.venue.polymarket lazily.
market_data_factory: Callable[[Settings], object] = default_market_data


class Printer:
    """print() plus the same line in the log file, through ONE handle so lines stay in order."""

    def __init__(self, stream: TextIO | None):
        self.stream = stream

    def __call__(self, line: str) -> None:
        print(line, flush=True)
        if self.stream is not None:
            self.stream.write(line + "\n")
            self.stream.flush()


class _Tee(io.TextIOBase):
    """Delegated commands print(); with --log-file their lines also land in the log."""

    def __init__(self, *streams: TextIO) -> None:
        self.streams = streams

    def write(self, s: str) -> int:
        for st in self.streams:
            st.write(s)
        return len(s)

    def flush(self) -> None:
        for st in self.streams:
            st.flush()


def _utf8_stdio() -> None:
    # Accents and arrows must not crash a run whose output goes to a file on a cp1252 machine.
    for s in (sys.stdout, sys.stderr):
        if isinstance(s, io.TextIOWrapper):
            try:
                s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except (ValueError, OSError):
                pass


def _setup_logging(verbose: bool, stream: TextIO | None) -> None:
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_pmidas", False):
            root.removeHandler(h)
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.INFO if verbose else logging.WARNING)
    console.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    console._pmidas = True  # type: ignore[attr-defined]
    root.addHandler(console)
    if stream is not None:
        fh = logging.StreamHandler(stream)
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        fh._pmidas = True  # type: ignore[attr-defined]
        root.addHandler(fh)
    root.setLevel(logging.INFO)


def _config_or_explain(out: Out) -> Settings | None:
    settings = load_settings()
    for w in settings.warnings:
        out(f"aviso: {w}")
    if not settings.ok:
        out("NO se opera: la configuración tiene problemas")
        for p in settings.problems:
            out(f"  x {p}")
        out("Revisa .env (copia de .env_example) y config/pmidas.toml; docs/OPERAR.md explica cada valor.")
        return None
    return settings


# ------------------------------------------------------------------------------------- run


def _account(args: argparse.Namespace, settings: Settings) -> tuple[str, bool]:
    if args.live:
        return "live", bool(args.dry)
    if args.paper:
        return "paper", bool(args.dry)
    if settings.default_mode == "paper":
        return "paper", bool(args.dry)
    return "virtual", True


def _one_run(args: argparse.Namespace, out: Out, md_factory: Callable[[Settings], object] | None = None) -> int:
    """One locked run. `md_factory` lets the loop reuse one market-data client (and its cache)."""
    settings = _config_or_explain(out)
    if settings is None:
        return EXIT_CONFIG
    account, dry = _account(args, settings)
    if account == "live" and not settings.live_armed:
        out("NO se opera: --live pide dinero real y falta PMIDAS_LIVE=1 en el entorno de este proceso.")
        out("  (PMIDAS_LIVE en .env no cuenta, a propósito). Sin enviar nada: pmidas run --paper --dry")
        return EXIT_CONFIG

    def body() -> int:
        from pmidas.core.journal import Journal
        from pmidas.stratia.registry import build_strategies

        own_md = md_factory is None
        md = None
        try:
            strategies = build_strategies(settings, mode="live" if account == "live" else account)
            md = (md_factory or market_data_factory)(settings)
            broker = make_broker(settings, md, account=account, dry=dry)  # type: ignore[arg-type]
        except ConfigError as e:
            out("NO se opera: la configuración de estrategias tiene problemas")
            for p in e.problems:
                out(f"  x {p}")
            return EXIT_CONFIG
        except Exception as e:  # noqa: BLE001 - LiveNotArmed, missing keys, unreadable paper state...
            out(f"NO se opera: {type(e).__name__}: {e}")
            if own_md:
                _close(md)
            return EXIT_CONFIG if type(e).__name__ in ("LiveNotArmed", "LiveConfigError") else EXIT_FAIL
        journal = Journal(settings.paths.journal)
        try:
            deps = RunDeps(settings, md, broker, strategies, journal, account, dry, out)  # type: ignore[arg-type]
            return run_once(deps).exit_code
        finally:
            journal.close()
            _close(broker)
            if own_md:
                _close(md)

    return run_locked(settings, body, out)


def _close(obj: object) -> None:
    close = getattr(obj, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - closing must never hide the run's own result
            log.exception("Error al cerrar %s", type(obj).__name__)


def cmd_run(args: argparse.Namespace, out: Out) -> int:
    return _one_run(args, out)


def cmd_loop(args: argparse.Namespace, out: Out) -> int:
    settings = _config_or_explain(out)
    if settings is None:
        return EXIT_CONFIG
    try:
        every = parse_duration(args.every or settings.loop.every)
    except ValueError as e:
        out(str(e))
        return EXIT_CONFIG
    out(f"bucle: una corrida cada {every} (Ctrl+C para salir)")
    shared: dict[str, object] = {}

    def md_once(s: Settings) -> object:
        if "md" not in shared:
            shared["md"] = market_data_factory(s)
        return shared["md"]

    try:
        return run_loop(every, lambda: _one_run(args, out, md_once), out=out, max_runs=args.max_runs)
    except KeyboardInterrupt:
        out("bucle detenido a pedido (Ctrl+C)")
        return EXIT_OK
    finally:
        if "md" in shared:
            _close(shared["md"])


# ---------------------------------------------------------------------------------- status


def _show_report(out: Out, path: Path, title: str) -> None:
    from pmidas.core.report import summary_line

    if not path.exists():
        out(f"  {title}: todavía no hay ({path.name})")
        return
    try:
        rep = read_json(path)
    except (OSError, ValueError) as e:
        out(f"  {title}: {path.name} ilegible ({e})")
        return
    out(f"  {title}: {summary_line(rep)}")
    for e in rep.get("errors", [])[:10]:
        out(f"    error: {e}")
    for w in rep.get("warnings", [])[:10]:
        out(f"    aviso: {w}")
    if rep.get("halt"):
        out(f"    detenida: {(rep.get('risk') or {}).get('reason') or rep.get('kill')}")


def _show_portfolio(out: Out, pf_dict: dict) -> None:
    out(f"    efectivo ${pf_dict['cash_usd']:.2f} (libre ${pf_dict['free_cash_usd']:.2f}) · "
        f"equity ${pf_dict.get('equity_usd', pf_dict['cash_usd']):.2f}")
    for p in pf_dict["positions"]:
        out(f"    posición {p['token_id'][:20]} {p['shares']:g} acc @ {p['avg_price']:.4f}")
    for o in pf_dict["open_orders"]:
        out(f"    orden {o['order_id']} {o['side']} {o['shares']:g} @ {o['price']:g} {o['token_id'][:20]} "
            f"{o.get('strategy') or '(ajena)'}")


def cmd_status(args: argparse.Namespace, out: Out) -> int:
    settings = load_settings()
    paths = settings.paths
    out("=== pmidas · estado ===")
    if settings.ok and settings.safety:
        out(f"  configuración: OK · topes: {describe_safety(settings.safety)}")
    else:
        out("  configuración: CON PROBLEMAS (no se opera)")
        for p in settings.problems:
            out(f"    x {p}")
    for name, path in (("KILL", paths.kill_file), ("HALT", paths.halt_file)):
        text = path.read_text(encoding="utf-8").strip() if path.exists() else ""
        out(f"  {name}: {'ACTIVO · ' + (text or '(sin motivo)') if path.exists() else 'no'}")
    out(f"  modo real: {'ARMADO (PMIDAS_LIVE=1 en este entorno)' if settings.live_armed else 'no armado'}")
    _show_report(out, paths.last_run, "última corrida (paper/live)")
    _show_report(out, paths.last_dry_run, "último dry-run")
    if paths.paper_state.exists():
        try:
            from pmidas.venue.ledger import Ledger

            data = read_json(paths.paper_state)
            pf = Ledger.from_dict(data["ledger"]).portfolio(datetime.now(timezone.utc))
            out(f"  cartera de papel (state/paper.json, actualizada {data.get('updated_utc', '?')}; "
                f"capital inicial ${data.get('initial_cash', 0):.2f}; posiciones a precio de entrada):")
            from pmidas.core.report import portfolio_dict

            _show_portfolio(out, portfolio_dict(pf, pf.equity_usd({})))
        except Exception as e:  # noqa: BLE001
            out(f"  cartera de papel: state/paper.json ilegible ({type(e).__name__}: {e})")
    if paths.journal.exists():
        from pmidas.core.journal import Journal

        with Journal(paths.journal) as j:
            runs = j.last_runs(5)
        if runs:
            out("  últimas corridas (journal):")
            for r in runs:
                state = "ok" if r["ok"] else ("en curso" if r["ok"] is None else f"código {r['exit_code']}")
                out(f"    {r['started_utc']} {r['mode']:<10} {state}  {r['run_id']}")
    if args.live:
        return _status_live(settings, out)
    return EXIT_OK


def _status_live(settings: Settings, out: Out) -> int:
    if not settings.live_armed:
        out("  cuenta real: para leerla hace falta PMIDAS_LIVE=1 en el entorno (no se envía nada)")
        return EXIT_CONFIG
    from pmidas.core.report import portfolio_dict
    from pmidas.venue.live import LiveBroker, LiveCredentials

    try:
        broker = LiveBroker(LiveCredentials.from_secrets(settings.secrets))
        try:
            pf = broker.portfolio()
            out("  cuenta REAL (solo lectura; posiciones a precio de entrada):")
            _show_portfolio(out, portfolio_dict(pf, pf.equity_usd({})))
            for w in broker.preflight():
                out(f"    aviso: {w}")
        finally:
            broker.close()
    except Exception as e:  # noqa: BLE001
        out(f"  cuenta real: no se pudo leer ({type(e).__name__}: {e})")
        return EXIT_FAIL
    return EXIT_OK


# ------------------------------------------------------------------------------ kill/unkill


def cmd_kill(args: argparse.Namespace, out: Out) -> int:
    paths = load_settings().paths
    paths.ensure()
    reason = args.motivo or "parada manual"
    write_text_atomic(paths.kill_file, f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {reason}\n")
    out(f"KILL activado ({paths.kill_file}).")
    out("  Cada corrida, en vez de operar, cancelará todas las órdenes abiertas de la cuenta.")
    out("  Las posiciones NO se venden solas: ciérralas a mano en polymarket.com si hace falta.")
    out("  Para volver a operar: pmidas unkill")
    return EXIT_OK


def cmd_unkill(args: argparse.Namespace, out: Out) -> int:
    paths = load_settings().paths
    removed = []
    for path in (paths.kill_file, paths.halt_file):
        if path.exists():
            path.unlink()
            removed.append(path.name)
    out(f"Se quitaron: {', '.join(removed)}. La próxima corrida opera normalmente." if removed
        else "No había KILL ni HALT activos.")
    return EXIT_OK


# --------------------------------------------------------------------------------- explore


# Commands with a CLI of their own: everything after the command name goes to its main().
DELEGATED = {"explore": "pmidas.explorer.cli", "oracle": "pmidas.oracles.cli"}
_DELEGATED_ES = {"explore": "El explorador", "oracle": "El módulo de oráculos"}


def cmd_delegated(command: str, argv: list[str], out: Out) -> int:
    module = DELEGATED[command]
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as e:
        if e.name == module:
            out(f"{_DELEGATED_ES[command]} todavía no está disponible: falta {module.replace('.', '/')}.py.")
            return EXIT_CONFIG
        raise
    stream = getattr(out, "stream", None)
    if stream is None:
        return int(mod.main(argv) or 0)
    with contextlib.redirect_stdout(_Tee(sys.stdout, stream)):
        return int(mod.main(argv) or 0)


def cmd_explore(argv: list[str], out: Out) -> int:
    return cmd_delegated("explore", argv, out)


# ------------------------------------------------------------------------------------ main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pmidas", description="Midas para Polymarket: opera con guardas.")
    p.add_argument("--log-file", type=Path, help="además de la pantalla, agrega la salida a este archivo")
    p.add_argument("-v", "--verbose", action="store_true", help="muestra los logs INFO en la consola")
    sub = p.add_subparsers(dest="cmd")

    def mode_flags(sp: argparse.ArgumentParser) -> None:
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--paper", action="store_true", help="cuenta de papel (simulada contra libros reales)")
        g.add_argument("--live", action="store_true", help="cuenta REAL (exige PMIDAS_LIVE=1)")
        sp.add_argument("--dry", action="store_true", help="no envía nada: imprime el plan exacto")

    r = sub.add_parser("run", help="una corrida")
    mode_flags(r)
    r.set_defaults(func=cmd_run)
    lp = sub.add_parser("loop", help="una corrida cada N minutos")
    mode_flags(lp)
    lp.add_argument("--every", help="cada cuánto: 15m, 1h, 90s (por defecto [loop] every)")
    lp.add_argument("--max-runs", type=int, default=None, help=argparse.SUPPRESS)
    lp.set_defaults(func=cmd_loop)
    st = sub.add_parser("status", help="cartera, órdenes y última corrida")
    st.add_argument("--live", action="store_true", help="lee también la cuenta real (exige PMIDAS_LIVE=1)")
    st.set_defaults(func=cmd_status)
    k = sub.add_parser("kill", help="parada de emergencia: no opera y cancela las órdenes abiertas")
    k.add_argument("--motivo", help="texto que queda en state/KILL")
    k.set_defaults(func=cmd_kill)
    u = sub.add_parser("unkill", help="quita KILL y HALT")
    u.set_defaults(func=cmd_unkill)
    sub.add_parser("explore", help="el explorador de mercados y estrategias (no opera)")
    sub.add_parser("oracle", help="oráculos: pronósticos con datos de afuera, medidos contra el mercado (no opera)")
    return p


def _split_explore(argv: list[str]) -> tuple[list[str], list[str], str] | None:
    """(global options, the command's own args, command) for a DELEGATED command, else None."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--log-file":
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return (argv[:i], argv[i + 1:], a) if a in DELEGATED else None
    return None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _utf8_stdio()
    parser = build_parser()
    split = _split_explore(argv)
    args = parser.parse_args(split[0] + [split[2]] if split else argv)
    stream: TextIO | None = None
    if args.log_file:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        stream = open(args.log_file, "a", encoding="utf-8")
    try:
        _setup_logging(args.verbose, stream)
        out = Printer(stream)
        if split is not None:
            return cmd_delegated(split[2], split[1], out)
        if not getattr(args, "func", None):
            parser.print_help()
            return EXIT_CONFIG
        return int(args.func(args, out))
    finally:
        if stream is not None:
            logging.getLogger().handlers = [h for h in logging.getLogger().handlers
                                            if not getattr(h, "_pmidas", False) or h.stream is not stream]
            stream.close()


__all__ = ["main", "EXIT_OK", "EXIT_FAIL", "EXIT_CONFIG", "EXIT_BUSY"]
