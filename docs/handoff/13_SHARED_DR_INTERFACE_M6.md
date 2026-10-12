# 13 — Shared DR repair: interface handoff to the parameterized task

Status: implemented + offline-verified (this document ships with the fix
commit). Owner of the shared layer: M6 coordinator. The parameterized task
owns real-CSV normalization, cohort construction, batch orchestration and
analysis — and MUST NOT implement a second DR execution layer.

## Fixed commits

- main: `6865e53` rounds 1+2 (DR-01..05) + pending round-3 commit for
  DR-R2-01..03 (see git log; this file ships inside the round-3 commit)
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
  a `dr_revoke` restore to the frozen baseline *only while* DR still
  owns the household control (see restore states below).
- `request_id` replay stores a LOGICAL fingerprint
  (person/household/event/action/value/unit — DR-04):
  same id + same fingerprint => stored outcome replayed;
  same id + different fingerprint => `request_id_conflict` reject;
  a settled action re-submitted under a NEW id => `DUPLICATE`.
- Batch admission BEFORE any side effect (DR-01/R2): ONE shared rule
  `batch_matches_snapshot` (run/tick/snapshot/elapsed vs the frozen
  observation) is used identically by runner, protocol layer and
  resolver. `decision_status==READY` (non-ready decisions pass to the
  resolver untouched), temporal validity
  (`effective_from_s < elapsed` => `stale_tick`;
  `effective_from_s > elapsed` => `not_yet_effective` — never re-dated
  to now; `valid_until_s <= elapsed` => `expired_request`), and person +
  household binding (`unknown_person` / `binding_mismatch`).
  Fingerprint replay/conflict runs BEFORE binding so a corrupt
  re-submission can never overwrite a confirmed record; envelope,
  temporal and identity rejects are NOT recorded in the replay table,
  so a legitimate later retry re-evaluates cleanly.
  ValidatedControls always carry the coordinator (observation)
  identity, never a foreign resident batch's.
- Accept commit atomicity (DR-R2-02): spec validation (direction,
  magnitude, target computation) completes BEFORE status/settled/log/
  baseline/confirmed fields move — an invalid spec rejects with
  `dr_invalid_spec` and leaves participation `offered`.
- Protocol outcomes: `accepted` (confirmation, NOT physical execution)
  with `dr_accepted|dr_declined|dr_withdrawn`; `rejected` with
  `no_permission|dr_not_offered|dr_event_expired|dr_overlap|
  request_id_conflict|binding_mismatch|stale_tick|expired_request|
  snapshot_mismatch|dr_invalid_spec`; `duplicate`.
- Companion outcomes arrive as normal `request_local_setpoint` outcomes
  with `requested_action.reason_code` in {`dr_participation`, `dr_revoke`}
  and `dr_event_id` set; a rejected companion means NO physical change.
- Companions carry coordinator identity (`policy_kind=dr_session`). When
  the resident batch envelope is valid they join the same arbitration;
  when it is invalid they resolve in their own coordinator batch — an
  invalid resident batch can never mint, consume or lose coordinator
  work.

## Arbitration feedback (DR-02)

- Setpoint arbitration happens BEFORE outcomes: exactly one winner per
  household per tick (stable order: action priority, person_id,
  request_id). The winner gets the real `applied_action`; losers get
  `rejected` + `conflict_lost` with NO `applied_action` — "evaluated" is
  not "executed". Protocol confirmation and device execution are always
  separate facts.
- DRSessionManager updates `control_state`/`applied_target_C` only from
  actual execution outcomes, and tracks the last APPLIED setpoint
  request id per household as the control-ownership record (DR-03).

## Restore states (DR-03)

`restore_state` replaces the old `restored` bool
(`restored == (restore_state == "applied")`):

- `pending` — restore companion emitted, awaiting device outcome.
- `applied` — restore companion EXECUTED (only path to "restored").
- `superseded` — a later request (resident or other) owns the household
  control; the resident's choice is preserved. Numeric equality is never
  the criterion — a resident who re-set the same value still owns it.
- `failed_transient:<reason>` — rejected for a self-healing reason
  (snapshot_mismatch/stale_tick/decision_not_ready/duplicate); retried
  next tick with a NEW attempt id `...:restore:N`.
- `failed_permanent:<reason>` — capability/permission/conflict failure;
  recorded, NOT retried, never reported as success.
- checkpoint resume: a `pending` restore re-arms as
  `failed_transient:resume` (its outcome window was lost); queued
  companions persist in the snapshot and a retry purges stale attempts.

## State / metric semantics

- `trace/dr_sessions.jsonl` — per-tick participation records (status,
  baseline/confirmed/applied targets, control_state, restore_state,
  restore_attempts, restored flag).
- `checkpoint.json.dr_sessions` — full state incl. settled actions,
  request fingerprint table, queued companions and the per-household
  control-ownership table (`hh_owner`); resume continues it.
- `control_state` values: `pending | applied | failed:<reason> |
  zero_offer | no_control`.
- Offer semantics (DR-05): `offered_delta_K` is a non-negative magnitude
  and an explicit `0` is a REAL bound (zero reduction -> `zero_offer`,
  confirmed target stays baseline, never an implicit 2K). Absolute
  `target_setpoint_C` is bounded by the offered magnitude when both are
  present. `direction` defaults `heating`; unknown values reject the
  accept with `dr_invalid_spec`.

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
