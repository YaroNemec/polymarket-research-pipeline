"""Explorer lenses: each one answers one question with data.

Every module in this package defines `LENS`, an object that follows `base.Lens`. Adding a
lens is adding a file: `discover()` finds it. Modules named `base` or starting with `_` are
helpers and are skipped, as is any module without `LENS`.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from pmidas.explorer.lenses.base import Estimate, Lens, LensResult, StrategyCard

__all__ = ["Estimate", "Lens", "LensResult", "StrategyCard", "discover"]

log = logging.getLogger(__name__)


def discover(strict: bool = False) -> dict[str, Lens]:
    """Every lens in this package by name. A module that fails to import is skipped with a
    warning, so one broken lens does not stop the others; `strict=True` raises instead (tests)."""
    found: dict[str, Lens] = {}
    for info in pkgutil.iter_modules(__path__):
        if info.name == "base" or info.name.startswith("_"):
            continue
        try:
            module = importlib.import_module(f"{__name__}.{info.name}")
        except Exception:
            if strict:
                raise
            log.warning("La lente %s no carga y se omite.", info.name, exc_info=True)
            continue
        lens = getattr(module, "LENS", None)
        if lens is None:
            continue
        if lens.name in found:
            raise ValueError(f"two lenses are named {lens.name!r}")
        found[lens.name] = lens
    return dict(sorted(found.items()))
