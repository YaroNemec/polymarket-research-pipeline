"""Settings: keys and SAFETY_* caps from `.env`, strategies and parameters from `config/pmidas.toml`.

Why two files: `.env` holds secrets and the hard money caps (never in git); the TOML holds what
changes often (which leaves run, their parameters and budgets) and has no secrets.

Safety rules enforced here
- Every SAFETY_* cap must be present and sane, or `Settings.require_valid()` refuses to start
  and lists, in Spanish, what to fix. This applies to every mode: the dry run prints the exact
  plan live would send, and that plan depends on the caps.
- `PMIDAS_LIVE` is read ONLY from the process environment, never from `.env`: a copied `.env`
  must not be able to arm real trading by itself. Live also needs `--live` on the command line.
- Secrets live in `Secrets`, whose repr never shows a value.
"""

from __future__ import annotations

import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping

from pmidas import paths as _paths

LIVE_ENV = "PMIDAS_LIVE"
HOME_ENV = "PMIDAS_HOME"

# Above these the configuration is treated as a typo, not as a decision.
ABSURD_ORDER_USD = 10_000.0
ABSURD_TOTAL_USD = 1_000_000.0
ABSURD_ORDERS_PER_RUN = 500


class ConfigError(Exception):
    """The configuration is incomplete or absurd: nothing may trade."""

    def __init__(self, problems: tuple[str, ...]):
        super().__init__("; ".join(problems))
        self.problems = problems


# ------------------------------------------------------------------------------------- safety


@dataclass(frozen=True, slots=True)
class SafetyLimits:
    max_order_usd: float  # notional of one order
    max_market_usd: float  # exposure in one condition
    max_event_usd: float  # exposure in one event (all its markets)
    max_total_usd: float  # all open exposure
    max_daily_loss_usd: float  # equity drop since the first run of the UTC day
    max_drawdown_pct: float  # equity drop from the peak, in percent
    max_orders_per_run: int
    min_edge: float  # required edge per share after fees, a floor over every leaf


# env var -> (field, what it is, in the user's language)
SAFETY_VARS: dict[str, tuple[str, str]] = {
    "SAFETY_MAX_ORDER_USD": ("max_order_usd", "tope por orden en USD"),
    "SAFETY_MAX_MARKET_USD": ("max_market_usd", "tope por mercado en USD"),
    "SAFETY_MAX_EVENT_USD": ("max_event_usd", "tope por evento en USD"),
    "SAFETY_MAX_TOTAL_USD": ("max_total_usd", "tope de exposición total en USD"),
    "SAFETY_MAX_DAILY_LOSS_USD": ("max_daily_loss_usd", "pérdida máxima diaria en USD"),
    "SAFETY_MAX_DRAWDOWN_PCT": ("max_drawdown_pct", "drawdown máximo en % desde el pico"),
    "SAFETY_MAX_ORDERS_PER_RUN": ("max_orders_per_run", "órdenes máximas por corrida"),
    "SAFETY_MIN_EDGE": ("min_edge", "ventaja mínima por acción, después de comisiones"),
}


def parse_safety(values: Mapping[str, str]) -> tuple[SafetyLimits | None, list[str]]:
    """Parse and validate the SAFETY_* caps. Returns (limits or None, problems in Spanish)."""
    problems: list[str] = []
    parsed: dict[str, float] = {}
    for var, (fld, what) in SAFETY_VARS.items():
        raw = (values.get(var) or "").strip()
        if not raw:
            problems.append(f"falta {var} ({what}) en .env")
            continue
        try:
            num = float(raw)
        except ValueError:
            problems.append(f"{var}={raw!r} no es un número ({what})")
            continue
        if not math.isfinite(num):
            problems.append(f"{var}={raw!r} no es un número finito ({what})")
            continue
        parsed[fld] = num
    if problems:
        return None, problems

    usd = ("max_order_usd", "max_market_usd", "max_event_usd", "max_total_usd", "max_daily_loss_usd")
    name = {fld: var for var, (fld, _) in SAFETY_VARS.items()}
    for fld in usd:
        if parsed[fld] <= 0:
            problems.append(f"{name[fld]} debe ser mayor que 0 (vale {parsed[fld]:g})")
    o, m, e, t = (parsed[k] for k in ("max_order_usd", "max_market_usd", "max_event_usd", "max_total_usd"))
    if o > m:
        problems.append(f"SAFETY_MAX_ORDER_USD ({o:g}) no puede superar SAFETY_MAX_MARKET_USD ({m:g})")
    if m > e:
        problems.append(f"SAFETY_MAX_MARKET_USD ({m:g}) no puede superar SAFETY_MAX_EVENT_USD ({e:g})")
    if e > t:
        problems.append(f"SAFETY_MAX_EVENT_USD ({e:g}) no puede superar SAFETY_MAX_TOTAL_USD ({t:g})")
    if parsed["max_daily_loss_usd"] > t:
        problems.append(
            f"SAFETY_MAX_DAILY_LOSS_USD ({parsed['max_daily_loss_usd']:g}) no puede superar "
            f"SAFETY_MAX_TOTAL_USD ({t:g})"
        )
    if o > ABSURD_ORDER_USD:
        problems.append(f"SAFETY_MAX_ORDER_USD={o:g} es absurdo (máximo admitido {ABSURD_ORDER_USD:g})")
    if t > ABSURD_TOTAL_USD:
        problems.append(f"SAFETY_MAX_TOTAL_USD={t:g} es absurdo (máximo admitido {ABSURD_TOTAL_USD:g})")
    dd = parsed["max_drawdown_pct"]
    if not 0 < dd < 100:
        problems.append(f"SAFETY_MAX_DRAWDOWN_PCT debe estar entre 0 y 100, sin incluirlos (vale {dd:g})")
    n = parsed["max_orders_per_run"]
    if n != int(n) or not 1 <= n <= ABSURD_ORDERS_PER_RUN:
        problems.append(
            f"SAFETY_MAX_ORDERS_PER_RUN debe ser un entero entre 1 y {ABSURD_ORDERS_PER_RUN} (vale {n:g})"
        )
    edge = parsed["min_edge"]
    if not 0 < edge < 0.5:
        problems.append(
            f"SAFETY_MIN_EDGE se mide en dólares por acción y debe estar entre 0 y 0.5, sin incluirlos "
            f"(vale {edge:g}; por ejemplo 0.02 = 2 centavos)"
        )
    if problems:
        return None, problems
    return SafetyLimits(**{**parsed, "max_orders_per_run": int(n)}), []


# --------------------------------------------------------------------------- TOML sections


@dataclass(frozen=True, slots=True)
class RiskConfig:
    max_book_age_s: float = 120.0  # an older book is stale: no orders on that token
    min_minutes_to_close: float = 30.0  # no new buys in markets that end sooner
    max_clock_skew_s: float = 300.0  # venue clock vs local clock; more = bad data


@dataclass(frozen=True, slots=True)
class PlannerConfig:
    price_policy: str = "improve"  # "improve" = one tick better than the best quote; "join" = at it
    reprice_ticks: int = 1  # keep a resting order if it is within N ticks of the wanted price
    order_ttl_minutes: float = 0.0  # 0 = GTC; > 0 = GTD that expires after N minutes
    post_only: bool = True  # maker only: no fees and no latency race


@dataclass(frozen=True, slots=True)
class PaperConfig:
    initial_cash_usd: float = 1000.0  # paper account and the virtual account of the plain dry run


@dataclass(frozen=True, slots=True)
class LoopConfig:
    every: str = "15m"


@dataclass(frozen=True, slots=True)
class DataConfig:
    # Server-side filters of the market universe (0 = no filter). Listing every open market
    # takes minutes, so a floor here makes each run much faster.
    min_volume_usd: float = 0.0
    min_liquidity_usd: float = 0.0
    universe_ttl_s: float = 300.0  # how long `pmidas loop` reuses the universe it listed


@dataclass(frozen=True, slots=True)
class ReconcileConfig:
    cancel_orphans: bool = False  # orders pmidas did not place: report only by default


@dataclass(frozen=True, slots=True)
class Paths:
    """Every file the system reads or writes, derived from one root (PMIDAS_HOME or the repo)."""

    root: Path

    @property
    def env_file(self) -> Path:
        return self.root / ".env"

    @property
    def config_file(self) -> Path:
        return self.root / "config" / "pmidas.toml"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def journal(self) -> Path:
        return self.state_dir / "journal.sqlite"

    @property
    def paper_state(self) -> Path:
        return self.state_dir / "paper.json"

    @property
    def kill_file(self) -> Path:
        return self.state_dir / "KILL"

    @property
    def halt_file(self) -> Path:
        return self.state_dir / "HALT"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "run.lock"

    @property
    def last_run(self) -> Path:
        return self.logs_dir / "last_run.json"

    @property
    def last_dry_run(self) -> Path:
        return self.logs_dir / "last_dry_run.json"

    def risk_state(self, mode: str) -> Path:
        """Peak and daily equity, one file per account (paper and live have different money)."""
        return self.state_dir / f"risk_state.{mode}.json"

    def ensure(self) -> None:
        for d in (self.state_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)


class Secrets:
    """Wallet keys from `.env`. The repr never shows a value, so logging a Settings is safe."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, str]):
        self._values = {k: v for k, v in values.items() if v}

    def get(self, key: str, default: str | None = None) -> str | None:
        return self._values.get(key, default)

    def has(self, key: str) -> bool:
        return bool(self._values.get(key))

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._values))

    def __repr__(self) -> str:
        return f"Secrets(<{len(self._values)} valores ocultos>)"

    __str__ = __repr__


SECRET_PREFIXES = ("POLYMARKET_",)


@dataclass(frozen=True)
class Settings:
    paths: Paths
    safety: SafetyLimits | None
    risk: RiskConfig = RiskConfig()
    planner: PlannerConfig = PlannerConfig()
    paper: PaperConfig = PaperConfig()
    loop: LoopConfig = LoopConfig()
    reconcile: ReconcileConfig = ReconcileConfig()
    data: DataConfig = DataConfig()
    trunk: Mapping[str, Any] = field(default_factory=dict)
    leaves: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    default_mode: str = "dry"
    live_armed: bool = False
    secrets: Secrets = field(default_factory=lambda: Secrets({}), repr=False)
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems and self.safety is not None

    def require_valid(self) -> SafetyLimits:
        if self.problems or self.safety is None:
            raise ConfigError(self.problems or ("faltan los topes SAFETY_*",))
        return self.safety


# ----------------------------------------------------------------------------------- loading


_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*$", re.IGNORECASE)


def parse_duration(text: str | int | float) -> timedelta:
    """'90s', '15m', '1h', '1d', '2w'; a bare number means minutes."""
    if isinstance(text, (int, float)):
        return timedelta(minutes=float(text))
    m = _DURATION.match(str(text))
    if not m:
        raise ValueError(f"duración inválida: {text!r} (usa por ejemplo 90s, 15m, 1h)")
    value, unit = float(m.group(1)), (m.group(2) or "m").lower()
    return {"s": timedelta(seconds=value), "m": timedelta(minutes=value),
            "h": timedelta(hours=value), "d": timedelta(days=value), "w": timedelta(weeks=value)}[unit]


def _section(data: Mapping[str, Any], name: str, cls: type, problems: list[str]):
    """Build a config dataclass from one TOML table, checking names and types."""
    raw = data.get(name, {})
    if not isinstance(raw, dict):
        problems.append(f"[{name}] en pmidas.toml debe ser una tabla")
        return cls()
    defaults = cls()
    kwargs: dict[str, Any] = {}
    for key, value in raw.items():
        if not hasattr(defaults, key):
            problems.append(f"[{name}] {key}: opción desconocida en pmidas.toml")
            continue
        want = type(getattr(defaults, key))
        if want is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, want) or (want is not bool and isinstance(value, bool)):
            problems.append(f"[{name}] {key}: se esperaba {want.__name__}, llegó {value!r}")
            continue
        kwargs[key] = value
    return cls(**kwargs)


def _check_sections(planner: PlannerConfig, risk: RiskConfig, paper: PaperConfig, loop: LoopConfig) -> list[str]:
    problems: list[str] = []
    if planner.price_policy not in ("improve", "join"):
        problems.append(f"[planner] price_policy debe ser 'improve' o 'join' (vale {planner.price_policy!r})")
    if planner.reprice_ticks < 0:
        problems.append("[planner] reprice_ticks no puede ser negativo")
    if planner.order_ttl_minutes and planner.order_ttl_minutes < 5:
        problems.append("[planner] order_ttl_minutes debe ser 0 (GTC) o al menos 5 (Polymarket exige >3 min)")
    if risk.max_book_age_s <= 0 or risk.min_minutes_to_close < 0 or risk.max_clock_skew_s <= 0:
        problems.append("[risk] max_book_age_s y max_clock_skew_s deben ser > 0 y min_minutes_to_close >= 0")
    if paper.initial_cash_usd <= 0:
        problems.append("[paper] initial_cash_usd debe ser mayor que 0")
    try:
        if parse_duration(loop.every) < timedelta(minutes=1):
            problems.append("[loop] every debe ser de al menos 1 minuto")
    except ValueError as e:
        problems.append(f"[loop] {e}")
    return problems


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    from dotenv import dotenv_values  # local import: the pure modules never need it

    return {k: v for k, v in dotenv_values(path, encoding="utf-8").items() if v is not None}


def load_settings(root: Path | None = None, environ: Mapping[str, str] | None = None) -> Settings:
    """Read `.env` and `config/pmidas.toml`. Never raises for bad content: see `problems`."""
    environ = os.environ if environ is None else environ
    if root is None:
        root = Path(environ[HOME_ENV]) if environ.get(HOME_ENV) else _paths.ROOT
    p = Paths(Path(root))
    problems: list[str] = []
    warnings: list[str] = []

    try:
        file_env = _read_env_file(p.env_file)
    except Exception as e:  # unreadable .env: report without echoing its content
        file_env = {}
        problems.append(f"no se pudo leer .env ({type(e).__name__})")
    if not p.env_file.exists():
        warnings.append("no hay .env: copia .env_example a .env y completa los topes SAFETY_*")
    if LIVE_ENV in file_env:
        warnings.append(
            "PMIDAS_LIVE en .env se ignora a propósito: el modo real se arma solo desde el entorno "
            "del proceso (y además con --live)"
        )
    own = {k: v for k, v in environ.items() if k.startswith(("SAFETY_", "PMIDAS_", *SECRET_PREFIXES))}
    merged = {**file_env, **own}  # the process environment wins over the file

    safety, safety_problems = parse_safety(merged)
    problems += safety_problems

    data: dict[str, Any] = {}
    if not p.config_file.exists():
        problems.append(f"falta {p.config_file.relative_to(p.root)} (hay un ejemplo en el repositorio)")
    else:
        try:
            with open(p.config_file, "rb") as f:
                data = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError) as e:
            problems.append(f"config/pmidas.toml no se puede leer: {e}")

    risk = _section(data, "risk", RiskConfig, problems)
    planner = _section(data, "planner", PlannerConfig, problems)
    paper = _section(data, "paper", PaperConfig, problems)
    loop = _section(data, "loop", LoopConfig, problems)
    reconcile = _section(data, "reconcile", ReconcileConfig, problems)
    data_cfg = _section(data, "data", DataConfig, problems)
    if data_cfg.min_volume_usd < 0 or data_cfg.min_liquidity_usd < 0 or data_cfg.universe_ttl_s < 0:
        problems.append("[data] los filtros y universe_ttl_s no pueden ser negativos")
    known = {"risk", "planner", "paper", "loop", "reconcile", "data", "trunk", "leaves"}
    for name in sorted(set(data) - known):
        problems.append(f"[{name}]: sección desconocida en pmidas.toml")
    problems += _check_sections(planner, risk, paper, loop)

    trunk = data.get("trunk", {"name": "kelly"})
    if not isinstance(trunk, dict):
        problems.append("[trunk] en pmidas.toml debe ser una tabla")
        trunk = {"name": "kelly"}
    leaves = data.get("leaves", {})
    if not isinstance(leaves, dict) or not all(isinstance(v, dict) for v in leaves.values()):
        problems.append("[leaves.<nombre>] en pmidas.toml: cada hoja debe ser una tabla")
        leaves = {}

    mode = (merged.get("PMIDAS_MODE") or "dry").strip().lower()
    if mode == "live":
        problems.append("PMIDAS_MODE=live no se admite: el modo real se pide con PMIDAS_LIVE=1 y --live")
        mode = "dry"
    elif mode not in ("dry", "paper"):
        problems.append(f"PMIDAS_MODE debe ser dry o paper (vale {mode!r})")
        mode = "dry"

    secrets = Secrets({k: v for k, v in merged.items() if k.startswith(SECRET_PREFIXES)})
    return Settings(
        paths=p, safety=safety, risk=risk, planner=planner, paper=paper, loop=loop,
        reconcile=reconcile, data=data_cfg, trunk=trunk, leaves=leaves, default_mode=mode,
        live_armed=environ.get(LIVE_ENV) == "1", secrets=secrets,
        problems=tuple(problems), warnings=tuple(warnings),
    )


def describe_safety(s: SafetyLimits) -> str:
    """One line with every cap, for the CLI header and `pmidas status`."""
    return (
        f"orden ${s.max_order_usd:g} · mercado ${s.max_market_usd:g} · evento ${s.max_event_usd:g} · "
        f"total ${s.max_total_usd:g} · pérdida diaria ${s.max_daily_loss_usd:g} · "
        f"drawdown {s.max_drawdown_pct:g}% · {s.max_orders_per_run} órdenes/corrida · "
        f"ventaja >= {s.min_edge:g}"
    )
