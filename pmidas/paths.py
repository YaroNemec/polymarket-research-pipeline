"""Project paths, the same on Windows and Linux. Override the root with PMIDAS_HOME."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(os.environ.get("PMIDAS_HOME", Path(__file__).resolve().parent.parent))
CONFIG_DIR = ROOT / "config"
LOGS_DIR = ROOT / "logs"  # run logs and last_run.json
STATE_DIR = ROOT / "state"  # journal (SQLite), paper portfolio, KILL / HALT files
DATA_DIR = ROOT / "data"  # explorer store (DuckDB) and raw research data
REPORTS_DIR = ROOT / "reports"  # explorer reports (HTML / Markdown)


def ensure_dirs() -> None:
    for d in (LOGS_DIR, STATE_DIR, DATA_DIR, REPORTS_DIR):
        d.mkdir(parents=True, exist_ok=True)
