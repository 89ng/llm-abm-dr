#!/usr/bin/env bash
# Alpha parameterized-study entry. Local WSL Bash.
# Raw data and the shared environment are read-only inputs.
# Usage: bash scripts/run_alpha_study.sh /absolute/new/output [household-count]
set -euo pipefail
STUDY_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STUDY_OUT="${1:?Usage: bash scripts/run_alpha_study.sh /absolute/new/output [count] [replicates]}"
STUDY_COUNT="${2:-21}"
STUDY_REPS="${3:-10}"
STUDY_DATA="${STUDY_DATA:-/home/zhang/llm_abm/data/local}"
STUDY_PYTHON="${STUDY_PYTHON:-/home/zhang/llm_abm/.venv/bin/python}"
STUDY_PLOTS="${STUDY_PLOTS:-/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/plot_deps}"
STUDY_WORKERS="${STUDY_WORKERS:-4}"
unset RCP_API_KEY OPENAI_API_KEY DEEPSEEK_API_KEY
export JAX_PLATFORMS=cpu PYTHONDONTWRITEBYTECODE=1
cd "$STUDY_REPO"

# Pilot recipe: B = 2.5 K, closing offset = 1.25 K, T_ref = 20 °C;
# WCC proportional alpha 0 / 0.25 / 1 plus ideal room tracking.
SCENARIOS=(
  "wcc_proportional_terminal:a=0,tref=20,b=2.5,o=1.25"
  "wcc_proportional_terminal:a=0.25,tref=20,b=2.5,o=1.25"
  "wcc_proportional_terminal:a=1,tref=20,b=2.5,o=1.25"
  "ideal_room_tracking"
)
PREP_ARGS=(--data-root "$STUDY_DATA" --output-dir "$STUDY_OUT/grid900"
  --count "$STUDY_COUNT" --replicates "$STUDY_REPS" --warmup-days 14)
for spec in "${SCENARIOS[@]}"; do PREP_ARGS+=(--scenario "$spec"); done
# Frozen 21-household pilot list may be pinned explicitly:
if [ "${STUDY_IDS:-}" != "" ]; then PREP_ARGS+=(--households ${STUDY_IDS}); fi

PYTHONPATH="$STUDY_REPO/src" "$STUDY_PYTHON" -m urban_energy.study.prepare "${PREP_ARGS[@]}"
PYTHONPATH="$STUDY_OUT/grid900/source_snapshot/src" "$STUDY_PYTHON" \
  -m urban_energy.study.experiment --matrix "$STUDY_OUT/grid900/matrix.json" --workers "$STUDY_WORKERS"
PYTHONPATH="$STUDY_REPO/src" "$STUDY_PYTHON" -m urban_energy.study.rebranch \
  --matrix "$STUDY_OUT/grid900/matrix.json" --output-dir "$STUDY_OUT/current300" --decision-check-s 300
PYTHONPATH="$STUDY_OUT/current300/source_snapshot/src" "$STUDY_PYTHON" \
  -m urban_energy.study.experiment --matrix "$STUDY_OUT/current300/matrix.json" --workers "$STUDY_WORKERS"
PYTHONPATH="$STUDY_REPO/src:$STUDY_PLOTS" "$STUDY_PYTHON" \
  -m urban_energy.study.analysis --matrix "$STUDY_OUT/current300/matrix.json"
PYTHONPATH="$STUDY_REPO/src" "$STUDY_PYTHON" scripts/write_alpha_report.py \
  --matrix "$STUDY_OUT/current300/matrix.json"
