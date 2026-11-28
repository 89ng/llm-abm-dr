# Alpha feedback implementation: pre-implementation review

Date: 2026-10-15 (Asia/Shanghai). Status: ready_for_swe2_implementation.

## Decision

Add alpha to the existing proportional WCC terminal and preserve the shared resident/DR execution lifecycle. Compare alpha0, alpha0.25 and alpha1 with capacity-limited ideal room tracking on the existing frozen 21-household pilot. Code generation is assigned to SWE-2; Codex will independently review and rerun. Live LLM simulation is paused by the user.

## Verified starting state

- main: d3377d3cd949f01164fca8371cca38d7ac3a89a7.
- vendor: 2cf86dbbe951e56fee6f30625e26af3d492874a1.
- study branch codex/parameterized-dr-study: 2353d53fa609c16ed5721feefbd0a0afb256ba9f.
- Main has existing untracked review/handoff documents; preserve them. Study worktree status was clean in local WSL.
- The current public controller and study controller do not implement this alpha parameter. Prior alpha plots are explanatory artifacts.
- This review inspected code and interfaces. It did not run a new simulation or claim new regression results.

## Required changes and failure modes

| Item | Evidence and required treatment |
|---|---|
| Controller | proportional_opening currently uses room air directly. Insert effective temperature only in this controller; actual emitter heat must retain actual room temperature. |
| Compatibility | For alpha1, preserve the original arithmetic path. Defaults for existing proportional band/offset remain unchanged. |
| CPU/JAX | Extend TerminalParams and JAX household arrays/substep together. Verify heterogeneous alpha, physical clipping and old trajectories. |
| Setpoint capability | alpha0 still responds to manual targets and shared DR targets. Do not map it to fixed-terminal capability. |
| Study preparation | EngineeringPriors and prepare/build_run_config need explicit settings; old preparation currently relies on defaults. |
| Scenario identity | analysis.py groups by mode and window. Three proportional alpha variants would be silently pooled unless scenario identity is added throughout. |
| Initialization | Each controller/alpha needs its own warmup. Its DR/no-DR arms share the resulting complete state. |
| Checkpoint/cache | Backend state alone does not identify static terminal parameters. Warmup, task and resume identity must bind alpha/reference/band/offset. |
| Reporting | Existing writer hardcodes historical settings and narrative. New report must regenerate labels, conclusions, examples and downloads from the new matrix. |
| RCP | Existing numerical code is a CPU-first workload. Prepare relocation-safe frozen inputs and finite jobs; independent remote acceptance precedes batch submission. |

## Scientific specification

`T_eff = T_ref + alpha*(T_air - T_ref)`.

`u = clip((s + close_offset_K - T_eff)/B, 0, 1)`.

New study: B2.5K, offset1.25K, T_ref20°C. Public default alpha1 preserves legacy behavior. Alpha0 holds the automatic temperature contribution while retaining manual setting influence; delivered heat remains a function of real supply and room temperatures. Personal comfort evaluation remains fixed across each pair.

The resident's persistent comfort-driven adjustments are retained. The end of DR follows existing source/ownership/restoration rules and does not force every resident back to20°C.

## Fixed pilot and evidence

Use `outputs/parameterized_study_2026-10-13/current300/matrix.json` for the exact selected IDs and frozen recipe. It contains21 household prototypes,10 repeats,14-day warmup,72-hour evaluation,300s evaluation decisions and60s physical substeps. Historical warmup decisions are900s; retain this declared initialization recipe for the pilot.

The original study output and report remain immutable. New internal evidence belongs under `outputs/parameterized_alpha_2026-10-15/swe2_smoke/`; Codex's independent full pilot will use `pilot21/`.

## User-facing delivery

The report remains in English, leads with reduction/recovery/comfort results, preserves absolute levels and existing downloads, and contains a secondary alpha/TRV explanation. The mechanism has both fixed-setting and fixed-room-temperature plots. Historical diagnostics remain in a secondary archive route.

Detailed requirements and implementation prompt: `docs/handoff/15_PARAMETERIZED_ALPHA_SWE2_PROMPT.md`.

Report copy and UI checklist: `outputs/parameterized_alpha_2026-10-15/review_notes/report_spec.md`.

## Remote preparation

Generic skill located at `/home/zhang/flow_flex/rcp_access/shared_skills/epfl-rcp/SKILL.md`. Helpers are reused read-only with a dedicated llm_abm runtime. This thread does not take ownership of the flow_flex terminal.

Runtime: `/home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/rcp_runtime`; short alias `/home/zhang/llm_abm/outputs/a15rcp` supports the SSH socket path limit. Account/project/PVC values remain subject to authenticated preflight. No model payload or batch has been uploaded/submitted at this review stage.
