"""Builds the leaves and the trunk named in config/pmidas.toml.

Config shape
    [trunk]
    name = "kelly"            # module pmidas/stratia/trunks/<name>.py, with build(params, min_edge_floor=)
    kelly_fraction = 0.25 ...

    [leaves.<name>]           # module pmidas/stratia/leaves/<name>.py, with build(params) and VALIDATED
    enabled = true
    budget_usd = 200          # capital this leaf may commit (capped by SAFETY_MAX_TOTAL_USD)
    module = "..."            # optional: another import path
    <params of the leaf>

Live guard: a leaf whose module does not declare `VALIDATED = True` is refused in live mode.
Flipping that flag is a code change on purpose: it should follow a backtest in the explorer
and a season in paper, not a config edit at 2 a.m.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any, Mapping

from pmidas.config import ConfigError, Settings
from pmidas.core.exposure import equity
from pmidas.models import Snapshot
from pmidas.stratia.base import Budget, Leaf, Trunk

RESERVED = {"enabled", "budget_usd", "module"}


@dataclass(frozen=True)
class Strategies:
    leaves: tuple[Leaf, ...]
    budgets: Mapping[str, float]  # leaf name -> USD
    trunk: Trunk
    warnings: tuple[str, ...] = field(default=())


def _import(path: str, what: str):
    try:
        return importlib.import_module(path)
    except ModuleNotFoundError as e:
        raise ConfigError((f"{what}: no existe el módulo {path} ({e.name})",)) from e


def build_trunk(cfg: Mapping[str, Any], *, min_edge_floor: float) -> Trunk:
    name = str(cfg.get("name", "kelly"))
    mod = _import(str(cfg.get("module", f"pmidas.stratia.trunks.{name}")), f"[trunk] {name}")
    try:
        return mod.build(cfg, min_edge_floor=min_edge_floor)
    except (TypeError, ValueError) as e:
        raise ConfigError((f"[trunk] {name}: {e}",)) from e


def build_strategies(settings: Settings, *, mode: str) -> Strategies:
    """Enabled leaves (unvalidated ones dropped in live), their budgets and the trunk."""
    safety = settings.require_valid()
    problems: list[str] = []
    warnings: list[str] = []
    leaves: list[Leaf] = []
    budgets: dict[str, float] = {}
    for name, section in sorted(settings.leaves.items()):
        if not section.get("enabled", False):
            continue
        mod_path = str(section.get("module", f"pmidas.stratia.leaves.{name}"))
        try:
            mod = _import(mod_path, f"[leaves.{name}]")
        except ConfigError as e:
            problems += e.problems
            continue
        if mode == "live" and not getattr(mod, "VALIDATED", False):
            warnings.append(f"la hoja {name} no está validada (VALIDATED = False): no corre en modo live")
            continue
        params = {k: v for k, v in section.items() if k not in RESERVED}
        try:
            leaf = mod.build(params)
        except (TypeError, ValueError) as e:
            problems.append(f"[leaves.{name}]: {e}")
            continue
        if getattr(leaf, "name", None) != name:
            problems.append(f"[leaves.{name}]: la hoja se llama {getattr(leaf, 'name', None)!r}, no {name!r}")
            continue
        budget = section.get("budget_usd", 0.0)
        if not isinstance(budget, (int, float)) or isinstance(budget, bool) or budget < 0:
            problems.append(f"[leaves.{name}] budget_usd debe ser un número >= 0")
            continue
        if budget > safety.max_total_usd:
            warnings.append(f"[leaves.{name}] budget_usd ${budget:g} se recorta al tope total ${safety.max_total_usd:g}")
        budgets[name] = min(float(budget), safety.max_total_usd)
        leaves.append(leaf)
    try:
        trunk = build_trunk(settings.trunk, min_edge_floor=safety.min_edge)
    except ConfigError as e:
        problems += e.problems
        trunk = None  # type: ignore[assignment]
    if problems:
        raise ConfigError(tuple(problems))
    if not leaves:
        warnings.append("no hay hojas activas en config/pmidas.toml: la corrida no tendrá señales")
    return Strategies(tuple(leaves), budgets, trunk, tuple(warnings))


def make_budget(settings: Settings, budgets: Mapping[str, float], snap: Snapshot) -> Budget:
    s = settings.require_valid()
    return Budget(
        equity_usd=equity(snap), free_cash_usd=snap.portfolio.free_cash_usd,
        per_strategy_usd=dict(budgets), max_market_usd=s.max_market_usd,
        max_event_usd=s.max_event_usd, max_total_usd=s.max_total_usd,
    )
