"""Small file helpers shared by the journal, the paper broker and the CLI.

Atomic writes matter here: a crash halfway through writing `last_run.json` or `paper.json`
must never leave a truncated file that the next run (or the monitoring) reads as valid.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def write_text_atomic(path: Path, text: str) -> None:
    """Write to `path.tmp`, flush to disk, then `os.replace` (atomic on Windows and Linux)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    # On Windows an antivirus or an open reader can hold the target for a moment: retry briefly.
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def write_json_atomic(path: Path, data: Any) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n")


def read_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)
