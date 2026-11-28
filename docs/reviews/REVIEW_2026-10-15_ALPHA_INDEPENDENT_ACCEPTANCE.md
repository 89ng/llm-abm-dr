# Independent acceptance: parameterized room feedback alpha

The parameterized room-feedback implementation passes the independent local acceptance checks and the real RCP smoke workload. The 21-household pilot completed successfully. Runtime identity, independent metric reconstruction, report publication and browser acceptance pass. This record is for repository maintainers deciding whether the implementation, frozen workload and resulting report can be reproduced and promoted.

## Reviewed implementation and evidence

The original SWE implementation is `cd0b0fb`; the main repository baseline is `d3377d3`, with vendored source `2cf86db`. The reviewed implementation worktree is `outputs/parameterized_alpha_2026-10-15/implementation`, with frozen study/input source prepared at `fdc17e2`. Later commits `e9a7517`, `3d6f370` and current HEAD `3abc51e` change the report writer only; the scientific source is unchanged. The shipped RCP payload binds its frozen source and file hashes, and its payload identity below is the execution authority. The independent full-suite evidence records 774 passing tests. The accepted implementation includes the portability, configuration identity and shared-warmup repairs, with subsequent report display fixes.

| Acceptance question | Observed result | Local evidence under `codex_review/` |
| --- | --- | --- |
| Does alpha = 1 retain the old controller? | Exact complete step records for omitted/default and explicit alpha = 1, on CPU and CPU JAX, for both 1R1C and 2R2C; checkpoint continuation is exact. Each case used five households and 96 steps. | `core/acceptance_summary.json`, `core/trajectory_comparison.json` |
| Does the parameterized law and shared demand-response lifecycle work? | 1,280 exact CPU law cases; CPU/JAX alpha = 0 behavior; real shared-runner acceptance/restoration, withdrawal, resident override, decline and mid-event continuation pass. | `core/direct_probe_results.json`, `core/dr_runs/` |
| Are household/profile identities preserved? | All 21 selected IDs retain their order; all profile fields match the original frozen profiles for ten repeats. | `study/selection_check.json`, `study/profile_identity.json` |
| Is portable execution bound to the frozen experiment? | Relocated shared-warmup execution and rebranching pass. Changed configuration, alpha, input, source, profile and checkpoint identities are rejected. | `study/REVIEW.md` and its linked probe records |
| Does the complete test suite pass? | 774 tests, zero failures, zero errors, zero skipped; 64.596 seconds. | `full_suite/pytest_final.xml`, `full_suite/pytest_final.log` |
| Does the revised report preserve results? | Regenerated smoke summary equality; copied matrix and paired metrics byte-identical; 17 local links resolve; 2,286 mechanism samples agree with the formula, maximum difference 7.8e-16. | `report/REVIEW.md`, `report/audit.json` |

The exporter now verifies original task/configuration/input/source/profile/checkpoint identities before relocation. It records weather relocation explicitly while preserving the original checkpoint bytes. Historical matrices with unhashed profile provenance retain an explicit record of the unbound fields. Original failed probes remain available beside the passing evidence.

## Accepted RCP smoke

`abm-a15-smoke03` completed the actual two-household, four-scenario workload: one repeat, 14 days of warmup, 72 hours of evaluation, scenario-specific paired shared checkpoints, 900-second initial decisions followed by 300-second decisions, and 60-second physics. Household behavior feedback is active in both arms. The four scenarios are ideal room tracking and proportional WCC terminals with alpha 0, 0.25 and 1; WCC settings are B = 2.5 K, closing offset = 1.25 K and reference temperature = 20 °C.

The recorded container image is `nvcr.io/nvidia/jax@sha256:f1c3a8804bb5e337b84dc52b2c17da5853511dbd9bb5e6bd63801ad0a98fc0c8`. The scheduler reserved four CPUs, 16 GiB memory and zero GPUs. The isolated Python 3.12 environment verifies NumPy 1.26.4, Pydantic 2.14.0, PyYAML 6.0.2, JAX/JAXlib 0.4.30, pytest 8.3.3 and matplotlib 3.9.2. It enforces CPU JAX and one numerical-library thread per worker; API credentials are unset.

The smoke acceptance receipt records successful identity, execution, checkpoint, metric and report checks, 63.342 seconds of workload time, and SHA256 verification of all 549 fetched files. Independent reconstruction from raw records checks 64 arm/window combinations with exactly zero heat and comfort metric differences. See `rcp_runtime/smoke03_acceptance.json`, the referenced fetch/stage receipts, and `codex_review/metrics/rcp_smoke/smoke_independent_audit.json`.

Payload SHA256: `5a8f339d1a9718eafc58c5945a4d1a4344462166479d3fcda05e965898de96cb`.
Recipe SHA256: `96556acc280bedc76cf6fc0639eee7d186c5fa3cf64cbcd431cb89aee509152b`.

Smoke01 failed during CLI nested-quote handling; smoke02 failed during environment setup because ensurepip was unavailable. Their plans, logs and status records remain in `rcp_runtime/`. Smoke03 is the accepted execution record.

## Reproduction and path mapping

The authoritative local root is `/home/zhang/llm_abm` in local WSL. Windows PowerShell accesses it as `\\wsl.localhost\Ubuntu\home\zhang\llm_abm`. The container release root is separately `/scratch/ETHOS-students/yufzhang/llm_abm/parameterized_alpha_2026-10-15/releases/5a8f339d1a9718eafc58`; the fetched local copy is under `outputs/parameterized_alpha_2026-10-15/rcp_results/release_5a8f339d1a9718eafc58/smoke_results01/data/releases/5a8f339d1a9718eafc58`. Container paths refer to the mounted RCP storage, and local paths refer to the fetched evidence.

Local WSL Bash, rerun the suite against the implementation source:

```bash
cd /home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/implementation
env -u RCP_API_KEY -u OPENAI_API_KEY -u DEEPSEEK_API_KEY \
JAX_PLATFORMS=cpu PYTHONDONTWRITEBYTECODE=1 \
URBAN_ENERGY_ROOT=/home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/implementation \
PYTHONPATH=src:tests/controls:vendor/agentsociety_v1/packages/agentsociety:vendor/agentsociety_v1/packages/agentsociety-community \
/home/zhang/llm_abm/.venv/bin/python -m pytest tests -q -p no:cacheprovider
```

Container Bash, in a fresh prepared release with the accepted isolated environment already provisioned:

```bash
cd /scratch/ETHOS-students/yufzhang/llm_abm/parameterized_alpha_2026-10-15/releases/5a8f339d1a9718eafc58
bash workload/scripts/run_workload.sh smoke
# For the full prepared workload:
bash workload/scripts/run_workload.sh pilot
```

The wrapper is the exact workload entry point recorded in the job plans. It verifies the pinned environment and frozen identities, runs completed grid900 pairs, rebranches from scenario-specific checkpoints to current300, executes the final pairs, then generates analysis, English report and final acceptance receipts. Each invocation creates a separate runtime attempt directory. Reproduction preparation must preserve existing results and use a fresh workload directory where recomputation is intended. `rcp_stage/workload/scripts/run_workload.sh`, `rcp_runtime/recipe01.json` and `pilot01.plan.json` record the detailed commands and settings.

## Full pilot: accepted execution and published report

The saved status `rcp_runtime/status_pilot01i.json` records `abm-a15-pilot01-0-0` as Succeeded. Its container ran from 13:10:18 to 13:35:49 UTC on 15 October 2026; the workload receipt records exit code zero and 1,530.754 seconds. The job used the accepted smoke03 payload and recipe, all 21 explicitly selected households, ten repeats and four scenarios, with four CPUs, 16 GiB, zero GPUs and a 3,600-second limit.

The current300 acceptance receipt verifies 40 of 40 completed tasks and 3,360 paired metric rows; all pre-event delta fields are exactly zero, all metrics are finite, and the report is present. Source, household, scenario and frozen configuration identities pass. The fetched selection contains 1,925 files and 197,948,492 bytes, all SHA256 verified by `rcp_results/release_5a8f339d1a9718eafc58/pilot_results01/fetch_receipt.json`. The selection excludes 100 grid900 trace files; current300 evidence is retained. Runtime receipts are under its `data/releases/5a8f339d1a9718eafc58/workload/pilot/runtime/attempt_20261015T131018_7/` directory.

Independent reconstruction passes across 1,451,520 compact household intervals, 6,720 arm/household/window checks and 840 endpoint-storage comparisons. Maximum heat and comfort differences are 2.27e-13 kWh_th and 9.66e-12 K·h; storage differences are zero. The retained r000 raw records cover eight arms and independently reproduce 672 household/window heat totals with zero difference. Evidence: `codex_review/metrics/rcp_pilot/audit_receipt.json`, `pair_recomputed.json` and `monotonicity_adverse.json`.

## What the completed experiment shows

The table gives cohort means over all 21 households and ten repeats, including declined and unexecuted events. Heat is kWh_th per household; occupied discomfort is K·h per household. Event and 72-hour reductions use no DR minus DR; recovery extra heat and discomfort change use DR minus no DR. Comfort uses the declared 19–22 °C prior. The 72-hour heat difference includes remaining stored-heat differences at the observation end.

| Controller | 72 h heat: no DR / DR | Event reduction | Recovery extra heat | 72 h reduction | Occupied discomfort: no DR / DR |
| --- | --- | --- | --- | --- | --- |
| WCC alpha 0 | 172.65 / 172.45 | 0.277 | 0.074 | 0.204 | 44.439 / 44.406 |
| WCC alpha 0.25 | 170.71 / 170.50 | 0.339 | 0.133 | 0.206 | 44.100 / 44.122 |
| WCC alpha 1 | 167.58 / 167.49 | 0.369 | 0.274 | 0.095 | 44.013 / 44.028 |
| Ideal room tracking | 172.33 / 172.31 | 0.538 | 0.513 | 0.025 | 39.016 / 39.016 |

Mean WCC event reduction increases across the tested alpha values, while recovery and household variation determine the full-window result. Among 210 matched household/repeat cases, event reduction increases in ten, decreases in two, varies nonmonotonically in 17 and stays equal in 181. The largest occupied-discomfort increase is household 251, r000, alpha 0.25: +4.4312 K·h. Three pairs have increased discomfort at alpha 0.25 and three at alpha 1. Absolute baseline discomfort is concentrated in households 284 and 389. Repeats condition on the same tiled activity replay.

Resident behavior remains active in both arms. Mean resident requests and successful executions per household over 72 hours are, respectively, 6.71 / 6.66 (no DR / DR) at alpha 0; 6.20 / 6.21 at alpha 0.25; 6.05 / 6.12 at alpha 1; and 4.76 / 4.76 for ideal tracking. Requests and execution means coincide at this precision. All controllers have 40 acceptances among 210 offered person-events, including eight zero-magnitude acceptances and 32 applied DR requests. Automatic restoration and participation decisions are recorded separately.

## Runtime resources and publication

The workload elapsed time was 25.51 minutes. The final usage snapshot records the pilot's scheduled-to-finish interval as 1,532 seconds, corresponding to 1.702 CPU-core-hours and 6.809 GiB-hours at its reserved resources. Including smoke01, smoke02, smoke03 and pilot01 gives 1,731 seconds, 1.923 CPU-core-hours, 7.693 GiB-hours and zero GPU-hours. These totals use retained-pod requested-resource intervals from `rcp_runtime/usage_pilot01_end.json`; they describe this recorded execution sequence. No monetary pricing is applied.

The authoritative published report is `/home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/pilot21/published/current300/analysis/report.html`. The Windows `alpha21` preview has 14 synchronized, verified presentation files. All 948 fetched original current300 files remain unchanged. The report retains absolute arm results, adverse outcomes, cohort actions, mechanism help and reproduction/download links.

Browser acceptance confirmed the final dataset in the alpha21 preview: all eight comparison columns fit at 1,080-pixel desktop width, with zero broken images; the narrow viewport remained 375 pixels wide with no page-width overflow after footer wrapping. Parameter help opens, and the paired metrics CSV browser download completed at `C:/Users/zhang/Downloads/paired_metrics.csv`. The downloaded CSV SHA256 matches `95df9ee6400dc2de07b889ef240d96b5646d66fbdee78c2274affa5442f21363`. Evidence is recorded in `codex_review/report/final_browser_review.json`. The exact final HTML also passed the 375-pixel check: page width equals viewport width and zero images are broken. The RCP analysis and fetched study retain `cohort/cohort_manifest.csv` for carrier grouping; the 14-file presentation publication reuses the figures derived with that manifest.

Windows PowerShell, open the authoritative WSL report:

```powershell
Start-Process '\\wsl.localhost\Ubuntu\home\zhang\llm_abm\outputs\parameterized_alpha_2026-10-15\pilot21\published\current300\analysis\report.html'
```

The evidence supports acceptance of the parameterized implementation, portable execution and completed report for this frozen recipe. Main-code merge or commit promotion is a separate repository action.

