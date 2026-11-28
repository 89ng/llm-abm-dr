# Replaying the winter and spring household weeks

From local WSL Bash, run the following with the corrected project inputs and both installed Python environments. Choose a new output directory for each replay. The appliance stage reads the survey, simulator and repaired cohort from the local project. The solar stage scales the verified AC generation series to a 3 kWp private share. The thermal stage reads each release, the solar series and the original frozen building profiles.

```bash
project=/home/zhang/llm_abm
original="$project/outputs/joint_weeks_2026-11-28"
cd "$original/implementation"
out=$(mktemp -d "$project/outputs/joint_weeks_replay_XXXXXX")
app_py="$project/outputs/appliance_match_review_2026-11-25/test-env/bin/python"
thermal_py="$project/.venv/bin/python"
export PYTHONPATH=src OPENBLAS_NUM_THREADS=1
"$app_py" scripts/prepare_joint_weeks_appliances.py --source-root "$project" --output-dir "$out/appliance"
"$thermal_py" scripts/prepare_joint_week_pv.py "$out" "$project/outputs/pv_standalone_validation/real_2025"
for season in winter spring; do
  for rep in r00{0..9}; do
    "$thermal_py" scripts/run_week_thermal.py --root "$project" --output "$out" --season "$season" --replicate "$rep" || exit 1
  done
done
"$thermal_py" scripts/summarize_joint_weeks.py "$out"
```

Each branch has 14 warm-up days, seven evaluated civil dates and three follow-up days. The seven arms use a shared baseline per release. In the output, `results/comparison.csv` contains the main paired comparisons. `results/household_weeks.csv`, `results/household_evenings.csv` and `results/chore_moves.csv` contain the records from which household and replicate tables can be regrouped. The scheduling assumptions are in JOINT_WEEKS_WET_SCHEDULING.md.
