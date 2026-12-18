#!/usr/bin/env bash
# One pass of the oracle journal, for systemd, cron or by hand. It never trades: it writes
# forecasts and outcomes to state/oracle_journal.sqlite.
#
#   deploy/oracles.sh            forecasts for markets ending within 7 days, then outcomes
#   deploy/oracles.sh 3          the same, within 3 days
#
# Output: the terminal and logs/oraculos-YYYYMMDD.log (UTC date, UTF-8), written by pmidas.
# Exit code: the worst of the two steps (0 ok).
set -euo pipefail
cd "$(dirname "$0")/.."

days="${1:-7}"
python=".venv/bin/python"
if [ ! -x "$python" ]; then
    echo "No existe $python. Instala primero: bash deploy/install.sh" >&2
    exit 2
fi
unset PMIDAS_LIVE
export PYTHONIOENCODING=utf-8 PYTHONUTF8=1

mkdir -p logs
log="logs/oraculos-$(date -u +%Y%m%d).log"
set +e
"$python" -m pmidas --log-file "$log" oracle pronosticar --dias "$days"
first=$?
"$python" -m pmidas --log-file "$log" oracle resolver
second=$?
set -e
exit $(( first > second ? first : second ))
