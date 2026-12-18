#!/usr/bin/env bash
# One run of pmidas, for systemd, cron or by hand.
#
#   deploy/run.sh dry            plan only, on a virtual account (never trades)
#   deploy/run.sh paper          paper trading against real books (state/paper.json)
#   deploy/run.sh paper --dry    read the paper account and print the plan, send nothing
#   deploy/run.sh live           REAL MONEY: sets PMIDAS_LIVE=1 for this process only, passes --live
#
# Output: the terminal and logs/run-YYYYMMDD.log (UTC date, UTF-8), written by pmidas itself.
# Exit code: the one pmidas returns (0 ok, 1 problems or a guard stopped the run,
# 2 configuration, 3 another run in progress). systemd marks non-zero runs as failed.
set -euo pipefail
cd "$(dirname "$0")/.."

mode="${1:-dry}"
[ $# -gt 0 ] && shift

python=".venv/bin/python"
if [ ! -x "$python" ]; then
    echo "No existe $python. Instala primero: bash deploy/install.sh" >&2
    exit 2
fi

case "$mode" in
    dry)   args=(run) ;;
    paper) args=(run --paper) ;;
    live)  args=(run --live) ;;
    *)     echo "modo desconocido: $mode (dry, paper o live)" >&2; exit 2 ;;
esac
extra=()
for a in "$@"; do
    case "$a" in
        --dry) [ "$mode" != dry ] && extra+=(--dry) ;;
        *) echo "opción desconocida: $a" >&2; exit 2 ;;
    esac
done

if [ "$mode" = live ]; then
    export PMIDAS_LIVE=1   # this process only
else
    unset PMIDAS_LIVE
fi
export PYTHONIOENCODING=utf-8 PYTHONUTF8=1

mkdir -p logs
log="logs/run-$(date -u +%Y%m%d).log"
set +e
"$python" -m pmidas --log-file "$log" "${args[@]}" "${extra[@]+"${extra[@]}"}"
rc=$?
set -e
if [ "$rc" -gt 3 ]; then
    # pmidas crashed before it could log (import error, broken .venv...): leave a trace.
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) run.sh: pmidas terminó con código $rc (¿falló antes de registrar nada?)." \
         "Ejecútalo a mano para ver el error: .venv/bin/python -m pmidas run" >> "$log"
fi
exit "$rc"
