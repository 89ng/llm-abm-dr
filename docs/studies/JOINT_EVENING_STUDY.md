# Joint evening electricity study

The pilot compares an observed-survey-conditioned voluntary response with a coordinated action menu for 16 corrected original households. The event runs on 15 January 2025 from 17:00 to 22:00 CET, followed by 72 hours of recovery. The household quota is 10% of its modeled gross private electricity over the event. The results are conditional on this matched activity replay and the modeled consent, intervention and comfort rules.

From local WSL Bash, run the full offline workflow with a fresh output directory.

```bash
bash /home/zhang/llm_abm/outputs/joint_evening_2026-11-28/implementation/scripts/run_joint_evening_study.sh \
  /home/zhang/llm_abm/outputs/joint_evening_2026-11-28/reproduction
```

This uses the preserved source evidence under `/home/zhang/llm_abm`. The preparation stage uses the appliance study's Python environment. The thermal and reporting stages use the main project environment. `STUDY_PROJECT_ROOT`, `STUDY_APPLIANCE_PYTHON` and `STUDY_PYTHON` can override those paths.

To regenerate the report from an existing run, pass its output directory followed by `report`. The report and 16-row household comparison are in `results/report.md` and `results/households.csv`. The same folder contains paired hourly results, action and comfort details, the candidate menu and output fingerprints. `inputs/` and `thermal/` contain intermediate evidence.
