#!/usr/bin/env bash
# Local WSL Bash. Raw data and the shared environment are read-only inputs.
set -euo pipefail
STUDY_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STUDY_OUT="${1:?Usage: bash scripts/run_parameterized_study.sh /absolute/new/output}"
STUDY_DATA="${STUDY_DATA:-/home/zhang/llm_abm/data/local}"
STUDY_PYTHON="${STUDY_PYTHON:-/home/zhang/llm_abm/.venv/bin/python}"
STUDY_PLOTS="${STUDY_PLOTS:-/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/plot_deps}"
STUDY_WORKERS="${STUDY_WORKERS:-4}"
unset RCP_API_KEY OPENAI_API_KEY DEEPSEEK_API_KEY
export JAX_PLATFORMS=cpu PYTHONDONTWRITEBYTECODE=1
cd "$STUDY_REPO"
PYTHONPATH="$STUDY_REPO/src" "$STUDY_PYTHON" -m urban_energy.study.prepare \
  --data-root "$STUDY_DATA" --output-dir "$STUDY_OUT/grid900" \
  --count 21 --replicates 10 --warmup-days 14
PYTHONPATH="$STUDY_OUT/grid900/source_snapshot/src" "$STUDY_PYTHON" \
  -m urban_energy.study.experiment --matrix "$STUDY_OUT/grid900/matrix.json" --workers "$STUDY_WORKERS"
PYTHONPATH="$STUDY_REPO/src" "$STUDY_PYTHON" -m urban_energy.study.rebranch \
  --matrix "$STUDY_OUT/grid900/matrix.json" --output-dir "$STUDY_OUT/current300" --decision-check-s 300
PYTHONPATH="$STUDY_OUT/current300/source_snapshot/src" "$STUDY_PYTHON" \
  -m urban_energy.study.experiment --matrix "$STUDY_OUT/current300/matrix.json" --workers "$STUDY_WORKERS"
PYTHONPATH="$STUDY_REPO/src:$STUDY_PLOTS" "$STUDY_PYTHON" \
  -m urban_energy.study.analysis --matrix "$STUDY_OUT/current300/matrix.json"
