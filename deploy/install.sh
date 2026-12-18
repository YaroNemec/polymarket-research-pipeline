#!/usr/bin/env bash
# Installs Midas for Polymarket on Linux: uv, Python 3.13 and the .venv environment.
# Usage: bash deploy/install.sh   (idempotent; never trades and never touches .env)
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v uv >/dev/null 2>&1; then
    echo "==> installing uv (official installer from astral.sh; on Arch you can use: pacman -S uv)"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi
echo "==> uv: $(command -v uv)"; uv --version

echo "==> Python 3.13 managed by uv"
uv python install 3.13

echo "==> .venv and dependencies (uv sync)"
uv sync

echo "==> tests (offline)"
set +e; uv run pytest -q; rc=$?; set -e
# exit code 5 = no tests collected yet (fresh skeleton); anything else non-zero is a failure
if [ "$rc" -ne 0 ] && [ "$rc" -ne 5 ]; then echo "tests failed (exit $rc)"; exit 1; fi

echo
echo "OK. Dry run (reads public data, never trades):"
echo "    .venv/bin/python -m pmidas run"
