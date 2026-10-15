# Residential thermal proxy repair

The repaired input bundle supplies area-consistent, purely residential QBuildings thermal proxies for849 of985 survey households. It retains548 compatible inherited assignments and reassigns301:208 by nearest eligible source to a clicked anchor and93 by same-postal scoring for unlocated households. The136 unresolved households remain in the output with explicit status; the optional study consumer excludes them. Household identities, survey answers, activity anchors and the canonical crosswalk remain authoritative in the original data root.

This repair supports an offline sensitivity experiment about residential thermal response. It provides no verified link between a surveyed household and a literal EGID. Original `clicked` assignments used the nearest QBuildings source point to the survey coordinate. New assignments provide thermal proxies while the original coordinates, activity replay and amenities remain fixed.

## Selection and physical quantities

The raw Roman `id_class` components must all be I or II, with finite nonnegative aligned ratios summing to one. A label containing Residential alone is insufficient: household753 has I/III. Repeated I/II components and compound EGIDs are preserved as complete source entities. No slash-separated entity is split into invented buildings. The supplied ratios support weighted use classification; the strict pure-use requirement avoids allocating a mixed-use source's total heating signature to its residential share.

Survey dwelling area and whole-building energy reference area (ERA) must be finite and positive, with dwelling area no larger than ERA. Specific capacity, specific heat-loss signature and heating design signature power must be positive and finite. Compatible originals are retained even if their source point lies outside the survey postal polygon. Clicked repairs choose the nearest eligible source point in LV95 within1500m of the unchanged assigned home coordinate, independent of postal coverage; exact ties use lexical full EGID. The1500m engineering search bound uses the legacy postal approximation scale and supplies no verified address accuracy. Unlocated repairs use the original postal polygon and QBuildings x/y points with exact EPSG:2056→4326 transformation; missing postal coverage remains unresolved for that branch.

The original pure age/heating/source/house-type scoring helpers are extracted from the frozen legacy script without importing its side effects. For apartments, the legacy whole-building ERA versus dwelling-area similarity and whole-building room-count bonuses are removed. ERA feasibility is enforced independently. The `>YYYY` construction-period case is corrected; slash-separated aggregate periods receive no age bonus. Fuel/system canonicalization retains the inherited priority logic and its aggregate labels are exposed in the sidecar. Unlocated-household selection evaluates the full eligible postal pool deterministically, subtracts the inherited0.35 reuse penalty and breaks ties by source EGID string. Clicked-household repair ranks eligible source points by geometric distance.

For dwelling area A and whole ERA E, C[J/K]=specific_capacity[Wh/m²/K]×A×3600, H[W/K]=specific_signature[kW/m²/K]×A×1000 and allocated_design_power[W]=whole_signature[kW]×1000×A/E. QBuildings signature power is a sizing/design estimate. It is not measured installed equipment capacity. The repair changes mismatched source assignments rather than extrapolating a small building's power beyond its ERA. It introduces no new thermal-capacity prior or power multiplier.

## What changes for the archived pilot?

Of the original21 IDs,14 receive new proxies and7 retain compatible originals. All21 have eligible thermal assignments. Household202 is recovered through its observed anchor despite absent postal coverage. A complete comparison is in `outputs/building_matching_2026-10-16/new_matches/comparison_pilot_21.csv`. It contains input quantities, not simulated outcomes.

| Household | Old→new ERA m² | Old→new allocated design signature W | New H W/K |
|---|---:|---:|---:|
|284|30→200|1533.18→8989.09|355.3|
|389|100→610|4506.90→7326.88|289.6|

The entire985-row derived table retains all non-QBuildings values exactly as CSV strings. The unresolved136 include125 invalid or absent survey dwelling areas and11 further unlocated households without usable same-postal raw coverage. No missing area is fabricated. The corresponding identity and source records remain available for subsequent resolution. All208 clicked repairs lie within1460.20m of the original anchor:177 within250m,17 at250–500m and14 beyond500m. The selected proxy for284 is1110.23m from its anchor;389 is1338.68m away. These longer distances remain explicitly visible.

The earlier postal-only candidate produced135 proxy shifts over1km, with maximum16.55km. It is preserved separately at `outputs/building_matching_2026-10-16/postal_only_candidate`. The current clicked-nearest rule preserves the observed-anchor branch and limits replacement searches to1500m. The sidecar records original and selected source-point distances from the unchanged activity anchor, source-to-source distance, postal membership, original method and informational distance bands <=250m/250–500m/>500m. Eighty compatible originals remain outside the survey postal polygon. Distances and postal conflicts remain uncertainty diagnostics; locations and activity anchors are unchanged.

## Reproduction and consumption

Authoritative implementation worktree: `/home/zhang/llm_abm/outputs/building_matching_2026-10-16/implementation`, based on3abc51e. Canonical data root: `/home/zhang/llm_abm/data/local`. Raw inputs and previous simulations are read-only.

Local WSL Bash (choose a fresh output directory):

```bash
cd /home/zhang/llm_abm/outputs/building_matching_2026-10-16/implementation
PYTHONPATH=src /home/zhang/llm_abm/.venv/bin/python -m urban_energy.building_assignment \
  --data-root /home/zhang/llm_abm/data/local \
  --households /home/zhang/llm_abm/data/local/raw/households/hvac_flexibility_household_dataset_with_qbuilding_attributes.csv \
  --agents /home/zhang/llm_abm/data/local/raw/personas/agents.json \
  --qbuildings '/mnt/c/Users/zhang/switchdrive/Institution/llm_abm/geospatial_explore/Buildings Public Data/Qbuildings/Qbuildings_survey_plz_region.csv' \
  --postal /mnt/c/Users/zhang/switchdrive/Institution/llm_abm/geospatial_explore/ch-maps-master/geo/ch-plz.geojson \
  --legacy-matcher references/legacy/scripts/generate_agents.py \
  --max-clicked-distance-m 1500 \
  --output /home/zhang/llm_abm/outputs/building_matching_2026-10-16/new_matches_reproduction
```

Optional study preparation accepts `--building-assignments /home/zhang/llm_abm/outputs/building_matching_2026-10-16/new_matches` alongside the unchanged canonical `--data-root`. Audit and run assembly verify the canonical crosswalk, bundle CSV and sidecar hashes, identity/order, exact non-QBuildings fields and selected thermal eligibility. Unresolved selections fail run assembly. The study matrix binds the bundle's three files by hash; the source snapshot includes the new consumer. Existing defaults are unchanged when the option is absent.

Canonical profile normalization/freezing remains unchanged. Scenario assembly updates only existing person/policy `building_id` references when required; behavioral traits, preference realizations, decision-maker IDs and RNG channel identities remain frozen. The bounded diagnostic reuses the archived pilot's r000 values and all original21 IDs. Config preparation compares the frozen profiles with their archive before simulation.

## Verification and remaining review

Six matching tests cover mixed/residential repeated classes, area ceilings, unit conversions, invalid inputs, apartment scoring, newest/aggregate construction periods, deterministic fixture selection, clicked-nearest ranking, missing postal polygons, the search bound, tampered bundles, nonbuilding mutation even after digest replacement, canonical identity mismatch and unresolved preservation. Together with the existing cohort/orchestration/normalization tests,66 tests passed. `git diff --check` passed. Initial duplicate full-data passes produced identical CSV and assignment sidecars; the final producer additionally records bound crosswalk and spatial diagnostics.

Final derived CSV SHA256: `912e90e02998c0cbb0abeae3d7be79bfa567f19b7724fe7a0cb41f7b200019c7`. `manifest.json` contains raw source paths/hashes, canonical crosswalk verification, both derived payload hashes, the new matcher module hash, Python/pyproj/Shapely versions and the1500m bound. The raw sources, profiles and prior simulation outputs were not rewritten.

No new simulation was run as part of this implementation milestone. Independent parent review must assess geographic proxy shifts, inherited aggregate heating-label canonicalization and the unresolved cohort member before a bounded paired diagnostic is promoted.
