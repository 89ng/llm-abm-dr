# Batch household electricity simulation

Run these commands from the project root. The compiler launches the pinned model interpreter automatically. Simulation reads only the bundle, Python standard library and NumPy. The optional regional adapter imports the study package.

```bash
.venv/bin/python -m urban_energy.nonhvac_fast.cli compile roster.csv outputs/population
.venv/bin/python -m urban_energy.nonhvac_fast.cli sync outputs/equipment.json
.venv/bin/python -m urban_energy.nonhvac_fast.cli simulate outputs/population outputs/year \
    --params outputs/equipment.json --workers 12 --mode summary
.venv/bin/python -m urban_energy.nonhvac_fast.cli benchmark --workers 12
```

## Equipment updates

Run `sync` once after replacing the collaborator's equipment constants. Supply the resulting file with `--params` or call `ApplianceParameters.from_simulator_package(path)` directly. Sync evaluates module-level assignments from a trusted source checkout. It skips imports and fitted models. A change to a model artifact or input schema requires recompilation. New mechanisms or unknown parameter names require review.

The built-in snapshot stays fixed. A standalone JSON file can also contain a partial override. Object keys merge recursively, numeric member keys can be strings, and sequences replace the corresponding sequence. Updates to private washer or dryer programs also apply to the shared channel unless the shared channel is specified separately.

```json
{
  "DISHWASHER_EVENT_ENERGY_RANGE_KWH": {"express": [0.5, 0.7]},
  "APARTMENT_BASE_LOAD_BY_MEMBERS_KW": {"2": {"median": 0.07}},
  "DRYER_TRANSFER_DELAY_MINUTES": 15,
  "base_sensible_fraction": 0.9,
  "wet_sensible_fraction": 0.5
}
```

By default, `base_sensible_fraction` is `0.90` and `wet_sensible_fraction` is `0.50`, matching the checked-in regional study wrapper. The reference generates no vacuum or air-conditioner sequence, and its extra-refrigerator helper is unused and lacks a power constant. The opt-in settings `ENABLE_VACUUM` and `ENABLE_AIR_CONDITIONER` use survey frequency and an awake-at-home block. `ENABLE_EXTRA_REFRIGERATORS` uses the reference refrigerator rating range of 50–120 W for each additional appliance. These three extensions default to off. The standard input encoder maps retired households to “Non-employed”, which does not trigger the fitted nonworking keyword check. The compiler preserves that check.

## Data contracts

- Supply a compact or HERUS CSV accepted by the fitted input loader. Optional `--buildings` supplies its building join. Use `--survey` for observed counts, habits, sharing, fixed time and DR answers keyed by `household_id` or `DwellingID`. The fixed-time model conditions on native sampled stock and habits before survey replacement, following the study wrapper.
- `population.npz` contains the fitted probabilities and class labels, static draws, native cluster, native and cluster-0 lookup indices, and conditional transition arrays. The fitted occupancy artifact supplies transition matrices and counts. Appliance selection uses the wrapper's flat hourly weights. The manifest records the source model manifest SHA-256.
- Calendar days contain 96 quarter hours in fixed CET. Defaults use 2050-01-01, 365 days, native clusters and seed 42. Use `--weekday-cluster-override 0` for expanded WFH. Weekend daytime correction is opt-in and applies the regional 09–17 seeded stay rule before rendering. Weekday changes preserve weekend Markov and jitter draws. An unfinished Friday job can still run on Saturday.
- Random streams are keyed by seed, household, run start and purpose. Worker count and household chunking preserve traces. The batch sampler is distributionally comparable to the fitted generator. Use `render_day(sim, rng)` and `assemble_days(hid, times, daily, params)` for float64 replay of fitted inputs in reference draw order.
- `simulate(..., mode="full")` returns `Traces`. Passing `output` also saves `traces.npz` and `household_metadata.json`. Power is float32 W, occupancy and sleeping are boolean, and wet channels follow dishwasher, washer, dryer, shared washer, shared dryer. Private meter and gains exclude shared laundry. The structured ledger uses local household indices, per-household cycle IDs, exclusive end slots, and −1 for missing predecessors or unstarted jobs. A clipped cycle retains its full energy. `to_regional_profile_pool(result)` defaults to a 14-day warm-up. Allow seven evaluation days and two recovery days for regional scheduling.
- `summary` reduces each chunk immediately. `shards` writes independent full outputs per chunk. `buildings` groups by BuildingEGID and writes summed meter, gain and wet power plus occupied and sleeping household counts. A building stays in one shard. Peak simulation memory depends on the compiled bundle, worker count, horizon and chunk size (or largest building). Use a fresh output directory for each run.
- The benchmark matches all 480 EGIDs and verifies per-building matched counts. It reports dwelling means and expansion-weighted aggregate power ratios for January 15–21. Apartment housing type and sampled MFH building class are distinct selections. Census projections exclude compilation and output I/O and assume linear scaling with household count.
