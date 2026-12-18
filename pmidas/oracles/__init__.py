"""Oracles: probabilities from outside data (weather runs, option volatility, bookmaker odds,
calendars, statistics, your own judgment), scored against the market before they may trade.

Every module in this package that defines `ORACLE` (an object following base.Oracle) is an
oracle; `discover()` finds it, so adding one is adding a file. Helpers (base, prices, scoring,
journal, cli and any module without ORACLE) are skipped.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from pmidas.oracles.base import FRAME_COLUMNS, Oracle, check_frame

__all__ = ["FRAME_COLUMNS", "Oracle", "check_frame", "discover"]

log = logging.getLogger(__name__)

_HELPERS = frozenset({"base", "base_rates", "cli", "journal", "live", "prices", "report", "scoring"})


def discover(strict: bool = False) -> dict[str, Oracle]:
    """Every oracle by name. A module that fails to import is skipped with a warning (one broken
    oracle must not stop the others); `strict=True` raises instead, for tests."""
    found: dict[str, Oracle] = {}
    for info in pkgutil.iter_modules(__path__):
        if info.name in _HELPERS or info.name.startswith("_"):
            continue
        try:
            module = importlib.import_module(f"{__name__}.{info.name}")
        except Exception:
            if strict:
                raise
            log.warning("El oráculo %s no carga y se omite.", info.name, exc_info=True)
            continue
        oracle = getattr(module, "ORACLE", None)
        if oracle is None:
            continue
        if oracle.name in found:
            raise ValueError(f"two oracles are named {oracle.name!r}")
        found[oracle.name] = oracle
    return dict(sorted(found.items()))
