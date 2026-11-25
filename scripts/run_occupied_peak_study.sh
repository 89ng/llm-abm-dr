#!/usr/bin/env bash
# Run from local WSL Bash. Raw survey, activity and weather inputs are read-only.
set -euo pipefail
stage="${1:?Usage: bash scripts/run_occupied_peak_study.sh prepare|run|report /absolute/output [prepare options]}"
output="${2:?Provide an absolute study output directory}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
python="${STUDY_PYTHON:-/home/zhang/llm_abm/.venv/bin/python}"
workers="${STUDY_WORKERS:-4}"
accepted="${STUDY_ACCEPTED_ORIGINAL:-/home/zhang/llm_abm/outputs/handoff19_independent_2026-10-21/attempt_01/root/pilot21_accepted_original/matrix.json}"
assignments="${STUDY_ASSIGNMENTS:-/home/zhang/llm_abm/outputs/building_matching_2026-10-16/new_matches}"
data="${STUDY_DATA:-/home/zhang/llm_abm/data/local}"
unset RCP_API_KEY OPENAI_API_KEY DEEPSEEK_API_KEY
export JAX_PLATFORMS=cpu PYTHONDONTWRITEBYTECODE=1

case "$stage" in
    prepare)
        shift 2
        PYTHONPATH="$repo/src" "$python" "$repo/scripts/prepare_occupied_peak_study.py" \
            --accepted-matrix "$accepted" --output-dir "$output" \
            --data-root "$data" --building-assignments "$assignments" "$@"
        ;;
    run|report)
        if [[ ! -f "$output/study_manifest.json" ]]; then
            printf 'Missing prepared study manifest in %s\n' "$output" >&2
            exit 2
        fi
        if [[ "$stage" == run ]]; then
            for level in ordinary moderate strong; do
                PYTHONPATH="$output/$level/source_snapshot/src" "$python" -m urban_energy.study.experiment \
                    --matrix "$output/$level/matrix.json" --workers "$workers"
            done
        else
            report_source="${STUDY_REPORT_SOURCE:-$output/ordinary/source_snapshot/src}"
            PYTHONPATH="$report_source" "$python" -m urban_energy.study.occupied_peak \
                --ordinary "$output/ordinary/matrix.json" --moderate "$output/moderate/matrix.json" \
                --strong "$output/strong/matrix.json" --output-dir "${STUDY_REPORT:-$output/report}"
        fi
        ;;
    *)
        printf 'Unknown stage %s\n' "$stage" >&2
        exit 2
        ;;
esac
