# 13 — Shared DR repair: interface handoff to the parameterized task

Status: implemented + offline-verified (this document ships with the fix
commit). Owner of the shared layer: M6 coordinator. The parameterized task
owns real-CSV normalization, cohort construction, batch orchestration and
analysis — and MUST NOT implement a second DR execution layer.

## Fixed commits

- main: see `git log` — shared-DR commit on top of `0f8bcca`
- vendor `agentsociety_v1`: `e3479ee` (unchanged)

## What changed (public contracts)

- `contracts/decisions.py` — `Decision.dr_event_id: str | None`.
  Explicit machine binding; protocol decisions and DR companion controls
  carry it. Identity is never inferred from free-form notes.
- `contracts/observation.py` — `DRSpec` gained:
  - `direction: str | None` — "heating" (lower target) / "cooling"
    (raise target); missing => heating (winter loop, D12).
  - `confirmed_delta_K: float | None`, `confirmed_target_setpoint_C:
    float | None`, `control_state: str | None` — set by the shared layer
    after protocol confirmation; never by intent.
  - `status` is now the *authoritative per-person participation state*:
    `offered | accepted | declined | withdrawn | expired`. Static wiring
    `status: offered` only means "published".
- `contracts/enums.py` — `PolicyKind.DR_SESSION` marks
  coordinator-emitted companion controls (trace attribution).
- New `simulation/dr_session.py` — `DRSessionManager`, the ONLY
  component that confirms DR protocol transitions and emits companion
  controls. `runner.py` wires it in; it checkpoints as `dr_sessions`.

## Config migration

- Scenario `permissions` must include the protocol actions a resident may
  use (`accept_dr`/`decline_dr`/`withdraw_dr`), separate from physical
  permissions (`request_local_setpoint`). `capabilities` are injected
  per-phase by the session layer — do NOT add them to thermal configs.
- `dr_events[]`: `event_id` (required), `start_s`/`end_s`,
  `offered_delta_K` (non-negative magnitude; optional), `direction`
  (optional, default heating), `target_setpoint_C` (absolute target,
  bounded by offered magnitude), `person_id` (optional targeting).
- Events still split the integration interval at `start_s`/`end_s`.

## Valid decision format

- accept: `accept_dr` + `dr_event_id`; optional `requested_value` (unit
  "K" = tolerated magnitude, clamped to the offer; unit "degC" =
  tolerated absolute target). Missing value => offered magnitude.
- decline: `decline_dr` + `dr_event_id`; terminal.
- withdraw: `withdraw_dr` + `dr_event_id`; ends participation, triggers
  a `dr_revoke` restore to the frozen baseline *only while* the DR
  target is still effective (later resident choices are preserved).
- Same `request_id` replay = idempotent (stored outcome returned); a
  settled action re-submitted under a NEW id => `DUPLICATE`.
- Protocol outcomes: `accepted` (confirmation, NOT physical execution)
  with `dr_accepted|dr_declined|dr_withdrawn`; `rejected` with
  `no_permission|dr_not_offered|dr_event_expired|dr_overlap|
  dr_not_targeted`; `duplicate`.
- Companion outcomes arrive as normal `request_local_setpoint` outcomes
  with `requested_action.reason_code` in {`dr_participation`, `dr_revoke`}
  and `dr_event_id` set; a rejected companion means NO physical change.

## State / metric semantics

- `trace/dr_sessions.jsonl` — per-tick participation records (status,
  baseline/confirmed/applied targets, control_state, restored flag).
- `checkpoint.json.dr_sessions` — full state incl. settled actions and
  the request-id replay table; resume continues it (never re-applies).
- `control_state` values: `pending | applied | failed:<reason> |
  skipped:target_changed | zero_offer | no_control`.

## Budget layering (D42)

- `live_smoke.budget.enforce_tokens` (default true): `false` makes the
  token thresholds monitoring-only (agreed for the first RCP smoke);
  `max_attempts`/`wall_seconds` stay hard; `null` = unlimited.
- `default_output_ceiling` = local ledger reservation estimate — NOT a
  server-side cap, never injected into the wire request.
- Formal experiments declare an independent `budget` block; they do not
  inherit the smoke envelope (200/1800).

## Recovery compatibility

- Resume of a DR-enabled run whose checkpoint lacks `dr_sessions` is
  REFUSED (pre-repair state is never silently reinterpreted). Start a
  fresh run.
- Non-DR runs resume exactly as before.

## Reproduce

```bash
cd /home/zhang/llm_abm
JAX_PLATFORMS=cpu PYTHONPATH=src .venv/bin/python -m urban_energy run \
  --config outputs/m6_dr_verify/with_dr.yaml   # repaired behavior
JAX_PLATFORMS=cpu PYTHONPATH=src .venv/bin/python -m urban_energy run \
  --config outputs/m6_dr_verify/no_dr.yaml     # unchanged behavior
PYTHONPATH=src .venv/bin/python -m pytest \
  tests/simulation/test_dr_session.py \
  tests/integration/test_dr_shared_loop.py -q
```

Original (pre-repair) evidence is preserved under
`outputs/codex_review/2026-10-12_shared_dr_0f8bcca/` and
`outputs/parameterized_readiness_2026-10-12/` — do not overwrite.

## File ownership

- Shared layer (coordinator): `contracts/*`, `simulation/dr_session.py`,
  `simulation/runner.py`, `replay/scripted_policy.py`, budget files,
  the three live-stage configs.
- Policies (this commit): `behavior/survey_feedback/policy.py`,
  `behavior/llm/policy.py`, `behavior/llm/as1_runtime.py` — strategies
  emit intent only; they never emit DR companion controls.
- Parameterized task: CSV normalization / cohorts / batch orchestration /
  analysis on top of this interface.
