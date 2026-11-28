#!/usr/bin/env bash
# Local WSL Bash. Evidence inputs are read-only.
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
output="${1:?Usage: bash scripts/run_joint_evening_study.sh /absolute/output [all|prepare|thermal|report]}"
stage="${2:-all}"
project="${STUDY_PROJECT_ROOT:-/home/zhang/llm_abm}"
python="${STUDY_PYTHON:-$project/.venv/bin/python}"
appliance_python="${STUDY_APPLIANCE_PYTHON:-$project/outputs/appliance_match_review_2026-11-25/test-env/bin/python}"
unset RCP_API_KEY OPENAI_API_KEY DEEPSEEK_API_KEY
export PYTHONPATH="$repo/src" JAX_PLATFORMS=cpu PYTHONDONTWRITEBYTECODE=1
export OPENBLAS_NUM_THREADS="${STUDY_BLAS_THREADS:-1}"

case "$stage" in
    all|prepare|thermal|report) ;;
    *) printf 'Unknown stage %s\n' "$stage" >&2; exit 2 ;;
esac
if [[ "$output" != /* ]]; then
    printf 'Provide an absolute local WSL output path\n' >&2
    exit 2
fi
if [[ ( "$stage" == all || "$stage" == thermal ) && -e "$output/thermal/runs/warmup" ]]; then
    printf 'Thermal traces already exist in %s. Use a fresh output path or run only the report stage.\n' "$output" >&2
    exit 2
fi

if [[ "$stage" == all || "$stage" == prepare ]]; then
    "$appliance_python" "$repo/scripts/prepare_joint_appliances.py" \
        --source-root "$project" --output-dir "$output/inputs"
fi
if [[ "$stage" == all || "$stage" == thermal ]]; then
    "$python" -m urban_energy.study.joint_thermal --project-root "$project" --pilot-root "$output"
fi
if [[ "$stage" == all || "$stage" == report ]]; then
    "$python" -m urban_energy.study.joint_target --appliance-dir "$output/inputs" \
        --thermal-dir "$output/thermal" --output-dir "$output/results"
fi
