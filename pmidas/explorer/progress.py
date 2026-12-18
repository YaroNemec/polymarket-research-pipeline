"""Readable progress for long collections, in Spanish, plus a JSON mirror for other processes.

DuckDB lets only one process open the store for writing, so while a collection runs nobody else
can read it. The JSON file (logs/explorer_collect.json) says how the run is going without
touching the database.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable, TextIO

from pmidas.fsutil import write_json_atomic
from pmidas.paths import LOGS_DIR

STATUS_FILE = LOGS_DIR / "explorer_collect.json"


def status_file_for(db: Path) -> Path:
    """The progress file of a store: logs/explorer_collect.json for the default store, a file
    next to any other store (tests, samples), so they never overwrite each other."""
    from pmidas.explorer.store import DEFAULT_DB

    if Path(db).resolve() == DEFAULT_DB.resolve():
        return STATUS_FILE
    return Path(str(db) + ".progress.json")


def _fmt_secs(s: float) -> str:
    s = int(max(s, 0))
    if s >= 3600:
        return f"{s // 3600} h {s % 3600 // 60:02d} min"
    if s >= 60:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s} s"


class Progress:
    def __init__(
        self,
        out: TextIO | None = None,
        status_file: Path | None = STATUS_FILE,
        every_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._out = out or sys.stdout
        self._status_file = status_file
        self._every = every_s
        self._clock = clock
        self._stage = ""
        self._unit = ""
        self._total: int | None = None
        self._t0 = clock()
        self._last = -1e18
        self._done = 0
        self._rows = 0
        self._started = datetime.now(UTC)

    def _print(self, line: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{stamp}] {line}", file=self._out, flush=True)

    def _write_status(self, message: str, finished: bool = False) -> None:
        if self._status_file is None:
            return
        try:
            write_json_atomic(self._status_file, {
                "pid": os.getpid(),
                "inicio": self._started.isoformat(),
                "actualizado": datetime.now(UTC).isoformat(),
                "etapa": self._stage,
                "hechos": self._done,
                "total": self._total,
                "unidad": self._unit,
                "filas": self._rows,
                "mensaje": message,
                "terminado": finished,
            })
        except OSError:
            pass  # progress must never break a collection

    def stage(self, name: str, total: int | None = None, unit: str = "") -> None:
        self._stage, self._total, self._unit = name, total, unit
        self._t0, self._done, self._rows, self._last = self._clock(), 0, 0, -1e18
        size = f" ({total:,} {unit})" if total is not None else ""
        self._print(f"== {name}{size}")
        self._write_status("inicio de etapa")

    def update(self, done: int, message: str = "", rows: int | None = None, force: bool = False) -> None:
        self._done = done
        if rows is not None:
            self._rows = rows
        now = self._clock()
        last_item = self._total is not None and done >= self._total
        if not force and not last_item and now - self._last < self._every:
            return
        self._last = now
        elapsed = now - self._t0
        parts = [f"{self._stage}:"]
        if self._total:
            parts.append(f"{done:,}/{self._total:,} {self._unit} ({100 * done / self._total:.0f}%)")
            if 0 < done < self._total and elapsed > 1:
                parts.append(f"faltan ~{_fmt_secs(elapsed / done * (self._total - done))}")
        if message:
            parts.append(f"- {message}" if len(parts) > 1 else message)
        self._print(" ".join(parts))
        self._write_status(message)

    def note(self, message: str) -> None:
        self._print(message)
        self._write_status(message)

    def finish(self, message: str) -> None:
        self._print(message)
        self._write_status(message, finished=True)
