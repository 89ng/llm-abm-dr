# 21 — Lausanne 2050 & Closed-Loop LLM-Agent Simulation: Full Progress & Handover Guide

> [!IMPORTANT]
> **Purpose of this document**: Self-contained startup briefing for launching the next phase of independent research — **comparative residential Demand Response (DR) simulations contrasting LLM-agents against parameterized / survey-rule baselines** — inside `/home/zhang/llm_abm`, orchestrated by Antigravity alongside Codex (`gpt-6.3-astra`) and subagents (`Hydrogen` / `Helium`).

---

## 1. Executive Snapshot & Repository Topology

| Dimension | Current Verified State (as of 2026-12-31) |
|---|---|
| **Active Git Branch** | `research/unified` @ `da88c30` (contains the complete M0–M6 LLM-agent runtime up to `d3377d3`, the complete Nov–Dec 2050 regional physics/DR/validation/dashboard stack, **and** the newly landed `82,358×` accelerated NumPy non-HVAC batch simulator [src/urban_energy/nonhvac_fast/](file:///home/zhang/llm_abm/src/urban_energy/nonhvac_fast/)) |
| **Reference `main` Branch** | `main` @ `220ff5b` (only 5 pure status-table doc commits `5b01e1f..220ff5b` from Handoff 16–19 sit on `main` outside `research/unified`; all M0–M6 + C-01/C-02 LLM code is already in `research/unified`) |
| **Vendored AgentSociety v1** | [vendor/agentsociety_v1](file:///home/zhang/llm_abm/vendor/agentsociety_v1) @ `2cf86db` (`m1-baseline-fixes`: deterministic RNG, identity-bound vector memory IDs, `control_capabilities` phase-menu slot) |
| **Python Environment** | WSL Ubuntu Linux, `/home/zhang/llm_abm/.venv/bin/python` (Python 3.12.3, `numpy 1.26.4`, `pyarrow 17.0.0`; set `JAX_PLATFORMS=cpu` when running CPU tests; `nonhvac_fast.compiler` invokes Python 3.11 model env once to freeze `.npz` population bundles) |
| **RCP / ICP Cluster & Live LLM** | EPFL RCP AIaaS (`https://inference.rcp.epfl.ch/v1`, `llm_abm_smoke_apikey.txt` gitignored) + self-hosted vLLM `Qwen4-35B-A3B-FP8` on RCP/ICP A100 pods; check [REVIEW_2026-12-30_RCP_ICP.md](file:///home/zhang/llm_abm/docs/reviews/REVIEW_2026-12-30_RCP_ICP.md) and `/home/zhang/flow_flex/rcp_access/shared_skills/epfl-rcp/SKILL.md` (`v0.2.0`) for the Jan 1, 2027 RCP → ICP (`icp.epfl.ch`) platform transition |
| **Untracked User Folders** | `HVAC_survey/`, `other_literature/`, `references/legacy_chat/` — **do not stage or modify** |

```mermaid
flowchart LR
    subgraph Shared["Shared Contract v0.1 Closed-Loop Engine (simulation/runner.py)"]
        OBS["ObservationBatch<br/>(Temp, Comfort, Activity, DR Phase)"]
        POL{"Swappable ResidentPolicy"}
        DRS["DRSessionManager<br/>(Protocol + Companion Setpoint + Restore)"]
        RES["ActionResolver<br/>(Arbitration + Equipment Capabilities)"]
        PHY["ThermalBackend<br/>(1R1C / ISO 2R2C + WCC + Carnot COP + Blinds + Airing)"]
        CMF["ComfortEvaluator + FeedbackBatch"]
        OBS --> POL --> DRS --> RES --> PHY --> CMF --> OBS
    end

    P1["Tier 1: SurveyFeedbackPolicy<br/>(985-respondent empirical rules)"] -.-> POL
    P2["Tier 2: LLMResidentPolicy<br/>(OpenAI tool-call, stateless/cooldown)"] -.-> POL
    P3["Tier 3: AS1 EnergyAgent<br/>(Needs + Plan + Episodic StreamMemory)"] -.-> POL

    subgraph Regional["Lausanne 2050 Regional Stack (study/regional_480.py)"]
        S8["8 Macro Scenarios (2×2×2)<br/>1% TMYx vs 2% CH2025 GWL 2.5 (~RCP 6)<br/>TE vs M1+M2+M3 · Routine vs 65% WFH"]
        DR5["5 Unified DR Arms<br/>Baseline · Voluntary Dual · Direct 2h Sync<br/>Direct 2h Staggered · Direct 5h"]
        WET["Coupled Non-HVAC & Wet-Appliance Replay<br/>16 Donors × 10 Replicates + WFH Twins"]
    end
```

---

## 2. Forensic Audit of LLM-Agent Progress (Up to `"检查 Devin SWE-2 进度"`)

### 2.1 Milestones Completed (M0 → M6 + Stage C Repair)

All LLM-agent infrastructure built by Devin SWE-2 and independently audited by Codex (`01a12b61-9764-7761-8482-49e7c7418958`, Oct 11–13, 2026) is **merged and passing (`641+` core tests, offline preflight `17/0`)**:

1. **Contract v0.1 & Deterministic Closed-Loop Runner** ([contracts/](file:///home/zhang/llm_abm/src/urban_energy/contracts/), [runner.py](file:///home/zhang/llm_abm/src/urban_energy/simulation/runner.py)):
   - Strict 8-step tick order: `BehaviorFrame` → `ObservationBatch` → `policy.advance()` (cheap trigger check, zero LLM calls) → `policy.decide()` (only for due residents) → `DRSessionManager` + `ActionResolver` → `ThermalBackend.step()` → `ComfortEvaluator` → `policy.ingest_feedback()` + atomic JSON checkpoint.
   - **Key experimental guarantee**: Swapping `policy.kind` (`survey_feedback` vs `llm` vs `as1` vs `scripted`) changes **only** the resident decision maker; physics integration, equipment limits, DR protocol rules, arbitration, and comfort accounting remain bit-identical.

2. **Two Distinct LLM Policy Tiers Ready Out-of-the-Box**:
   - **Full Cognitive Agent (`policy.kind: as1`)** — [as1_runtime.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py), [as1_live.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_live.py), [as1_bridge.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_bridge.py):
     - Runs the real vendored `EnergyAgent` (`SocietyAgent.forward()`: reflection gate → `comfort_dr_checkpoint` → `NeedsBlock` → `PlanBlock` → `Guidance` → episodic `StreamMemory`) over `RealAS1LLM` + `LLMClient` without Ray actors.
     - Supports `api_call_profile="original"` (byte-faithful vendor wire calls) and `"llm-abm-smoke"` (allowlisted `extra_body.chat_template_kwargs.enable_thinking=false`).
   - **Direct Tool-Calling Comfort/DR Agent (`policy.kind: llm`)** — [policy.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/policy.py):
     - Structured OpenAI function-calling policy conditioned on persona + current observation + cooldown/feedback state, without AS1's daily activity planner or episodic vector memory — ideal as an intermediate **cognitive ablation tier** between rule-based agents and full AS1 agents.
   - **Reliability & Budget Ledger** — [client.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/client.py), [live_budget.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/live_budget.py):
     - Per-attempt pre-reservation + post-settlement token/attempt/wall-clock ledger, `ConcurrencyLimiter` (`max_in_flight`, `account_max_in_flight`), deadline-bounded retries, and checkpoint-safe profile binding.

3. **Authoritative 4-Layer Shared DR Protocol (`DRSessionManager`)** — [dr_session.py](file:///home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py), [13_SHARED_DR_INTERFACE_M6.md](file:///home/zhang/llm_abm/docs/handoff/13_SHARED_DR_INTERFACE_M6.md):
   - Cleanly separates resident **intent** (`accept_dr`, `decline_dr`, `withdraw_dr` bound by `dr_event_id`, optional tolerated `requested_value` in `K` or `degC`) from **protocol confirmation**, **coordinator-emitted companion setpoint controls** (`dr_participation` / `dr_revoke`), and **execution feedback**.
   - Tracks household control ownership (`restore_state`: `pending | applied | superseded | failed_transient | failed_permanent`): if a resident manually overrides the thermostat during or after a DR event, post-event automatic restoration yields cleanly (`superseded`) instead of clobbering the resident's new choice.

4. **985-Household Persona & Survey Crosswalk** — [persona.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/persona.py), [entity_crosswalk.csv](file:///home/zhang/llm_abm/data/local/derived/entity_crosswalk.csv):
   - `data/local/raw/personas/agentsV3.json` holds **985 multi-paragraph English biographies** (~2,400 chars each, covering age, gender, occupation, income, education, appliance ownership, thermal habits, and adjustment attitudes).
   - `entity_crosswalk.csv` verifies 1-to-1 alignment (`985/985` rows) across `survey_id` (`data_survey_for_llm.csv`), `persona_id` (`agentsV3.json`), `household_id`, and matched Swiss `building_id` (`EGID`).

### 2.2 Exact Stopping Point of Live RCP Experiments (Oct 13, 2026)

Documented in [REVIEW_2026-10-13_STAGE_C_LIVE_PILOT.md](file:///home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-13_STAGE_C_LIVE_PILOT.md) and [REVIEW_2026-10-13_STAGE_C_FIX_ACCEPTANCE.md](file:///home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-13_STAGE_C_FIX_ACCEPTANCE.md):

- **What ran live on RCP (`Qwen/Qwen3.6-35B-A3B-fp8`)**:
  - **Stage A** (endpoint & profile wire probe) and **Stage B** (no-DR live AS1 run) passed.
  - **Stage C** ([outputs/live_smoke_round1/](file:///home/zhang/llm_abm/outputs/live_smoke_round1/)): 2 real AS1 personas (`ID 1` & `ID 2`), 12 ticks (1 simulated hour, `decision_check_s=300`), 1 DR offer (`-2 K`, `25–45 min`). Completed in `33.04 s` wall-clock (`16` live Qwen calls: `10` comfort, `2` needs, `2` guidance, `2` plan; `0` retries; `9,985` input / `3,533` output tokens; smoke ledger at `26/200` attempts used).
  - **Observed live causal chain**: Resident 1 accepted `-2 K` DR (`20 → 18°C`, heating cut `3500 W → 0 W`, room cooled `18.68 → 18.53°C`), then proactively raised target to `21°C` at `40 min` (`restore_state=superseded`); Resident 2 declined DR (`19.5°C`), then raised target to `21°C` at `40 min`.
- **Two wiring bugs discovered in Stage C & ALREADY FIXED (`d3377d3` + vendor `2cf86db`)**:
  - **`C-01` (Fixed)**: Post-DR decisions previously reused `dr:<event_id>` as `request_id`, causing subsequent setpoint changes (`21 → 22°C`) to be treated as duplicates. Fixed by appending monotonic `:o<offer_seq>` per decision cycle while preserving retry idempotency.
  - **`C-02` (Fixed)**: Prompt action menu previously used static `permissions` instead of phase-bound `control_capabilities`, offering `accept_dr` even after expiry/decline. Fixed across `as1_bridge.py`, `as1_runtime.py`, `policy.py`, and vendor `EnergyAgent`.
- **Immediate unexecuted next step when paused**:
  - Re-running the **repaired Stage C** live on RCP (`d3377d3`+ code has offline acceptance `accepted`, zero live runs yet), then replacing `Stage C`'s `1R1C + ideal_room_tracking + synthetic_constant` fixture inputs with our **validated real-building `2R2C + WCC + coupled activity/appliance` cohort**.

---

## 3. Progress Completed Since Oct 13 on the Physical, Appliance & Regional Simulation Stack

While the LLM-agent track was paused, the physical and empirical simulation stack matured substantially on `research/unified`:

### 3.1 Validated Building Physics & Control (`thermal/` + `study/`)
- **ISO 13790 Two-Node Thermal Model (`2R2C`)** ([rc.py](file:///home/zhang/llm_abm/src/urban_energy/thermal/rc.py), [backend.py](file:///home/zhang/llm_abm/src/urban_energy/thermal/backend.py), [regional_480.py](file:///home/zhang/llm_abm/src/urban_energy/study/regional_480.py)):
  - Separate air node (`C_air`) and structural mass node (`C_mass`, heavy/medium/light/very-light by GEAK/era/emitter), radiative/convective split for internal gains, solar gains, and emitters (`radiator` vs `floor` heating).
  - **Weather-Compensated Control (`WCC`, `α = 0.25`)**: Blends outdoor heating-curve supply temperature (`1 - α`) with room-temperature feedback (`α = 0.25`), calibrated against the Sion Swiss heat-pump field rebound experiment ([baseline_validation.py](file:///home/zhang/llm_abm/src/urban_energy/study/baseline_validation.py), where `α = 0.25` reproduces realistic ~1.12–1.24× rebound vs steeper ideal-thermostat `α = 1.0`).
  - **Dynamic Carnot Heat Pump COP (`1.8–5.5`)** varying with outdoor temperature and emitter supply temperature, plus **reversible summer cooling** (`COP = 3.0`), automated **facade shading blinds**, **48h rolling heating-season gate**, and **occupied evening airing** (`17:00–22:00`, up to `+0.25 ACH` on air node).
- **V1 Empirical Validation Suite** ([baseline_validation.py](file:///home/zhang/llm_abm/src/urban_energy/study/baseline_validation.py)):
  - 8-benchmark validation covering 27-commune Vaud GRD household electricity & gas meters, RegEner heating EUI & peaks by vintage, ETHZ-EKZ 15-min load & cold-day HP peaks, Sion DR rebound trial, Vaud PV yield, and summer overheating.

### 3.2 Accelerated Respondent-Conditioned Non-HVAC Simulator (`nonhvac_fast`, `da88c30`)
- **Pure-NumPy Batch Engine** ([src/urban_energy/nonhvac_fast/](file:///home/zhang/llm_abm/src/urban_energy/nonhvac_fast/), documented in [NONHVAC_FAST_SIMULATOR_ZH.md](file:///home/zhang/llm_abm/docs/studies/NONHVAC_FAST_SIMULATOR_ZH.md)):
  - Accelerates the full parameterized non-HVAC pipeline by **`82,358×`** (`1,837` households × `365` days compiled in `5.64 s` and simulated in `6.42 s` on 12 CPU cores; `< 1 s` for a 9-day `829`-household cohort!), **retiring the legacy 16-donor / 21-day replay pool** for all matched comparative experiments.
  - Centralizes all `118` physical appliance power, duration, cycle-phase, lighting, base-load, and sensible-gain constants (`0.90` non-wet, `0.50` private wet) in hot-swappable [params.py](file:///home/zhang/llm_abm/src/urban_energy/nonhvac_fast/params.py) (`ApplianceParameters`), with isolated SHA-256 per-household RNG streams (`chains`, `jitter`, `appliances`, `load`, `optional`) and explicit `5`-channel wet-cycle accounting (`dishwasher`, `washer`, `dryer`, `shared_washer`, `shared_dryer`).
- **Legacy Regional Replay Pool** (`outputs/joint_weeks_2026-11-28/`): Retained only for already-published 2050 HERUS dashboard outputs (`16` donors × `10` replicates + `65%` WFH twins).

### 3.3 Five Unified DR Arms & Eight Macro 2050 Scenarios
- **3 Representative Evaluation Weeks** (+ recovery tail):
  - **Winter peak week**: Jan 15–21 (`< 19°C` occupied cold exposure `K·h/dw`)
  - **Spring solar week**: Apr 16–22 (midday PV surplus absorption)
  - **Summer heatwave week**: Aug 7–13 (`> 28°C` occupied overheating exposure `K·h/dw`)
- **5 Unified DR Mechanisms**:
  1. `baseline`: Normal control, original wet-appliance schedule.
  2. `voluntary_dual`: Midday preconditioning (`13:00–15:00`) + evening setback (`17:00–22:00`) within survey tolerance (`19–26°C` guardband, respecting evening refusal) + HEMS-consented wet-appliance shifting.
  3. `direct_2h_sync`: `+5 K` supply preheat (or `23°C` precool) `13:00–15:00` + synchronous `17:00–19:00` HP stop + direct wet-appliance deferral across `17:00–22:00`.
  4. `direct_2h_staggered`: Buildings split into 3 equal groups (`17:00–19:00`, `17:30–19:30`, `18:00–20:00` stops, 30-min stagger) to suppress citywide synchronization rebound spikes.
  5. `direct_5h`: Full `17:00–22:00` 5-hour HP stop + direct wet-appliance deferral.
- **8 Macro Scenarios (`2 × 2 × 2`)**:
  - `1% Growth · Moderate Climate (TMYx)` (`32,146` buildings, `151,293` dwellings) vs `2% Growth · High Warming (MeteoSwiss CH2025 Pully GWL 2.5, ~RCP 6)` (`40,705` buildings, `195,464` dwellings)
  - `Economic-Only (TE)` vs `Behavioral + Social (M1+M2+M3)` technology adoption
  - `Routine Occupancy` vs `Expanded WFH (65%)`
  - Plus **STALAN2012 Urban / Intermediate / Rural** municipality equity breakdown.

### 3.4 Existing Closed-Loop Matched Cohort Harnesses Ready for LLM Pairing
Two intermediate closed-loop harnesses already bridge `runner.py` (`run_closed_loop`) with real survey-matched buildings:
- **21-Household Accepted Frozen Cohort** ([experiment.py](file:///home/zhang/llm_abm/src/urban_energy/study/experiment.py), `outputs/handoff19_independent_2026-10-21/attempt_01/ACCEPTED_RUN.json`): Shared 14-day warmup checkpoint branching into `no_dr` vs `daily_peak_17_22_v1` (7 consecutive days of `17:00–22:00` DR + 72h recovery tail) on heterogeneous `2R2C` + `WCC` survey-matched households.
- **Paired Thermal + Wet-Appliance Closed-Loop Pilot** ([joint_thermal.py](file:///home/zhang/llm_abm/src/urban_energy/study/joint_thermal.py), [joint_target.py](file:///home/zhang/llm_abm/src/urban_energy/study/joint_target.py)): Feeds paired wet-appliance replay (`BehaviorFrame` occupancy + internal gains + non-HVAC meter) directly into `run_closed_loop`!

---

## 4. Technical Bridge Checklist: Connecting LLM-Agents to Our Mature DR Setup

> [!TIP]
> Because `ThermalBackend` ([backend.py](file:///home/zhang/llm_abm/src/urban_energy/thermal/backend.py)) **already supports `rc_2r2c`, `carnot` COP, `cooling`, `blinds`, `ventilation`, and `WCC` terminals**, we do **not** need to rewrite physics to run LLM-agents under the exact Lausanne settings! Only four thin integration bridges need attention:

1. **Upgrade LLM Stage Configs from Synthetic `1R1C` to Matched `2R2C + WCC` Cohort**:
   - Replace `Stage C`'s `rc_1r1c` + `ideal_room_tracking` + `synthetic_constant` source with our matched survey cohort (`pilot21` or a stratified 24–60 household subset drawn from the `849` verified crosswalked `agentsV3.json` ↔ QBuildings cohort, stratified by `SFH/MFH × Thermal Mass × Urban/Intermediate/Rural × Routine/WFH`).
   - Reuse `experiment.py`'s **shared 14-day deterministic warmup checkpoint** (run warmup offline with zero LLM calls, then branch at Day 1 `00:00` into `SurveyFeedbackPolicy`, `LLMResidentPolicy`, and `AS1 EnergyAgent`!).
2. **Align DR Event Schedules with Our 5 Unified DR Arms**:
   - Map `voluntary_dual` (midday `13:00–15:00` preconditioning offer + evening `17:00–22:00` setback offer) and `direct_2h_staggered` / `direct_5h` (mandatory utility curtailment window where the agent cannot block the physical compressor cut during the lock window, *but* can anticipate/pre-heat beforehand, adjust setpoints afterward, or shift wet appliances!) into `DRSessionManager` / `ActionResolver`.
3. **Optional Wet-Appliance Action Extension (If Studying Cross-Device Trade-offs)**:
   - Currently `ActionType` in `runner.py` covers `request_local_setpoint`, `accept_dr`, `decline_dr`, `withdraw_dr`, `hold`. Adding a lightweight discrete action `defer_wet_cycle` (or daytime target window selection for eligible dishwasher/laundry jobs from `joint_weeks_2026-11-28`) enables true HVAC-vs-appliance behavioral substitution.
4. **Throughput, Concurrency & Token Economics on RCP / Local vLLM**:
   - In Stage C, `2` AS1 agents × `12` ticks took `16` calls (`~13.5k` total tokens, `33 s` at concurrency `1`).
   - Across a **7-day evaluation week** (`168 h`), event-driven gating in `policy.advance()` (only calling the LLM on activity transitions, comfort breaches after `discomfort_trigger_s`, DR offer arrivals/expiries, and `decision_cooldown_s = 900–1800 s`, skipping sleeping hours unless severe breach) keeps calls to ~`8–15` calls/agent/day (`~60–100` calls/agent/week).
   - With `ConcurrencyLimiter` (`max_in_flight = 8..16` on RCP or a local/RCP vLLM instance serving `Qwen3.6-35B-A3B-fp8`), a **30–60 household × 7-day** paired arm completes in **~10–25 minutes**!
   - **Privacy/Authorization check**: Before sending new `agentsV3.json` biographies beyond `persona_id` `1` & `2` to an external endpoint, confirm authorization scope (EPFL RCP internal endpoint vs external commercial APIs).

---

## 5. Quick-Start Commands for the Next Agent Session

```bash
cd /home/zhang/llm_abm

# 1. Verify environment & offline preflight (zero API calls)
export URBAN_ENERGY_ROOT="$PWD"
export PYTHONPATH="$PWD/src:$PWD/vendor/agentsociety_v1/packages/agentsociety:$PWD/vendor/agentsociety_v1/packages/agentsociety-community"
export PYTHONDONTWRITEBYTECODE=1 JAX_PLATFORMS=cpu

.venv/bin/python -m pytest \
  tests/preflight/test_preflight.py \
  tests/behavior/llm/ \
  tests/simulation/test_dr_session.py \
  tests/integration/test_dr_shared_loop.py -q

# 2. Inspect existing Stage C live-smoke config & post-Stage-C fixes
less configs/live_stage_c_as1.yaml
less docs/reviews/REVIEW_2026-10-13_STAGE_C_FIX_ACCEPTANCE.md
less docs/handoff/13_SHARED_DR_INTERFACE_M6.md

# 3. Run repaired Stage C live verification on RCP (ONLY after user confirms live window/budget)
# (Loads RCP_API_KEY from gitignored llm_abm_smoke_apikey.txt inside process without printing)
```

### Key Reference Files Index
- **LLM Runtime & AS1 Bridge**: [as1_runtime.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py), [as1_live.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_live.py), [as1_bridge.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_bridge.py), [policy.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/policy.py), [persona.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/persona.py), [client.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/client.py), [live_budget.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/llm/live_budget.py)
- **Closed-Loop Core & Shared DR**: [runner.py](file:///home/zhang/llm_abm/src/urban_energy/simulation/runner.py), [dr_session.py](file:///home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py), [action_resolver.py](file:///home/zhang/llm_abm/src/urban_energy/simulation/action_resolver.py), [backend.py](file:///home/zhang/llm_abm/src/urban_energy/thermal/backend.py)
- **Empirical Survey Policy**: [survey_feedback/policy.py](file:///home/zhang/llm_abm/src/urban_energy/behavior/survey_feedback/policy.py), [cohort.py](file:///home/zhang/llm_abm/src/urban_energy/study/cohort.py), [experiment.py](file:///home/zhang/llm_abm/src/urban_energy/study/experiment.py), [joint_thermal.py](file:///home/zhang/llm_abm/src/urban_energy/study/joint_thermal.py)
- **Regional 2050 8-Scenario Engine**: [regional_480.py](file:///home/zhang/llm_abm/src/urban_energy/study/regional_480.py), [baseline_validation.py](file:///home/zhang/llm_abm/src/urban_energy/study/baseline_validation.py), [weather_morph_ch2025.py](file:///home/zhang/llm_abm/src/urban_energy/study/weather_morph_ch2025.py)
- **Personas & Crosswalk**: [entity_crosswalk.csv](file:///home/zhang/llm_abm/data/local/derived/entity_crosswalk.csv), `data/local/raw/personas/agentsV3.json`


---

## 6. Forensic Audit Addendum: Automation, Tenure/Age Grounding & Pre-Run Repairs

Joint audit of `references/legacy_chat/chat.md`, `HVAC_survey/Paper_capability.tex`, `data_survey_for_llm.csv` (`n = 985`), `agentsV3.json`, and the current runtime surfaced six critical facts that must guide experimental design before launching comparative runs:

### 6.1 Empirical Ground Truth in `data_survey_for_llm.csv` (Before Any LLM Call)
- **The Willingness–Capability Paradox**: General DR willingness (`Very likely`: `25.9%` Tenants vs `29.1%` Homeowners; `26.7%` `<65` vs `27.1%` `65+`) and stated HEMS heating consent (`21.0%` Tenants vs `20.2%` Homeowners) are nearly equal across groups, **yet structural capability diverges sharply** — even *within* the `Very likely` subgroup (`172` Tenants vs `72` Homeowners):
  - Individual heating control: **`30.8%` Tenants vs `59.7%` Homeowners** (`House vs Apartment` adjusted `OR = 13.49***` in `Paper_capability.tex`).
  - Shared building washer/dryer (`washer_dryer_shared`): **`61.0%` Tenants vs `34.7%` Homeowners** (`48.3%` full sample).
  - Fixed building laundry booking slots (`fixed_time_use_washer_dryer`): **`41.9%` Tenants vs `9.7%` Homeowners** (`28.2%` full sample).
  - Continuous `17:00–20:00` evening presence: **`89.8%`** in households with a `65+` member (`n = 216`, including `64` in pre-1980 collectively heated apartments) vs **`65.0%`** without.
- **The Automation Readiness Chasm**: Out of `204` respondents willing to let HEMS control heating, only **`18`** actually report `hems_has = Yes`, only **`9`** also have individual heating control, and only **`4`** (`0.4%`) also have a heat pump. Thus automation must be studied via **conditional counterfactual regimes (`A0 Manual` / `A1 Survey-Anchored` / `A2 Programmable Timer` / `A3 Consented HEMS Auto-Dispatch`)**, never via fabricated 2050 smart-home market-share forecasts.
- **Survey Date Provenance Note**: `Paper_capability.tex` records the survey date as June 2025 (`984` retained vs `985` rows in CSV); keep "2024 building-stock baseline" distinct from the survey wave date in manuscript prose.

### 6.2 Five Required Code/Data Repairs Before Running Comparative Experiments
1. **Structured Survey Re-hydration (Do Not Rely on `agentsV3.json` Alone)**:
   - Lexical audit of all 985 `agentsV3.json` `background_story` strings shows `0` mentions of `tenant`/`homeowner`/`HEMS`/`smart meter`/`demand response` and `0` shared-laundry restrictions. Build a structured respondent profile directly from `data_survey_for_llm.csv` + `normalization.py` (preserving `unknown` vs `skip` vs `refusal`) and map `hh_0000` runtime IDs cleanly to `1..985` via `entity_crosswalk.csv`.
2. **Enrich `AS1` Comfort/DR Decision Hook (`as1_runtime.py:1040–1231`)**:
   - Currently `AS1`'s comfort prompt omits current activity, presence, cumulative occupied degree-hours, appliance deadlines, and prior-day DR episode summaries (ironically seeing *less* explicit state than `policy.py`). Surface identical structured state and feasible action sets across `SurveyFeedbackPolicy` (`P1`), `LLMResidentPolicy` (`P2`), and `AS1` (`P3`), and bind scenario `permissions` to actual `Heating_control` / automation regime rather than granting universal `cohort.py:645` permissions.
3. **Upgrade Cohort Builder from `1R1C` to Matched `2R2C + WCC` (`48–80` Stratified Respondents)**:
   - Note that the frozen `pilot21` configs still specify `rc_1r1c` (`17` tenants, `4` owners, `2` HPs, uniform `19–22°C` band) and policy-specific warmup checkpoints cannot be hot-swapped across policy classes; share the **physical** post-warmup `2R2C` state (`T_air`, `T_mass`) across `P0–P3` on a balanced `48–80` household sample stratified across `Paper_capability.tex`'s 4 configurations (`HP/No-HP × Individual/Collective`).
4. **Decouple & Repair Wet-Appliance Automation Semantics**:
   - Fix the four `regional_480.py` shortcuts in the matched cohort runner: (i) do not gate wet-appliance consent on HVAC willingness; (ii) allow consented HEMS/timer cycle *starts* during daytime absence/sleep while keeping *loading/unloading* tied to awake presence; (iii) enforce `washer_dryer_shared` & `fixed_time_use_washer_dryer` booking windows; (iv) do not default skipped/refused delay fields to `1 hour`.
5. **Anti-Stereotype Causal Architecture & Label-Swap Diagnostic**:
   - Drive tenure/age differences through **observed structural, physical, authority, and temporal constraints** rather than asking the LLM to role-play demographic stereotypes; run a paired demographic **label-swap diagnostic** (`tenant ↔ homeowner`, `young ↔ senior` with constraints held fixed) to quantify model-prior sensitivity transparently.


---

## 7. Finalized Two-Paper Strategy, Pruned Run Matrices & `nonhvac_fast` Shared-Physics Spec

### 7.1 Three-Layer Persona, Habit & Event Architecture (Option 1A; No Second Environment LLM)
To prevent **energy focalism** (tabular schedule/DR dumps turning living personas into 24/7 thermostat bots) while preserving 100% of empirical survey constraints and causal identifiability:
- **Layer 1 — Organic Biography (`agentsV4`, 180–280 words, ~80% ordinary life) via Two-Stage Iterative Pipeline**:
  - *Stage A (Iterative Template & Pilot Co-Design)*: Rather than assuming a one-shot rewrite works immediately, `Gemini Carbon` leads iterative drafting of the information-layout template and pilot biographies (`16–64` stratified households) with `GPT-6.3-Astra` auditing constraint fidelity and anti-focalism (`V3` vs `organic V4` vs `V4 + raw tables`, retaining `agentsV3.json` unchanged for provenance) until closed-loop agent behavior is verified as natural and reasonable.
  - *Stage B (RCP/ICP Full Open-Model Batch Scaling & Audit)*: Once the template and pilot closed-loop behavior are locked, evaluate full open-weights frontier models on RCP/ICP (**`Kimi K3.1` / `DeepSeek-1214` / `Qwen4` / `GLM 5.3`**) for batch-polishing the full `829` (`985`) cohort — verified via joint `Carbon × 6.3-Astra` rubric inspection plus a small-scale closed-loop behavioral equivalence test (falling back to `Carbon`-authored + `Astra`-reviewed batch generation where needed).
- **Layer 2 — Deterministic Python Habit & Affordance Gatekeeper (System 1)**: Holds exact device inventories, `Heating_control` authority, `washer_dryer_shared` / `fixed_time_use_washer_dryer` restrictions, `hems_has`, per-device delegation consent, and survey-anchored latent chore demands. Routine habits execute silently on autopilot with **zero LLM calls**.
- **Layer 3 — Event-Driven Situational Interrupts & Factual Episode Memory (System 2)**: Wakes the resident LLM **only** when attention is warranted (new DR offer, `>= 30 min` occupied discomfort outside band, rejected/clipped control feedback, or chore deadline collision), passing a 2–3 sentence lived-experience cue + permissible actions (`60 min` hysteresis cooldown). Episodic DR records store strictly **factual outcomes** (`offered_delta_K`, `accepted_delta_K`, `minutes_below_personal_band`, `rejected_or_clipped_actions`, `time_to_comfort_recovery`), never pre-scripted reluctance conclusions.

### 7.2 Paper 1 — `Building Simulation 2027` (8 Pages, Deadline: `15 January 2027`)
- **Core Scientific Question (Making LLM & HVAC Control Inseparable + Answering Reviews 1, 2, 3)**:
  - *Does experience-conditioned occupant adaptation materially change the heating flexibility delivered under different HVAC control architectures?*
  - Note on [wcc_terminals.py](file:///home/zhang/llm_abm/src/urban_energy/controls/equipment/wcc_terminals.py#L43): Both `α = 0.25` and `α = 1.0` run within the weather-compensated supply-curve terminal (`α = 0.25` attenuates room-air feedback by 75%; `α = 1.0` gives full room-air feedback within WCC; `Individual vs Collective` authority is orthogonal). Under `α = 1.0`, overrides and post-event recovery respond briskly, so memoryless `SurveyFeedbackPolicy` (`P1`) and `AS1` stay closer. Under realistic attenuated `WCC (α = 0.25)` or restricted authority, delayed recovery and ineffective/clipped overrides accumulate across evenings, feeding `AS1`'s factual episode memory on Days 2–7 and testing the **Policy × Controller Interaction**:
    $$\mathcal{I} = (F_{\text{AS1},\,0.25} - F_{\text{P1},\,0.25}) - (F_{\text{AS1},\,1.0} - F_{\text{P1},\,1.0}), \qquad \mathcal{M}_{\alpha} = F_{\text{AS1},\,\alpha} - F_{\text{AS1-M}^-,\,\alpha}$$
- **Minimal 8-Page Experimental Matrix (`Tier S = 64` matched households = `4 × 16` across `HP/No-HP × Individual/Collective`, 1 historical winter week Jan 15–21 + 48h recovery, daily `17:00–19:00` up to `2 K` heating setback, 3 seeds `202701–202703`, NO wet-appliance DR, identical respondent-specific `nonhvac_fast` ordinary trajectories across all policies)**:
  - `P1` (`SurveyFeedbackPolicy`): `B, V` × `α ∈ {0.25, 1.0}` × `3` seeds = **`12` CPU runs** (+ optional `6` CPU `P1+` runs adding a reduced-form prior-discomfort logit penalty $-\beta D_{i,d-1} - \gamma I^{\text{withdraw}}_{i,d-1}$ to test how much a simple memory heuristic captures).
  - `AS1` (with factual DR episode memory): `B, V` × `α ∈ {0.25, 1.0}` × `3` seeds = **`12` LLM decision runs**.
  - `AS1 M−` (prior DR episodes withheld; shares `AS1` `B`): `V` × `α ∈ {0.25, 1.0}` × `3` seeds = **`6` LLM decision runs**.
  - **BS 2027 LLM Total**: **`18` primary decision-only LLM runs (`T = 0`)** (`~82.9k` calls, `~11.52 A100 GPU-h` / `~4.14 CHF`) + **16-household `T = 0.3` closed-loop stochastic sensitivity** (`B/V × α ∈ {0.25, 1.0} × 3` seeds, `+1.92 GPU-h` / `+0.69 CHF`) = **`~13.44 A100 GPU-h` (`~4.83 CHF`, `< 8.5 h` on 2× A100s)**! Report strictly at the `64`-household / `4`-stratum per-dwelling scale (`W/dwelling`, `kWh/dwelling`, `K·h/dwelling`, retention `%`) — **no citywide MWh extrapolation**.
- **Reviewer-by-Reviewer & Double-Blind Alignment**:
  - *Review 1* (Why LLM / rule comparison / survey & prompt detail / reproducibility / validation): Answered via paired `P1` + `P1+` + `AS1` + `AS1 M−` comparison, a **0.5-page worked single-household prompt/decision box** inside the 8 pages (neutral third-person or anonymized citation of the BuildSys workshop paper per BS 2027 strict double-blind rules; no separate ConfTool supplementary PDF exists), `temperature = 0` primary decoding + `T = 0.3` closed-loop check + `5×` repeat audit on `200` frozen prompts (`T = 0, 0.3, 0.7`) + deterministic physical replay of logged JSON decisions.
  - *Review 2* (Novelty + validation & metrics): Answered via a compact 6-layer validation & metrics table (survey grounding, `nonhvac_fast` oracle parity, Swiss EUI/HP-peak/Sion rebound benchmarks, frozen-prompt reliability, held-out survey calibration, and paired event kWh / rebound / occupied `K·h` / retention metrics).
  - *Review 3* (Simplify exposition for 8 pages): Strip all AgentSociety internals, wet-appliance shifting, 2050 scenarios, and 829-agent funnels; present **one 3-box closed-loop diagram** (`Occupant Decision ⇄ Building & WCC Control ⇄ Experienced Outcome & Episode History`), 3 figures + 1 validation table across 8.0 pages.

### 7.3 Paper 2 — *npj Urban Sustainability* ("AI for Sustainable Urban Planning", Deadline: `01 March 2027`)
- **Focused Five-Arm Near-Term Winter Design (`B / V / T / A + D`) + Conditional `2035` Summer Companion**:
  - **Cut from main matrix**: `voluntary_dual` midday PV preheat, `direct_5h`, 2050 macro diffusion cross-products, and synthetic 65% WFH cross-products (reserved for the separate HERUS 2050 study).
  - **Retained unified near-term winter service**: Daily evening peak window (`17:00–19:00`, 7 days + 48h recovery), combining heating response + eligible wet-cycle deferral subject to actual deadlines across **5 arms**:
    1. **`B` (Baseline)**: Normal heating and appliance operation.
    2. **`V` (Voluntary Today)**: Standard peak request under existing household authority, shared-laundry rules, and manual operation.
    3. **`T` (Transparent Governance)**: `V` + honest expectation framing, explicit opt-out right, and recovery clarity (tested across paraphrased message variants; structural null `T = V` in `P1`).
    4. **`A` (Assisted / Consented Automation)**: `V` + conditional provision of consented device-specific scheduling & heating automation *where technically and institutionally compatible* (unlocking unattended starts without inventing access to collective boilers or fixed shared-laundry slots).
    5. **`D` (Direct 2h HP Curtailment Benchmark)**: Standardized 2h peak heat-pump curtailment on technically eligible equipment while preserving normal household agency *before and after* the lock — enabling decomposition of **Behavioral vs. Physical Rebound** ($R_{\text{behavioral}} = R_{D,\text{adaptive}} - R_{D,\text{frozen}}$, where `D_frozen` runs free on CPU!).
  - **Conditional `2035` Summer Heatwave Companion (`Option S2`, `Tier S = 64` directly matched HERUS households)**: Slicing exact building-level pre-summer `2035` adoption from HERUS (`hp_adoptionYear`, `pv_adoptionYear`; ~33.7% HP, ~34.9% PV) while preserving surveyed standalone AC ownership (`160/829`) and avoiding heating-derived DR calibration claims (`B_summer` vs `A_summer`, `~12.84 GPU-h` / `~4.61 CHF`, added once the core winter spine is locked).
- **Integrated 4-Layer Structural & Physical Equity Mechanism (Level 3)**:
  - Tracks **households**, **eligible events/cycles**, and **flexible kWh** simultaneously across a **7-stage Flexibility Funnel** governed by four nested structural layers:
    1. *Technical Opportunity* (heat-pump/electric heating & appliance cycle demand),
    2. *Authority & Institutional Access* (`Individual vs Collective` heating control `30.8% vs 59.7%`, shared washer/dryer `61.0% vs 34.7%`, fixed basement laundry booking slots `41.9% vs 9.7%`),
    3. *Physical & Temporal Exposure* (**`2R2C` envelope loss & thermal inertia + `WCC` feedback sensitivity + emitter response + continuous evening occupancy/age exposure** — quantifying standardized physical susceptibility $D_i^*, \Delta T_{i,\max}, \tau_{i,\text{recovery}}, E_{i,\text{rebound}}$ for an identical action!),
    4. *Sustained Experience-Driven Participation* (multi-day retention, tolerance narrowing, overrides, behavioral rebound under `D`, and delivered kWh per unit comfort burden across tenure, presence groups, and Lausanne-region municipalities, paired with CPU counterfactual/Shapley barrier decompositions and a demographic label-swap diagnostic).
- **Conference-to-Journal Boundary Hygiene**: Because *npj* submits (`Mar 1, 2027`) before `BS 2027` notification (`Mar 22, 2027`), write 100% independent prose, figures, and tables (different winter week/seeds `202721–202731`, AS1-generated whole-home lifestyles + wet appliances, `829`-household cohort, `B/V/T/A/D` interventions, 4-layer funnel), cite the `BS 2027` submission and the colleague's Parameterized Preprint explicitly, and provide companion manuscripts confidentially in the *npj* cover letter.

### 7.4 Revised Conservative `Qwen4-35B-A3B-FP8` RCP/ICP Compute Budget
Using the same conservative derated throughputs (`0.8 calls/s/A100` for 12 daily planning calls, `2.5 calls/s/A100` for 8 event/comfort calls, `+25%` batching overhead, `80%` cluster utilization, `0.359 CHF/A100-h`, zero prefix-cache credit; requires suppressing planning calls during frozen-routine replay and parallelizing across households):

| Campaign Block | Routine Sets ($R$) | Online Event Runs ($E$) | A100 GPU-h | Est. Cost (CHF) |
|---|---:|---:|---:|---:|
| **BS 2027 Tier S Primary (`64` hh × 9d, `T = 0`, fast routines)** | `0` | `18` | `11.52` | `4.14` |
| **BS 2027 Stochastic Sensitivity (`16` hh × 9d, `T = 0.3`)** | `0` | `12` (¼ cohort) | `1.92` | `0.69` |
| **Journal Tier S `Mode M` (`64` hh × 9d, `B/V/T/A` × 3 seeds)** | `3` | `12` | `16.68` | `5.99` |
| **Journal Tier S `Mode F` (`64` hh × 9d, adaptive `B/V` × 3 seeds)** | `6` | `6` | `21.84` | `7.84` |
| **Journal Tier L `Mode M` (`829` hh × 9d, `B/V/T/A` × 1 seed)** | `1` | `4` | `72.02` | `25.85` |
| **Journal Additional `D` Benchmark (`Tier S × 3` + `Tier L × 1`)** | `0` | `3 + 1` | `10.21` | `3.67` |
| **Optional `2035` Summer Heatwave Companion (`Tier S`, `B_s/A_s` × 3)** | `3` | `6` | `12.84` | `4.61` |
| **Combined Full Portfolio Total** | — | — | **`147.03`** | **`52.79`** |

- **Wall-clock**: **`~3.8 days` on 2× A100 pods** for the entire full portfolio including `D` and the summer companion (`~3.5 days` winter-only; `< 8.5 hours` for all of `BS 2027`; keep **`250 GPU-h / ~90 CHF`** allocation ceiling, gated by the `16–32 hh × 48h` end-to-end benchmark).

### 7.5 `urban_energy.nonhvac_fast` × `AS1` Shared-Physics Integration Spec & Execution Sequence
Replace `as1_runtime.py::_build_frame()`'s toy `150 W + activity_power_W` lookup with a shared `HouseholdApplianceRuntime` backed directly by [src/urban_energy/nonhvac_fast/](file:///home/zhang/llm_abm/src/urban_energy/nonhvac_fast/):
- **Module Split**:
  - *`P1`-only behavioral generator*: `behavior.hourly()` (GMM + hourly Markov occupancy + 6 CatBoost activity chains) and `behavior.jitter()` — run via `compile_population(..., survey=...)` + `simulate()` on the `829`-household bundle to produce respondent-conditioned `P1` baselines (and shared ordinary routines for `BS 2027`) in `< 1–5 s`.
  - *100% shared equipment physics & accounting (`P1` and `AS1`)*: `params.ApplianceParameters` (locked parameter hash), `render.Home`, `render.base()`, `render.refrigerator()`, `render.screens()`, `render.kitchen()`, solar-angle lighting, `events.sample_program()`, `events.cycle_profiles()`, `events.cook_event()` energy/duration distributions, and `5`-channel wet accounting ($P_{\text{private}} = P_{\text{nw}} + \sum_{j=0}^2 P_{\text{wet},j}$, $P_{\text{shared}} = \sum_{j=3}^4 P_{\text{wet},j}$, $Q_{\text{private}} = 0.90 P_{\text{nw}} + 0.50 \sum_{j=0}^2 P_{\text{wet},j}$ fed into `HouseholdBehavior.non_hvac_sensible_gain_W`).
- **Four Critical Engineering Safeguards**:
  1. **No Frequency Double-Discounting (`Trap A`)**: Distinguish **Opportunity** activities (`leisure_home`, `work_home` → apply session selection probabilities) from **Commitment** chores (`laundry`, `dishwasher`, `cook`, driven by survey-calibrated latent due demands in Python Layer 2 so an explicit AS1 chore commitment is not multiplied a second time by `rate("washer")`, which would shrink usage to $p^2$). Keep `EXCLUDED_LOAD_APPLIANCES = {"microwave", "kettle"}` identical across `P1` and `AS1` because `_defaults.py` already accounts for them inside `ENABLE_SMALL_KITCHEN_PLUG_EVENTS`.
  2. **Causal Wet-Cycle State Machine & 1-Tick Lookahead (`Trap B`)**: Offline `ledger.schedule()` inspects future awake slots across the whole horizon and `runner.py` freezes `BehaviorFrame` before `policy.decide()`. Use batch `render()` for frozen ordinary routines (`Mode M`, subtracting baseline `traces.wet_w[:, :, :3]` before adding dispatched private wet profiles), and wrap live wet jobs in a causal state machine (`REQUESTED → READY/LOADED → DEFERRED/RESERVED → RUNNING → COMPLETED`, indexed by elapsed seconds across split sub-steps, surfacing controllable jobs one slot before start, and keeping unknown survey delay fields distinct from `1440 min` consent).
  3. **Occupancy Metabolic-Gain Parity**: Align boolean vs person-count occupancy heat-gain semantics in `ThermalBackend` for matched `BS 2027` runs so occupant metabolic gains cannot confound HVAC behavioral differences.
  4. **Staged `P0` → `P1` Execution Critical Path**:
     - **`P0` (For `BS 2027`, before Jan 15)**: Verify `64`-hh crosswalk (`984` vs `985` reconciliation) & `2R2C + WCC` authority setup → plug respondent-specific `nonhvac_fast` replay source into `runner.py` → implement decision-only `AS1` mode with factual DR episode memory + `AS1 M−` + deterministic JSON decision replay → run `16–32 hh × 48h` benchmark gate → execute the `18` LLM + `12` (`+6 P1+`) CPU runs!
     - **`P1` (For *npj Urban Sustainability*, before Mar 1)**: Implement shared `Opportunity/Commitment` appliance intent adapter + causal online wet-cycle scheduler & per-device permissions → run `Mode M` (`Tier S` + `Tier L` `829` hh across `B/V/T/A/D`) + `Mode F` (`Tier S` `B/V`) + optional `Tier S` `2035` summer heatwave companion + CPU structural/Shapley barrier decompositions and label-swap diagnostic.

### 7.6 Three-Paper Ecosystem & Two-Stage Equity Differentiation (`Survey` → `Parameterized Preprint` → `*npj*`)
- **Placement of `HVAC_survey/Paper_capability.tex`** (`4,932` prose words, `8` figs, `7` tables, `10` logistic regressions):
  - **Recommended Path 1A (Standalone Interdisciplinary Article — e.g., *Buildings & Cities*, *Energy Policy*, or *ERSS*)**: Expand the 303-word Methodology (reconciling `984` vs `985` denominators, tenant vs owner `"Don't know"` missingness `24.6% vs 4.0%`, and the 3-definition HP sensitivity check `49.1% / 50.0% / 48.3%` collective control) and add one unused bombshell subsection already in the CSV — the **Willingness–Capability Collapse** (`25.9%` Tenants vs `29.1%` Owners are *Very likely* to join DR, yet `HP + Individual Control` among those willing households drops from `23.6%` for Owners to `3.5%` [`6/172`] for Tenants!).
  - **Alternative Path 1B (Merged with Vasantha's Parameterized Simulation Paper — *Energy and Buildings* / *Applied Energy*, never merged into *npj*)**: Viable if Vasantha & Prof. Sonta prefer one flagship engineering paper, **provided** survey prose is compressed by ~70% (~1,500 words + 1–2 main figures, moving regression tables to Supplement) so the manuscript stays ~7,000 words and does not delay the pre-March-1 technical preprint.
- **Two-Stage Equity Progression Across the Two Simulation Papers**:
  - **Colleague's Parameterized Simulation Preprint = *First-Order Structural & Physical Capability Equity***: Owns full `nonhvac_fast` + `2R2C + WCC` derivation, the 8-benchmark evaluation suite, **and** substantive capability-stratified equity results (`HP × Control`, `Private / Shared-Flexible / Shared-Fixed Laundry`, `Tenure`, `Urban/Intermediate/Rural`, `Older-member presence` → baseline profiles, household vs building-mediated deliverable `kWh`, standardized physical thermal susceptibility $\Delta T_{\max}, D_i^*, \tau_{\text{recovery}}$, equipment rebound, and static access counterfactuals under stable `SurveyFeedbackPolicy` propensities).
  - **Our *npj Urban Sustainability* Paper = *Second-Order Experiential, Adaptive & Governance Equity***: Uses a harmonized rerun of `P1` (`+ P1+` reduced-form discomfort heuristic, exported as a clean versioned package directly reusable by Vasantha's preprint!) as its explicit **Day-1 / memoryless equity null benchmark** (*npj* Fig. 2), then tests how **group equity gaps** $G_{m,a,d} = \bar{Y}_{g_1,m,a,d} - \bar{Y}_{g_2,m,a,d}$ evolve over repeated lived experience ($\Delta G_{\text{adaptive}}, \Delta G_{\text{memory}}$ across Days 1–7: persistence, amplification, or rank reversal, *npj* Fig. 3–4), separates **behavioral rebound from physical equipment rebound** under direct curtailment `D`, and evaluates **governance remediation** ($\Delta G_{a \mid V}$ for `T` transparency vs `A` consented automation vs `D` direct dispatch, *npj* Fig. 5–6).

### 7.7 Inspectable Schedule-Rigidity Hook & Hybrid Three-Metric `K·h` Comfort Framework
1. **Parallel Non-Thermal Friction — Persistent `WetJob` Queue & Schedule-Rigidity Interface (`P1` + `AS1` `Mode M/F`)**:
   - Empirical basis in `data_survey_for_llm.csv`: `175` *"All away during day"* respondents report weekday peak-start laundry (`17:00–18:00`) **`43.2%`** of the time vs **`14.1%`** for *"All home"* respondents (`> 3×` collision rate!), cross-cut by `fixed_time_use_washer_dryer` (`30.9%` vs `34.8%`) and per-device `washer/dryer/dishwasher_delay_time`.
   - **Pre-run bugfix in [nonhvac_fast/events.py#L163-L172](file:///home/zhang/llm_abm/src/urban_energy/nonhvac_fast/events.py#L163-L172)**: Record every latent due `WetJob` *before* searching for a feasible start slot so unplaced chores survive across midnight instead of disappearing ($N_{\text{requested}} = N_{\text{completed}} + N_{\text{pending}} + N_{\text{running}} + N_{\text{cancelled}}$), shared identically across `P1` and `AS1`.
   - **Inspectable 4-method hook (`runtime.inspect(job_id, now_s, proposed_start_s)`)**: Deterministically computes `estimated_finish`, `dependent_dryer_finish`, `planned_sleep`, `completion_slack_min`, `pending_jobs`, and `conflicts` (`MANUAL_TRANSFER_AFTER_SLEEP`, `FIXED_BOOKING`, optional declared `22:00` `QUIET_HOURS` sensitivity — never hardcoded as a demographic rigidity multiplier!). `AS1`'s episodic record logs strictly **factual chore outcomes** (*"Yesterday you delayed washing; the dryer was still waiting to be loaded at bedtime"*), allowing falsifiable measurement of feasible deferral rate, completion delay, job-hour backlog $\Delta B_{i,d} = B^{\text{DR}}_{i,d} - B^B_{i,d}$, selective device protection (`Mode M`), and anticipatory routine shifting (`Mode F`).
2. **Non-Circular Hybrid Thermal Comfort & Three-Metric `K·h` Framework (`17:00–23:00` Event + Recovery Window)**:
   - Because `data_survey_for_llm.csv` records qualitative `comfort_winter`, DR setback tolerance `temperature_range_set_point_change`, adjustment frequency `heating_system_set_point`, and window willingness — **not** numerical preferred `°C` setpoints — avoid circularly assigning higher evaluation thresholds to vulnerable groups:
     - *Behavioral personalization (shared across `P1` & `AS1`)*: Personalize **how** residents act/react using their survey tolerance class, evening willingness, adjustment frequency, qualitative winter comfort biography, and their dwelling's own **pre-intervention habitual evening temperature** $T^{\text{usual}}_{i,h}$ (*"The room is 19.8°C; on comparable evenings it is usually around 20.7°C"*).
     - *Three shared `ComfortEvaluator` degree-hour (`K·h`) metrics over `17:00–23:00` (`17:00–19:00` event + `19:00–23:00` recovery tail, reporting tail share $f_{\text{tail}} = D_{19\text{–}23}/D_{17\text{–}23}$ + `20°C` EN 16798-1/SIA 380/1 & operative-temperature proxy $T_{\text{op}}^* = 0.5 T_{\text{air}} + 0.5 T_{\text{mass}}$ sensitivities)*:
       1. **$C^{19}_{i,a}$ — Normative Absolute Cold Exposure (`K·h < 19°C`)**: Captures total cold stress including pre-existing chronic under-heating in leaky apartments.
       2. **$\Delta C^{19}_{i,a} = C^{19}_{i,a} - C^{19}_{i,B}$ — DR-Induced Incremental Normative Cold Exposure (`K·h`)**: Isolates additional sub-19°C cold stress caused by DR.
       3. **$D^{\text{service}}_{i,a} = \int_{17:00}^{23:00} O^{\text{ref}}_i(t)\,[T_{i,B}(t) - T_{i,a}(t)]_+\,dt$ — Occupied Thermal Service Deficit (`K·h` of relinquished warmth)**: Universal `K·h` ruler that sensitively captures modest `0.4–1.2°C` cooling and sluggish `WCC` evening recovery tails even when $T_{\text{air}} > 19^\circ\text{C}$!
       4. **Stated-Preference & Tolerance-Violation Cross-Check (Lightweight Secondary Diagnostic)**: Cross-check realized occupied cooling $(T_{i,B}(t) - T_{i,a}(t))$ and applied setpoint reduction $|\Delta T_{\text{set},i}|$ against each respondent's stated `temperature_range_set_point_change` ($\delta^{\text{stated}}_i \in \{0, 2, 4, >4\}\,\text{K}$) and `willingness_change_set_point_evening = Never`, reporting excess degree-hours $V^{\text{stated}}_{i,a} = \int_{17:00}^{23:00} O^{\text{ref}}_i(t)\,[T_{i,B}(t) - \delta^{\text{stated}}_i - T_{i,a}(t)]_+\,dt$ and preference-override incidence (near-zero compliance sanity check under voluntary `V/T/A`; quantifies forced agency/preference violation under direct curtailment `D`).
   - **Pre-run bugfix in [comfort/evaluator.py#L209-L238](file:///home/zhang/llm_abm/src/urban_energy/comfort/evaluator.py#L209-L238)**: Reset `continuous_discomfort_s` to `0` across unoccupied intervals (and cold↔hot band crossings) so prior pre-departure cold streaks do not prematurely trip `AS1`'s 30-min discomfort trigger upon returning home.

---

## 8. Multi-Agent Orchestration, Branch/GPU Rules & Four-Gate Verification Architecture

- **Branch & RCP/ICP GPU Authorization Rules**:
  - **Dedicated Feature Branch**: Before modifying code, cut a new branch (e.g., `feat/llm-comparative`) off `research/unified` (`da88c30`), keeping `research/unified` clean and leaving existing uncommitted workspace files untouched.
  - **GPU Confirmation Boundary**: Cluster status checks and a handful of lightweight smoke probe calls may run automatically; **always report estimated GPU-hours and get explicit user confirmation** before spinning up multi-hour A100 vLLM pods for the `16–32 hh × 48h` benchmark gate or full `P0`/`P1` production campaigns.
- **Two-Side Agent Hierarchy**:
  - **Antigravity Side (`Gemini Carbon` Lead Window)**: Owns research framing, user alignment, cross-module contract invariants, design consensus with `GPT-6.3-Astra`, and independent final acceptance audits. Delegates localized inspections, doc/config wiring, small scripts, and post-run table/plot verification to **`Gemini Neon`** and **`Gemini Hydrogen`** subagents via `invoke_subagent`.
  - **Codex Side (`GPT-6.3-Astra` Principal Architect/Executor + `GPT-6.2-Sol` Bulk Worker)**: `GPT-6.3-Astra` co-designs high-stakes architecture (organic `agentsV4` template, scenario/event prompts, Python System-1 vs LLM System-2 boundary, selective cherry-picks from [references/agentsociety2](file:///home/zhang/llm_abm/references/agentsociety2) into [vendor/agentsociety_v1](file:///home/zhang/llm_abm/vendor/agentsociety_v1), RCP/ICP `Qwen4` serving via [outputs/qwen4_rcp_trial/](file:///home/zhang/llm_abm/outputs/qwen4_rcp_trial/) and `/home/zhang/flow_flex/rcp_access/shared_skills/epfl-rcp/SKILL.md` `v0.2.0`) and implements core runtime bridges; routine boilerplate, batch test suites, data adapters, and repetitive runners are offloaded to **`GPT-6.2-Sol`** (`-m gpt-6.2-sol` or Codex subagents).
- **Mandatory Four-Gate Verification Loop (Preventing Regression Drift)**:
  1. *Design Consensus Gate (`Carbon × 6.3-Astra`)* before writing core prompts/personas/state-dynamics code;
  2. *Automated Contract & Conservation Gate* (`pytest` preflight + `WetJob` count/kWh conservation + `ComfortEvaluator` streak tests + zero-leakage causal replay + identical parameter-hash parity across `P1` and `AS1`);
  3. *Independent Cross-Audit Gate* (`Neon/Hydrogen` + `6.3-Astra` read-only review checking `Sol`/implementation diffs against all Section 6.2 & 7.5–7.7 invariants);
  4. *Live Small-Scale Benchmark Gate (`16–32 hh × 48h` on RCP/ICP `Qwen4`)* verifying real call counts, JSON validity, episode-memory fidelity, and deterministic decision-log replay before launching full `P0` (`BS 2027`) or `P1` (*npj*) production runs.
