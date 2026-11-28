#!/usr/bin/env bash
set -euo pipefail
worktree=$(cd "$(dirname "$0")/.." && pwd)
root=$(cd "$worktree/../../.." && pwd)
output=$(cd "$worktree/.." && pwd)
cd "$worktree"
export PYTHONPATH=src OPENBLAS_NUM_THREADS=1
mkdir -p "$output/thermal/logs"
for season in winter spring; do
    for replicate in r00{0..9}; do
        if [[ ! -f "$output/thermal/$season/$replicate/complete.json" ]]; then
            printf '%s %s\n' "$season" "$replicate"
        fi
    done
done | xargs -r -P "${WEEK_WORKERS:-8}" -n 2 bash -c '
    .venv/bin/python scripts/run_week_thermal.py --root "$1" --output "$2" \
        --season "$3" --replicate "$4" > "$2/thermal/logs/$3-$4.log" 2>&1
' bash "$root" "$output"
