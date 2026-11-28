# Hourly rooftop PV for Lausanne

The standalone model estimates hourly AC generation for a selected building stock. It combines local EPW weather and Sonnendach roof geometry with supplied installed capacity or an explicit roof coverage assumption. REAL can supply quarterly adoption dates.

## Run one building

In local WSL Bash, activate the project Python environment, then install the optional PV dependencies and run the example:

```bash
cd /home/zhang/llm_abm
python -m pip install -e '.[pv]'
python -m urban_energy.pv \
  --epw data/local/raw/weather/CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw \
  --year 2025 --roofs examples/pv/roofs.csv --stock examples/pv/stock.csv \
  --output-dir outputs/pv/lausanne-example
```

EGID 101083251 uses its registered 8.36 kW value as the assumed DC nameplate rating. The 79.24 m² class 5 plane contributes to the simulated system. Sonnendach's 20,514 kWh/year reference represents technical potential over the modeled plane. The example uses the registry capacity and EPW irradiance. The actual panel layout is unknown.

The delivered PopSynth building merge notebook shows the matched registry capacity and aggregate roof potential. The two example roof rows come from the public Sonnendach roof layer, where EGID 101083251 links roof plane IDs 20292893 and 20292894. [PopSynth building merge notebook](../PopSynth-main/PopSynth-main/pipeline/02_buildings_merge_impute/01_merge_buildings.ipynb) · [SFOE guide to the public Sonnendach roof layer](https://github.com/SFOE/ApiDocumentation/blob/master/GeoAdminAPI_ExampleSonnendach.md)

## Use a REAL adoption scenario

Choose one growth scenario and behavioral variant via the snapshot path, and one replication via its seed. This local WSL Bash example selects the same building and supplies its capacity.

```bash
cd /home/zhang/llm_abm
python -m urban_energy.pv \
  --epw data/local/raw/weather/CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw \
  --year 2025 --roofs examples/pv/roofs.csv \
  --real-snapshot 'HERUS_ABM_data/Urban Twin HERUS ABM output/growth_1pct/buildings_2050_M1M2M3.csv' \
  --seed 20000 --ids-file examples/pv/ids.csv \
  --system-overrides examples/pv/real_systems.csv \
  --output-dir outputs/pv/lausanne-real-example
```

The snapshot's `pv_adoptionYear` field uses quarter steps. A value of 0 gives zero generation, 2025.0 starts at the beginning of 2025, and 2031.25 starts at midnight on April 1, 2031. The requested year may be 2025 through 2050. Synthetic buildings first enter the output in the construction year embedded in their `SYNB_…` ID. The REAL release provides adoption timing. Capacity and panel placement come from separate inputs or assumptions.

An active synthetic building can use a roof proxy via `roof_egid` in the override CSV. Prepare the mapping for the chosen scenario, variant and seed using matching PopSynth donor information or a documented representative roof. Synthetic identifiers belong to their own scenario. A proxy supplies roof geometry and optional monthly irradiance. Supply the target building's installed capacity or coverage assumption separately.

## Input files and parameters

CSV files accept commas or semicolons as field separators and a decimal point in numeric fields.

| Input | Columns and units |
| --- | --- |
| Stock (`--stock`) | `egid`, `active` (true or false). Optional `installed_kwp` (DC kWp), `coverage_fraction` (positive, ≤ 1), `roof_egid` (explicit roof proxy). |
| Selection (`--ids-file`) | `egid`, one building per row. Omission simulates all eligible rows in the chosen stock or seed. |
| REAL sizing (`--system-overrides`) | `egid` and any of `installed_kwp`, `coverage_fraction`, `roof_egid`. Adoption comes from the selected snapshot. |
| Roof geometry (`--roofs`) | Native Sonnendach `GWR_EGID`, `DF_UID`, `FLAECHE` (m²), `KLASSE`, `NEIGUNG` (degrees above horizontal), `AUSRICHTUNG` (degrees from south, negative toward east, positive toward west). Classes 3–5 contribute. |
| Monthly irradiation (`--monthly-radiation`) | Optional Sonnendach `DF_UID`, `MONAT` (integer 1–12), `MSTRAHLUNG_MONAT` (kWh/m² for the month). Supply all 12 values per contributing plane to scale its EPW-derived hourly plane irradiation to those monthly totals. The examples use EPW irradiation directly. |

For monthly calibration, use the long-term, shading-adjusted calendar-month means in `SOLKAT_CH_DACH_MONAT`. The rolling 12-month online map represents a different time period. [SFOE monthly roof dataset definition, Table 4](https://pubdb.bfe.admin.ch/de/publication/download/9665#page=14)

For an active building, supply DC nameplate capacity or an explicit coverage fraction. `--coverage` sets a run-wide fallback where installed capacity and building-level coverage are absent. Inferred DC kWp equals suitable area × coverage fraction × module efficiency at 1 kW/m² irradiance. Supplied capacity takes precedence and is allocated over contributing planes by area. Reported coverage is the equivalent area fraction at the chosen module efficiency. `--module-efficiency` defaults to 0.20 and `--performance-ratio` defaults to 0.80. An active building needs a contributing roof. Inactive buildings produce zero without roof geometry or capacity.

The EPW station sets the solar position and fixed local standard time for all buildings. The EPW represents typical weather, including when labeled with a future scenario year. Use the project EPW convention of hours 1–24 and a minute field of 0. For a leap simulation year with no February 29 in the EPW, February 28 weather is reused. The model transposes irradiance with Perez and assumes a ground albedo of 0.25. AC generation applies a constant performance ratio without inverter clipping. The module estimates gross PV generation without load matching, storage or demand response.

## Read the output

Use a fresh `--output-dir` for each run. The command publishes the outputs together.

- `hourly.csv` gives the interval-start timestamp with UTC offset, building EGID, mean AC power in kW, and AC energy in kWh for the one-hour interval. Pre-adoption hours are zero.
- `summary.csv` gives annual AC kWh per building, DC kWp, suitable area, effective coverage fraction, roof EGID and capacity source. `measured` denotes supplied capacity, including a registry value treated as DC in the example. `roof_coverage` denotes model-inferred capacity. `inactive` denotes zero PV in the simulated year. Sum annual AC kWh across buildings for portfolio generation.
- `settings.json` records the input paths, scenario seed when applicable, global sizing parameters, irradiance source, time convention and pvlib version.

Hourly file size grows by roughly 8,760 rows per building. Use `--ids-file` to target the buildings needed downstream. The delivered REAL README and PopSynth documentation describe the scenario and data provenance.
