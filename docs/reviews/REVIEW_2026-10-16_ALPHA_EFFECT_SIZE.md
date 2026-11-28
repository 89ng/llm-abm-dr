# Alpha pilot effect size: interpretation and next study decisions

The completed pilot shows a modest population-average demand-response effect because relatively few households progress to an effective heat reduction, while the configured thermal mass limits the temperature change within two hours. Responding households show substantial event heat reduction. The independent numerical/code acceptance remains passed; inherited building assignments and inconsistent area-to-capacity scaling require scientific input resolution before expanding the cohort.

This handoff is for researchers deciding whether the current 21-household experiment answers the intended controller/behavior question and which bounded diagnostic to run next. It supplements the existing web report and acceptance record. All findings below use the archived pilot; no new simulation, LLM call or parameter change was made.

## What does the small average hide?

The main comparison is proportional weather-compensated control (WCC) with room-feedback alpha=1, a two-hour event, 21 households and ten frozen-profile repeats: 210 household–repeat pairs. Event heat reductions below are delivered thermal energy relative to each paired no-DR trajectory. Temperature drops are paired endpoint differences, not absolute cooling from the event's initial temperature.

| Analysis group | Pairs | Mean event heat reduction (kWh/pair) | Mean paired endpoint cooling (K) |
|---|---:|---:|---:|
| All offered pairs | 210 | 0.3691 | 0.03382 |
| Accepted offer | 40 | 1.9377 | 0.17758 |
| Request applied | 32 | 2.4222 | 0.22197 |
| Nonzero thermal response | 29 | 2.6727 | 0.24494 |

The 29 thermal responders have mean baseline event heat 4.1923 kWh and mean reduction 2.6727 kWh, a 63.75% reduction relative to that group's mean baseline. This is a conditional diagnostic: the group is selected by realized thermal response. The all-offered result remains the natural-participation outcome. Both views are needed to distinguish deployment reach from physical response once a reduction occurs.

The participation settings explain much of this attrition. `parameters/behavior/survey_feedback.py:197–225` maps participation and evening acceptance categories to 0.1/0.5/0.9; `policy.py:453` multiplies the two probabilities. Across the 210 frozen profiles, mean evening product probability is 0.213619, giving 44.86 expected acceptances; 40 acceptances occurred. The natural participation level is therefore consistent with the configured behavioral model. Accepted, applied and thermally effective are different stages; retaining their counts makes the mechanism visible.

## How large a temperature response can this model produce?

The 21 dwellings have median effective heat capacity 11.66 kWh/K (range 2.94–20.32) and median envelope time constant C/H=65.97 h (39.34–259.17). Specific capacity is 381.6–433.08 kJ/m²/K; specific heat loss is 0.42–2.87 W/m²/K. Large C limits short-event cooling, and several commercial prototypes combine it with especially low heat loss.

An offline envelope calculation removes all delivered baseline heat while retaining the initial state, outdoor forcing and gains. For alpha=1, its mean additional cooling relative to no DR is:

| Heat-removal duration | All 210 pairs (K) | Currently applied 32 pairs (K) |
|---|---:|---:|
| 2 h | 0.3797 | 0.3667 |
| 4 h | 0.7590 | 0.7328 |
| 6 h | 1.1296 | 1.0896 |

Actual two-hour cooling among applied pairs is 0.2220 K. Even a complete heat cut produces a mean change well below 1 K over this period. Natural participation and remaining heat delivery further attenuate the overall average. The four/six-hour values extend the archived baseline heat-removal calculation; changed resident behavior and controller trajectories have not been rerun.

The envelope calculation follows the archived 1R1C equation. For paired difference d=Tcut−Tbaseline, d_next=exp(−H dt/C)d−(Qbaseline/H)(1−exp(−H dt/C)). It uses 300-second interval-average heat, whereas the original physics substep is 60 seconds. An independent comparison against the analytic source update gives maximum discrepancy 3.64e−15 K. See `physical_envelope/METHODS.md` for definitions and limits.

## Are the thermal inputs credible for these households?

The unit audit found correct conversions: C[J/K]=QBuildings specific capacity[Wh/m²/K] × survey dwelling area ×3600; H[W/K]=specific signature[kW/m²/K] × survey dwelling area ×1000. C and H use household floor area. Whole-building ERA allocates signature heating capacity through min(1,dwelling area/ERA). All 21 selected EGIDs and four checked numeric fields agree with the raw QBuildings CSV to floating-point tolerance.

These capacities are provided dataset fields. Local mapping introduces no construction-specific C prior and uses no legacy fallback for this cohort. The [official REHO input example](https://reho.readthedocs.io/en/main/sections/getting_started.html) uses 119.4 Wh/m²/K, consistent with the supplied range. This supports the field's units and data convention. The local database export selects existing building fields directly; the upstream formula that produced C has not been independently established here. A later C×0.5 diagnostic would test model sensitivity, rather than estimate a better value.

The more consequential quality problem is compatibility of assigned buildings. Nine of 21 labels are purely nonresidential: three Commercial, four Education and two Other. Two additional labels are mixed Commercial/Other and Residential/Administrative/Other. Ten labels are Residential; household753 nevertheless has mixed raw id_class I/III. The upstream matching score considers age, area and heating characteristics, with no residential-class constraint. Current cohort inclusion checks thermal/activity completeness and heat-generator availability, allowing these prototypes to enter. Their properties should be treated as inherited assignments requiring compatibility review.

Two area mismatches also cause severe capacity artifacts:

| Household | Survey area / ERA (m²) | H (W/K) | C (kWh/K) | Allocated capacity (kW) | Ideal no-DR mean / minimum T (°C) |
|---|---:|---:|---:|---:|---:|
| 284 | 170 / 30 | 343.4 | 20.298 | 1.533 | 7.842 / 7.109 |
| 389 | 160 / 100 | 289.6 | 19.104 | 4.507 | 18.688 / 17.986 |

C and H scale to the larger survey area, while min(1,area/ERA) caps capacity at the smaller building's full signature. Both homes remain capacity-limited for all 72 evaluation hours in the ideal no-DR r000 baseline. The 7.84°C baseline is a study-input/equipment-allocation artifact that needs resolution. Source formulas and the exact YAML rows are retained in the thermal audit. This finding concerns study inputs and engineering allocation; the alpha implementation's numerical acceptance remains passed.

## Recommended handoff

1. Resolve prototype compatibility and dwelling-area/ERA/capacity coherence before a larger cohort run. Inspect or replace incompatible assignments using existing inputs and declare the accepted selection/allocation rule. Preserve the current pilot as an archived experiment. Recompute all dependent summaries together when a revised cohort is promoted.
2. Keep natural-participation results and show the accepted → applied → nonzero-response funnel alongside conditional responder energy and temperature effects. Preserve absolute event heat and baseline levels so the practical effect is readable.
3. After input resolution, run a bounded diagnostic through the same shared demand-response lifecycle: fixed participation to isolate physics, event durations 2/4/6 h, and declared C multipliers 1/0.5. Hold the other policy/device assumptions fixed and retain paired no-DR arms. This requires no LLM calls. Treat duration and C variants as sensitivity studies; keep the original behavioral experiment visible.

The current evidence supports the explanation that participation attenuates the cohort mean and thermal inertia limits two-hour cooling. It also exposes consequential input defects that need resolution before interpreting the pilot as representative residential flexibility.

## Reproducible evidence

Authoritative workspace: `/home/zhang/llm_abm`. Diagnostics: `outputs/parameterized_alpha_2026-10-16/diagnosis/`.

- `event_response_summary.json`: all/accepted/applied/nonzero groups for every controller.
- `physical_envelope/summary.json`, `METHODS.md`, `pair_physical_envelope.csv`: heat-removal envelope and derivation.
- `thermal_parameters/household_thermal_parameters.csv`, `REPORT.md`: all 21 C/H/area/capacity/class records and audit reasoning.
- `thermal_parameters/raw_household_source.csv`, `qbuildings_raw_selected.csv`, `source_validation.json`: narrow raw-source verification.
- `thermal_parameters/outlier_yaml_excerpt.txt`: minimal configured284/389 reproduction.
- `docs/reviews/REVIEW_2026-10-15_ALPHA_INDEPENDENT_ACCEPTANCE.md`: existing implementation acceptance authority.

Native Windows reading copy: `C:/Users/zhang/switchdrive/Institution/llm_abm/outputs/parameterized_alpha_2026-10-16_diagnosis/`. The WSL review remains authoritative. This handoff leaves the published report, plots, raw data and implementation unchanged.
