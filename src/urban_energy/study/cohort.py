"""Read-only real-input audit and standard shared-runner scenario assembly.

No DR execution lives here. A study only publishes the shared DR offer; the
existing resident policy, resolver, DRSessionManager and backend execute it.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any, Mapping, Sequence

from ..behavior.adapters.hvac15min import APPLIANCE_COLS
from ..contracts.enums import EquipmentMode
from ..parameters.thermal.mapping import household_params_from_row, carrier_components_from_source

HOUSEHOLD_FILE = "hvac_flexibility_household_dataset_with_qbuilding_attributes.csv"
TRACE_FILE = "hvac_flexibility_15min_dataset.csv"
WEATHER_FILE = "CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw"
PRIOR_VERSION = "parameterized_equipment_engineering_v1"
MODES = tuple(x.value for x in EquipmentMode)


def _float(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def load_household_rows(data_root: str | Path, building_assignments=None) -> dict[str, dict[str, str]]:
    if building_assignments is not None:
        from ..building_assignment import load_verified_bundle
        return load_verified_bundle(building_assignments, data_root)[0]
    path = Path(data_root) / "raw/households" / HOUSEHOLD_FILE
    with path.open(newline="", encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    out = {row["household_id"]: row for row in rows}
    if len(out) != len(rows):
        raise ValueError("duplicate household_id in matched household table")
    return out


@dataclass(frozen=True)
class EngineeringPriors:
    """Declared structural assumptions, not fitted per-household equipment."""

    version: str = PRIOR_VERSION
    capacity_missing_W_m2: float = 80.0
    heat_pump_cop: float = 3.0
    direct_electric_cop: float = 1.0
    gas_efficiency: float = 0.90
    oil_efficiency: float = 0.85
    biomass_efficiency: float = 0.80
    district_efficiency: float = 1.0
    other_efficiency: float = 1.0
    unknown_efficiency: float = 1.0
    design_room_C: float = 20.0
    design_outdoor_C: float = -7.0
    wcc_supply_ref_C: float = 45.0
    wcc_outdoor_ref_C: float = 0.0
    wcc_slope: float = 1.0
    wcc_supply_min_C: float = 25.0
    wcc_supply_max_C: float = 60.0
    wcc_outdoor_cutoff_C: float = 15.5
    emitter_water_drop_K: float = 10.0
    fixed_opening: float = 1.0
    proportional_band_K: float = 2.0
    close_offset_K: float = 1.0
    room_feedback_alpha: float = 1.0
    feedback_reference_C: float = 20.0
    hysteresis_half_band_K: float = 0.5


_PROP = EquipmentMode.WCC_PROPORTIONAL_TERMINAL.value
_HYST = EquipmentMode.WCC_HYSTERESIS_TERMINAL.value


def _num(value: float | None) -> str:
    if value is None:
        return "na"
    return f"{value:g}"


@dataclass(frozen=True)
class TerminalScenario:
    """Device-control identity for one experimental scenario.

    ``None`` means "not applicable to this mode" and is never silently
    aliased to a number — the ideal controller has no valve alpha at all.
    ``scenario_id`` is the single stable key shared by the task id, warmup
    identity, result rows, CSVs, summaries, figures and downloads.
    """

    mode: str
    room_feedback_alpha: float | None = None
    feedback_reference_C: float | None = None
    proportional_band_K: float | None = None
    close_offset_K: float | None = None
    hysteresis_half_band_K: float | None = None
    # Accounting-only equipment scenario: gas/oil/heat_pump replace the
    # carrier list in BOTH arms; physics/control stay identical. "observed"
    # (or None) uses the resolved survey carriers.
    equipment_scenario: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"unknown equipment mode: {self.mode!r}")
        if self.equipment_scenario is not None:
            from .equipment import EQUIPMENT_SCENARIOS
            if self.equipment_scenario not in EQUIPMENT_SCENARIOS:
                raise ValueError(
                    f"unknown equipment_scenario: {self.equipment_scenario!r}")
        for name in ("room_feedback_alpha", "feedback_reference_C",
                     "proportional_band_K", "close_offset_K",
                     "hysteresis_half_band_K"):
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value!r}")
        if (self.room_feedback_alpha is not None
                and not 0.0 <= self.room_feedback_alpha <= 1.0):
            raise ValueError("room_feedback_alpha must lie in [0, 1]")

    def resolved(self, priors: "EngineeringPriors") -> "TerminalScenario":
        """Fill mode-applicable fields from declared priors (never alpha/na)."""
        if self.mode == _PROP:
            pick = lambda v, d: d if v is None else v
            return replace(
                self,
                room_feedback_alpha=pick(
                    self.room_feedback_alpha, priors.room_feedback_alpha),
                feedback_reference_C=pick(
                    self.feedback_reference_C, priors.feedback_reference_C),
                proportional_band_K=pick(
                    self.proportional_band_K, priors.proportional_band_K),
                close_offset_K=pick(
                    self.close_offset_K, priors.close_offset_K),
            )
        if self.mode == _HYST:
            return replace(self, hysteresis_half_band_K=(
                priors.hysteresis_half_band_K
                if self.hysteresis_half_band_K is None
                else self.hysteresis_half_band_K))
        return self

    def priors_for(self, base: "EngineeringPriors") -> "EngineeringPriors":
        """Priors that reproduce this scenario's terminal parameters."""
        updates = {
            name: getattr(self, name)
            for name in ("room_feedback_alpha", "feedback_reference_C",
                         "proportional_band_K", "close_offset_K",
                         "hysteresis_half_band_K")
            if getattr(self, name) is not None
        }
        return replace(base, **updates)

    def scenario_id(self) -> str:
        """Stable identity string; requires resolved mode-relevant fields."""
        eq = (f"-eq{self.equipment_scenario}"
              if self.equipment_scenario not in (None, "observed") else "")
        if self.mode == _PROP:
            missing = [
                n for n in ("room_feedback_alpha", "feedback_reference_C",
                            "proportional_band_K", "close_offset_K")
                if getattr(self, n) is None
            ]
            if missing:
                raise ValueError(
                    f"proportional scenario not resolved: {missing}")
            return (
                f"{self.mode}-a{_num(self.room_feedback_alpha)}"
                f"-tref{_num(self.feedback_reference_C)}"
                f"-b{_num(self.proportional_band_K)}"
                f"-o{_num(self.close_offset_K)}{eq}"
            )
        if self.mode == _HYST:
            if self.hysteresis_half_band_K is None:
                raise ValueError("hysteresis scenario not resolved")
            return f"{self.mode}-hb{_num(self.hysteresis_half_band_K)}{eq}"
        return f"{self.mode}{eq}"

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TerminalScenario":
        return cls(mode=str(value["mode"]), **{
            k: value[k] for k in ("room_feedback_alpha", "feedback_reference_C",
                                  "proportional_band_K", "close_offset_K",
                                  "hysteresis_half_band_K",
                                  "equipment_scenario") if k in value})


_SCENARIO_KEYS = {
    "a": "room_feedback_alpha", "alpha": "room_feedback_alpha",
    "tref": "feedback_reference_C",
    "b": "proportional_band_K", "band": "proportional_band_K",
    "o": "close_offset_K", "offset": "close_offset_K",
    "hb": "hysteresis_half_band_K",
    "eq": "equipment_scenario",
}


def parse_scenario(spec: str) -> TerminalScenario:
    """Parse ``mode[:k=v,k=v...]`` CLI specs, e.g.
    ``wcc_proportional_terminal:a=0.25,tref=20,b=2.5,o=1.25``."""
    mode, _, rest = spec.partition(":")
    fields: dict[str, Any] = {}
    if rest:
        for item in rest.split(","):
            key, _, value = item.partition("=")
            field = _SCENARIO_KEYS.get(key.strip())
            if field is None or not value:
                raise ValueError(f"unknown scenario parameter: {item!r}")
            fields[field] = (value if field == "equipment_scenario"
                             else float(value))
    return TerminalScenario(mode=mode.strip(), **fields)


def thermal_record(row: Mapping[str, Any], priors: EngineeringPriors | None = None) -> dict:
    """Reuse strict C/UA/carrier mapping, then declare equipment assumptions.

    Signature capacity is a whole-building quantity. Its allocated household
    share uses min(1, dwelling area/building ERA), the legacy mapping's explicit
    geometric assumption. Invalid/missing ERA or capacity uses declared W/m².
    Solar is deliberately disabled until aperture semantics are confirmed.
    """
    p = priors or EngineeringPriors()
    hid = str(row["household_id"])
    hp = household_params_from_row(row, household_id=hid, hp_cop=p.heat_pump_cop)
    area = hp.area_m2
    assert area is not None
    building_area = _float(row.get("qb_area_era_m2"))
    whole_capacity = _float(row.get("qb_power_heating_signature_kW"))
    if building_area is not None and building_area > 0 and whole_capacity is not None and whole_capacity > 0:
        area_share = min(1.0, area / building_area)
        capacity = whole_capacity * 1000 * area_share
        capacity_source = "qb_building_signature_W*min(1,survey_floor_area/qb_building_ERA);allocation_assumption"
    else:
        area_share = None
        capacity = area * p.capacity_missing_W_m2
        capacity_source = f"{p.version}:missing_capacity_or_building_area:{p.capacity_missing_W_m2}W/m2"
    if not math.isfinite(capacity) or capacity <= 0:
        raise ValueError(f"{hid}: invalid allocated capacity {capacity}")
    carriers = []
    for component in hp.carriers:
        c = component.model_dump(mode="json")
        carrier = c["carrier"]
        if carrier == "electricity":
            is_hp = "heat_pump" in (component.provenance or "")
            c["cop"] = p.heat_pump_cop if is_hp else p.direct_electric_cop
            c["provenance"] = f"{component.provenance};{p.version}:declared_constant_COP={c['cop']}"
        else:
            c["efficiency"] = getattr(p, f"{carrier}_efficiency", p.other_efficiency)
            c["provenance"] = f"{component.provenance};{p.version}:declared_conversion_efficiency={c['efficiency']}"
            if carrier in {"unknown", "other"}:
                c["provenance"] += ";accounting_equivalent_only_not_measured_final_energy"
        carriers.append(c)
    # Design at full opening: Q = m*cp*(1-exp(-UA/(m*cp)))*(Ts-Tr).
    ts_design = min(p.wcc_supply_max_C, max(p.wcc_supply_min_C,
        p.wcc_supply_ref_C + p.wcc_slope * (p.wcc_outdoor_ref_C-p.design_outdoor_C)))
    delta = ts_design - p.design_room_C
    if not 0 < p.emitter_water_drop_K < delta:
        raise ValueError("emitter design water drop must be between zero and supply-room difference")
    flow = capacity / (4186.0 * p.emitter_water_drop_K)
    conductance = flow * 4186.0
    emitter_ua = -conductance * math.log(1 - capacity / (conductance * delta))
    return {
        "household_id": hid, "building_id": hp.building_id,
        "area_m2": area, "building_area_m2": building_area,
        "C_J_K": hp.c_J_K, "UA_W_K": hp.ua_W_K,
        "tau_h": hp.c_J_K / hp.ua_W_K / 3600 if hp.ua_W_K > 0 else None,
        "heating_capacity_W": capacity, "heating_capacity_source": capacity_source,
        "building_capacity_W": whole_capacity * 1000 if whole_capacity is not None else None,
        "capacity_area_share": area_share, "carriers": carriers,
        "raw_solar_aperture": _float(row.get("qb_solar_gain_factor_signature_m2")),
        "solar_policy": "off_unconfirmed_signature_aperture_semantics",
        "quality_flags": hp.quality_flags,
        "parameter_provenance": hp.provenance,
        "wcc": {"t_supply_ref_C":p.wcc_supply_ref_C,"t_out_ref_C":p.wcc_outdoor_ref_C,
                "slope":p.wcc_slope,"t_supply_min_C":p.wcc_supply_min_C,
                "t_supply_max_C":p.wcc_supply_max_C,"outdoor_cutoff_C":p.wcc_outdoor_cutoff_C,
                "provenance":p.version},
        "emitter": {"ua_emitter_W_K":emitter_ua,"max_flow_kg_s":flow,
                    "fixed_opening":p.fixed_opening,
                    "provenance":f"{p.version}:size_at_allocated_capacity;Tr={p.design_room_C};Tout={p.design_outdoor_C};Ts={ts_design}"},
        "terminal": {"proportional_band_K":p.proportional_band_K,
                     "close_offset_K":p.close_offset_K,
                     "room_feedback_alpha":p.room_feedback_alpha,
                     "feedback_reference_C":p.feedback_reference_C,
                     "half_band_K":p.hysteresis_half_band_K,
                     "on_target_change":"reevaluate","t_proxy":"room_air",
                     "manual_terminal_override":False,"provenance":p.version},
    }


def audit_cohort(data_root: str | Path, output_dir: str | Path | None = None,
                 *, priors: EngineeringPriors | None = None,
                 building_assignments=None,
                 equipment_recipe: str = "legacy_qb_first_v1",
                 qb_equipment_fallback: bool = False) -> dict:
    """Audit all rows without exporting address, coordinates or biographies.

    ``equipment_recipe`` selects the resolution used for the no-heat
    exclusion and the resolved carrier/status counters — audit, candidate
    selection and prepare all consume the same equipment result."""
    root = Path(data_root)
    unresolved = set()
    if building_assignments is not None:
        from ..building_assignment import load_verified_bundle
        rows, unresolved, _ = load_verified_bundle(building_assignments, root)
    else:
        rows = load_household_rows(root)
    trace_path = root / "raw/households" / TRACE_FILE
    trace: defaultdict[str, dict[str, Any]] = defaultdict(lambda: {"n_rows":0,"starts":[],"missing_total_kw":0,
        "missing_occupancy":0,"missing_sleeping":0,"invalid_interval":0,
        "negative_load":0,"appliance_missing":0,"aggregate_sum_kWh":0.0,
        "appliance_sum_kWh":0.0,"finite_aggregate_rows":0,
        "aggregate_equal_appliance_rows":0,"sum_difference_kW":0.0,
        "sum_abs_difference_kW":0.0,"occupied_intervals":0})
    with trace_path.open(newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            rec = trace[row["household_id"]]
            rec["n_rows"] += 1
            hh, mm = row["time"].split(":")[:2]
            rec["starts"].append(int(hh)*3600+int(mm)*60)
            rec["invalid_interval"] += int(_float(row.get("interval_minutes")) != 15)
            for key in ("occupancy", "sleeping"):
                rec[f"missing_{key}"] += int(row.get(key) not in {"0","1"})
            rec["occupied_intervals"] += int(row.get("occupancy") == "1")
            total = _float(row.get("total_kw"))
            apps = [_float(row.get(col)) for col in APPLIANCE_COLS]
            app_sum = sum(v for v in apps if v is not None)
            rec["appliance_missing"] += sum(v is None for v in apps)
            rec["appliance_sum_kWh"] += app_sum * .25
            if total is None:
                rec["missing_total_kw"] += 1
            else:
                rec["negative_load"] += int(total < 0)
                rec["finite_aggregate_rows"] += 1
                rec["aggregate_sum_kWh"] += total * .25
                difference = total - app_sum
                rec["sum_difference_kW"] += difference
                rec["sum_abs_difference_kW"] += abs(difference)
                rec["aggregate_equal_appliance_rows"] += int(abs(difference)<1e-9)
    records: list[dict[str, Any]] = []
    thermal_failures: Counter[str] = Counter()
    exclusion: Counter[str] = Counter()
    carrier_counts: Counter[str] = Counter()
    all_carriers: Counter[str] = Counter()
    all_carrier_flags: Counter[str] = Counter()
    eligible_carriers: Counter[str] = Counter()
    all_sources: Counter[str] = Counter()
    all_systems: Counter[str] = Counter()
    resolved_status: Counter[str] = Counter()
    resolved_carriers: Counter[str] = Counter()
    egids=Counter(row.get("qb_egid") for row in rows.values() if row.get("qb_egid"))
    tau=[]
    for hid, row in sorted(rows.items(),key=lambda x:int(x[0])):
        reasons=[]
        if hid in unresolved:
            reasons.append("building_assignment:unresolved")
        thermal=None
        all_sources[row.get("qb_source_heating") or "<missing>"] += 1
        all_systems[row.get("qb_system_heating") or "<missing>"] += 1
        # Classify all 985 candidates, including rejected thermal rows.
        source=row.get("qb_source_heating") or row.get("energy_source_space_heating")
        system=row.get("qb_system_heating") or row.get("space_heating_system")
        classified,cflags=carrier_components_from_source(source,system,
            hp_cop=(priors or EngineeringPriors()).heat_pump_cop)
        all_carriers[classified[0].carrier.value] += 1
        all_carrier_flags.update(cflags)
        # The resolved equipment result is the single authority for the
        # no-heat exclusion and the audit carrier label; QB labels remain
        # provenance only (a QB 'No heat generator' cannot exclude a
        # household whose survey declares a valid device).
        from .equipment import resolve_equipment as _resolve_equipment
        eq_res=_resolve_equipment(row,row,recipe=equipment_recipe,
            priors=priors or EngineeringPriors(),
            qb_equipment_fallback=qb_equipment_fallback,
            valid_match=(hid not in unresolved
                         if unresolved is not None else None))
        resolved_status[eq_res["status"]] += 1
        resolved_carriers[eq_res["carrier"]] += 1
        no_heat_generator=eq_res["no_heat_generator"]
        if no_heat_generator:
            reasons.append("equipment:no_heat_generator")
        try:
            thermal=thermal_record(row,priors)
            tau.append(thermal["tau_h"])
            carrier_counts[thermal["carriers"][0]["carrier"]] += 1
        except (ValueError,TypeError) as exc:
            reason=str(exc).split(":",1)[-1].strip()
            thermal_failures[reason] += 1
            reasons.append("thermal:"+reason)
        tr=trace.get(hid)
        if tr is None:
            reasons.append("trajectory_missing")
        else:
            if sorted(tr["starts"]) != list(range(0,86400,900)):
                reasons.append("trajectory_incomplete_or_duplicate_grid")
            for key in ("missing_total_kw","missing_occupancy","missing_sleeping","invalid_interval","negative_load"):
                if tr[key]: reasons.append("trajectory:"+key)
        for reason in reasons: exclusion[reason] += 1
        if not reasons:
            assert thermal is not None
            eligible_carriers[thermal["carriers"][0]["carrier"]] += 1
        records.append({"household_id":hid,"included":not reasons,"exclusion_reasons":reasons,
            "trajectory":{k:v for k,v in tr.items() if k!="starts"} if tr else None,
            "thermal":thermal,"egid_reused_count":egids[row.get("qb_egid")],
            "shared_equipment_enabled":False,
            "candidate_carrier":classified[0].carrier.value,
            "candidate_carrier_flags":cflags,
            "resolved_carrier":eq_res["carrier"],
            "resolved_status":eq_res["status"],
            "resolved_technology":eq_res.get("technology"),
            "final_energy_available":eq_res.get("final_energy_available"),
            "system_no_heat_generator":no_heat_generator,
            "system_mentions_no_heat_generator":"no heat generator" in (system or "").lower()})
    tcounts: Counter[str] = Counter()
    for tr in trace.values():
        for key,value in tr.items():
            if key!="starts": tcounts[key] += value
    summary={
        "candidate_households":len(rows),"trajectory_households":len(trace),
        "trajectory_rows":sum(t["n_rows"] for t in trace.values()),
        "thermal_mapped_households":sum(r["thermal"] is not None for r in records),
        "thermal_and_trajectory_eligible_households":sum(
            all(reason=="equipment:no_heat_generator" for reason in r["exclusion_reasons"])
            for r in records),
        "eligible_households":sum(r["included"] for r in records),
        "thermal_failures":dict(thermal_failures),"exclusion_counts":dict(exclusion),
        "eligible_ids":[r["household_id"] for r in records if r["included"]],
        "thermal_carrier_counts":dict(carrier_counts),"eligible_carrier_counts":dict(eligible_carriers),
        "all_candidate_carrier_counts":dict(all_carriers),
        "all_candidate_carrier_flag_counts":dict(all_carrier_flags),
        "no_heat_generator_ids":[r["household_id"] for r in records if r["system_no_heat_generator"]],
        "eligible_no_heat_generator_ids":[r["household_id"] for r in records if r["included"] and r["system_no_heat_generator"]],
        "raw_source_labels":dict(all_sources),"raw_system_labels":dict(all_systems),
        "equipment_recipe":equipment_recipe,
        "resolved_status_counts":dict(resolved_status),
        "resolved_carrier_counts":dict(resolved_carriers),
        "unique_egids":len(egids),"reused_egids":sum(n>1 for n in egids.values()),
        "households_on_reused_egids":sum(n for n in egids.values() if n>1),
        "invalid_building_area_households":[hid for hid,row in rows.items()
            if (_float(row.get("qb_area_era_m2")) or 0)<=0],
        "tau_h_min":min(t for t in tau if t is not None),
        "tau_h_median":median(t for t in tau if t is not None),
        "tau_h_max":max(t for t in tau if t is not None),
        "trajectory_totals":dict(tcounts),
        "unmatched_trace_ids":sorted(set(trace)-set(rows)),
        "capacity_fallback_count":sum(r["thermal"] is not None and r["thermal"]["capacity_area_share"] is None for r in records),
        "source_hashes":{str(path.relative_to(root)):_sha(path) for path in (
            root/"raw/households"/HOUSEHOLD_FILE,trace_path,root/"raw/weather"/WEATHER_FILE)},
        "engineering_priors":asdict(priors or EngineeringPriors()),
        "recorded_assumptions":{
            "occupancy":"one representative decision-maker; household boolean; no member expansion",
            "gains":"shared backend defaults:90W/present-equivalent; non-HVAC heat fraction0.9; 1 person-equivalent",
            "non_hvac":"supplied total_kw aggregate preserved once; named appliances diagnostic only",
            "activity":"supplied simulated single-day activity/occupancy replay tiled; hvac15min lacks named activities, policy sees unknown with sleeping flag",
            "missing":"strict thermal core, complete96-cell occupancy/load day; no missing load imputation",
            "solar":"off; original signature stored pending aperture semantics",
            "building":"duplicate EGID retained as prototype ID; no coupled thermal source or WCC permission",
            "unknown_carriers":"separate accounting equivalent; excluded from grid savings claims",
        },
    }
    result={"summary":summary,"records":records}
    if output_dir is not None:
        out=Path(output_dir);out.mkdir(parents=True,exist_ok=True)
        (out/"cohort_audit.json").write_text(json.dumps(result,indent=2,sort_keys=True),encoding="utf-8")
        fields=["household_id","included","exclusion_reasons","egid_reused_count","carrier","resolved_carrier","resolved_status","resolved_technology","final_energy_available","area_m2","C_J_K","UA_W_K","tau_h","heating_capacity_W","heating_capacity_source","capacity_area_share","trajectory_rows","missing_total_kw","aggregate_kWh","appliance_kWh"]
        with (out/"cohort_manifest.csv").open("w",newline="",encoding="utf-8") as stream:
            writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader()
            for r in records:
                th=r["thermal"] or {};tr=r["trajectory"] or {}
                writer.writerow({"household_id":r["household_id"],"included":r["included"],
                    "exclusion_reasons":";".join(r["exclusion_reasons"]),"egid_reused_count":r["egid_reused_count"],
                    "carrier":th.get("carriers",[{}])[0].get("carrier"),
                    "resolved_carrier":r.get("resolved_carrier"),
                    "resolved_status":r.get("resolved_status"),
                    "resolved_technology":r.get("resolved_technology"),
                    "final_energy_available":r.get("final_energy_available"),
                    **{key:th.get(key) for key in fields[9:16]},
                    "trajectory_rows":tr.get("n_rows"),"missing_total_kw":tr.get("missing_total_kw"),
                    "aggregate_kWh":tr.get("aggregate_sum_kWh"),"appliance_kWh":tr.get("appliance_sum_kWh")})
        (out/"cohort_methods.md").write_text(_methods(summary),encoding="utf-8")
    return result


def select_representative_households(audit: dict, count: int=24,
                                     allow_no_heat_generator: bool=False) -> list[str]:
    """Deterministic coverage sample across carriers and thermal inertia.

    This purposive mechanism sample is not a population-weighted estimator.
    ``allow_no_heat_generator`` admits only households whose sole exclusion
    reason is a declared no-heat-generator record — the named retrofit
    counterfactual installs that device; every other exclusion still
    applies.
    """
    if count<1: raise ValueError("count must be positive")
    groups=defaultdict(list)
    for rec in audit["records"]:
        admissible = rec["included"] or (
            allow_no_heat_generator
            and rec["exclusion_reasons"] == ["equipment:no_heat_generator"])
        if admissible and rec["thermal"]:
            groups[rec["thermal"]["carriers"][0]["carrier"]].append(rec)
    queues={}
    for carrier,recs in groups.items():
        order=sorted(recs,key=lambda r:(r["thermal"]["tau_h"],int(r["household_id"])))
        # Pick median first, then alternating extremes, then inward quantiles.
        queue=[]
        while order:
            queue.append(order.pop(len(order)//2)["household_id"])
            if order:queue.append(order.pop(0)["household_id"])
            if order:queue.append(order.pop(-1)["household_id"])
        queues[carrier]=queue
    selected: list[str] = []
    while len(selected)<count and any(queues.values()):
        for carrier in sorted(queues):
            if queues[carrier] and len(selected)<count:selected.append(queues[carrier].pop(0))
    return selected


def build_run_config(household_ids: Sequence[str], frozen_profiles: Sequence[Any] | Mapping[str,Any],
                     equipment_mode: str, replicate_id: str, output_dir: str | Path,
                     *, data_root: str | Path, priors: EngineeringPriors | None=None,
                     dr_enabled: bool=True,warmup_days: int=7,evaluation_days: int=3,
                     evaluation_start: str="2025-01-15T00:00:00+01:00",
                     decision_check_s: int=900,physics_substep_s: int=60,
                     base_seed: int=20261013,initial_temperature_offset_K: float=0.,
                     offered_delta_K: float=2.,event_start_hour: float=18.,event_duration_h: float=2.,
                     run_id: str | None=None,policy_params: dict | None=None,
                     building_assignments=None,
                     thermal_overlay: Mapping[str,Mapping[str,Any]] | None=None,
                     equipment_profile: Mapping[str,Any] | None=None,
                     equipment_scenario: str="observed",
                     dr_events: Sequence[Mapping[str,Any]] | None=None,
                     r2c2_iso: Mapping[str, Any] | None=None,
                     horizon_s: int | None=None) -> dict:
    """Build a standard scenario + closed_loop mapping accepted by load_wiring.

    Both arms must receive the identical FrozenProfile objects. The caller
    records ``study_windows`` separately and forks the shared warmup checkpoint.

    ``thermal_overlay`` (frozen thermal_profile households) replaces only
    C_J_K; UA/capacity/building identity remain the strict mapping.
    ``equipment_profile`` + ``equipment_scenario`` select the carrier list
    (accounting-only counterfactuals apply identically to both arms).
    ``dr_events`` supplies an explicitly compiled event list; when omitted
    the historical single evening event is generated.
    """
    from .normalization import study_policy_parameters
    from .equipment import effective_carriers
    mode=EquipmentMode(equipment_mode).value
    if warmup_days<0 or evaluation_days<1:raise ValueError("invalid study duration")
    if decision_check_s<=0 or 900%decision_check_s:raise ValueError("decision grid must divide900s so presence duration is conserved")
    if offered_delta_K<0:raise ValueError("offered_delta_K must be non-negative")
    if dr_events is None and (event_start_hour<0 or event_duration_h<=0 or event_start_hour+event_duration_h>evaluation_days*24):
        raise ValueError("DR event outside evaluation horizon")
    evaluation_dt=datetime.fromisoformat(evaluation_start)
    if evaluation_dt.tzinfo is None:raise ValueError("evaluation_start must include UTC offset")
    if any((evaluation_dt.hour,evaluation_dt.minute,evaluation_dt.second)):
        raise ValueError("evaluation_start must be local midnight to align daily replay")
    profiles=list(frozen_profiles.values()) if isinstance(frozen_profiles,Mapping) else list(frozen_profiles)
    by_hid={str(f.scenario_person["household_id"]):f for f in profiles}
    if len(by_hid)!=len(profiles):raise ValueError("one representative profile per household required")
    if building_assignments is not None:
        from ..building_assignment import load_verified_bundle
        rows, unresolved, _ = load_verified_bundle(building_assignments, data_root)
        if set(map(str, household_ids)) & unresolved:
            raise ValueError("Selected household has unresolved building assignment")
    else:
        rows = load_household_rows(data_root)
    households=[];persons=[];policy_profiles=[];overrides={};permissions={}
    for hid in map(str,household_ids):
        frozen=by_hid[hid]
        person=dict(frozen.scenario_person)
        policy=dict(frozen.policy_profile)
        for key in ("T_pref_C","comfort_low_C","comfort_high_C"):
            if person[key]!=policy[key]:raise ValueError(f"{hid}: policy/evaluation reference mismatch:{key}")
        thermal=thermal_record(rows[hid],priors)
        if thermal_overlay is not None:
            overlay=thermal_overlay[hid]
            thermal["C_J_K"]=overlay["C_J_K"]
            thermal["c_source"]=overlay.get("sources",{}).get("C_J_K","thermal_profile")
        if equipment_profile is not None:
            # The resolved equipment result is the single authority: a
            # valid survey device is never excluded because the QB proxy
            # labels the building 'No heat generator' (the 938 case), and
            # explicit survey no-heat rejects prepare unless an explicit
            # counterfactual override marks the run.
            eq_res=equipment_profile["households"][hid]
            if not eq_res["included_in_equipped_experiment"]:
                # Observed no-heat households stay safely excluded from a
                # heating study — the only supported override is the
                # explicit counterfactual retrofit scenario, which
                # installs the device it declares.
                if not (equipment_scenario
                        == "counterfactual_heat_pump_retrofit"
                        and eq_res.get("no_heat_generator")):
                    raise ValueError(f"{hid}: equipment:{eq_res['status']}; excluded from heating study")
            carriers=effective_carriers(eq_res,equipment_scenario,priors or EngineeringPriors())
            thermal["carriers"]=carriers
            thermal["equipment_status"]=eq_res["status"]
            thermal["equipment_scenario"]=equipment_scenario
            from .equipment import final_energy_available as _fe_avail
            _avail, _reason = _fe_avail(eq_res, equipment_scenario)
            thermal["equipment_evidence"]={
                "technology":eq_res.get("technology"),
                "conversion_status":eq_res.get("conversion_status"),
                "declared_carrier":eq_res.get("declared_carrier"),
                "final_energy_available":_avail,
                "unavailable_reason":_reason,
                "ambient_source":eq_res.get("ambient_source")}
        else:
            # Without a frozen profile the QB label is the only evidence;
            # a real 'no heat generator' still excludes the household from
            # a heating study.
            if (rows[hid].get("qb_system_heating") or rows[hid].get("space_heating_system") or "").strip().lower()=="no heat generator":
                raise ValueError(f"{hid}: equipment:no_heat_generator; excluded from heating study")
        if building_assignments is not None:
            # Only the building reference follows the new proxy. Frozen traits,
            # preferences, event parameters and RNG identities stay unchanged.
            if "building_id" in person:
                person["building_id"] = thermal["building_id"]
            if "building_id" in policy:
                policy["building_id"] = thermal["building_id"]
        persons.append(person);policy_profiles.append(policy)
        control = policy.get("heating_control_context") or rows[hid].get("Heating_control")
        permissions[person["person_id"]] = ([] if str(control).lower() == "collective" else
            ["request_local_setpoint", "accept_dr", "decline_dr", "withdraw_dr"])
        psource="strict_survey_qbuildings_C_UA;"+(priors or EngineeringPriors()).version
        if thermal_overlay is not None:
            psource+=";thermal_profile:"+str(thermal.get("c_source","thermal_profile"))
        if equipment_profile is not None:
            psource+=f";equipment:{equipment_profile.get('equipment_recipe')}:{thermal.get('equipment_status')}:{equipment_scenario}"
        households.append({"household_id":hid,"building_id":thermal["building_id"],
            "building_group_verified":False,"C_J_K":thermal["C_J_K"],"UA_W_K":thermal["UA_W_K"],
            "initial_temperature_C":person["T_pref_C"]+initial_temperature_offset_K,
            "initial_target_C":person["T_pref_C"],"heating_capacity_W":thermal["heating_capacity_W"],
            "heating_source":thermal["carriers"][0]["carrier"],"cooling_enabled":False,
            "parameter_source":psource})
        overrides[hid]={"carriers":thermal["carriers"],"area_m2":thermal["area_m2"],
            "heating_capacity_source":thermal["heating_capacity_source"],
            "local_setpoint_effective":mode!="wcc_fixed_terminal",
            "wcc":thermal["wcc"],"emitter":thermal["emitter"],"terminal":thermal["terminal"],
            "solar_aperture_factor":0.0}
        if r2c2_iso is not None:
            overrides[hid]["r2c2_iso"] = dict(r2c2_iso)
        if thermal.get("equipment_evidence") is not None:
            overrides[hid]["equipment"]=dict(thermal["equipment_evidence"],
                scenario=thermal.get("equipment_scenario","observed"),
                status=thermal.get("equipment_status"))
    if len({h["household_id"] for h in households})!=len(households):raise ValueError("duplicate selection")
    windows=study_windows(warmup_days,evaluation_days,event_start_hour,event_duration_h)
    horizon=horizon_s if horizon_s is not None else windows["evaluation_end_s"]
    if horizon<=warmup_days*86400:raise ValueError("horizon must exceed warmup")
    tile_days=max(warmup_days+evaluation_days,(horizon+86399)//86400)
    sid=run_id or f"parameterized-{mode}-{replicate_id}"
    # Local-date arithmetic keeps calendar midnights across DST
    # transitions (a fixed-offset subtraction would drift by an hour).
    from zoneinfo import ZoneInfo as _ZoneInfo
    _tz=_ZoneInfo("Europe/Zurich")
    _cal_day=(evaluation_dt.date()-timedelta(days=warmup_days))
    _calendar_start=datetime(_cal_day.year,_cal_day.month,_cal_day.day,
                             tzinfo=_tz)
    scenario={"schema_version":"0.1","run_id":sid,"mode":"offline",
        "calendar_start":_calendar_start.isoformat(),
        "calendar_timezone":"Europe/Zurich","id_namespace":"verified_household_crosswalk_v1",
        "horizon_s":horizon,"decision_check_s":decision_check_s,
        "physics_substep_s":physics_substep_s,"thermal_model":"rc_2r2c" if r2c2_iso is not None else "rc_1r1c",
        "equipment_mode":mode,
        "behavior_source":"archived_trace","resident_policy":"survey_feedback_v0",
        "seed_spec":{"replicate_id":replicate_id,"base_seed":base_seed,
            "channels":["traits","dr_event","comfort_hazard","adjustment"]},
        "permissions":permissions,"households":households,"persons":persons,
        "weather":{"epw_path":str(Path(data_root)/"raw/weather"/WEATHER_FILE),"source":"lausanne_tmyx_standard_time;solar_disabled"},
        "note":"One representative decision-maker per household; supplied simulated single-day household-boolean activity/occupancy replay tiled. Winter engineering priors; independent EGID prototypes; solar disabled pending signature semantics. Warmup/evaluation windows stored in study manifest."}
    wiring={"policy":{"kind":"survey_feedback_v0","profiles":policy_profiles,
        "params":policy_params if policy_params is not None else study_policy_parameters()},
        "source":{"kind":"hvac15min","path":str(Path(data_root)/"raw/households"/TRACE_FILE),
            "household_ids":list(map(str,household_ids)),"tile_days":tile_days,
            "expand_to_members":False,"day_origin_s":0,"source_run_id":"hvac15min_one_day_tiled_study_v1"},
        "weather":{"solar":"off"},"household_overrides":overrides,
        "dr_events":[dict(e) for e in dr_events] if dr_events is not None else
            ([{"event_id":"winter-evening-001","start_s":windows["event_start_s"],
            "end_s":windows["event_end_s"],"offered_delta_K":offered_delta_K,"direction":"heating"}] if dr_enabled else [])}
    return {"scenario":scenario,"closed_loop":wiring,"outputs_dir":str(output_dir)}


def study_windows(warmup_days: int=7,evaluation_days: int=3,event_start_hour: float=18.,event_duration_h: float=2.) -> dict[str,int]:
    start=warmup_days*86400
    event_start=start+int(event_start_hour*3600)
    event_end=event_start+int(event_duration_h*3600)
    return {"warmup_start_s":0,"warmup_end_s":start,"evaluation_start_s":start,
        "event_start_s":event_start,"event_end_s":event_end,"recovery_start_s":event_end,
        "evaluation_end_s":(warmup_days+evaluation_days)*86400,
        "recovery_end_s":(warmup_days+evaluation_days)*86400}


def _methods(s: dict) -> str:
    return f'''# Real-input cohort and scenario methods

The eligible cohort contains {s["eligible_households"]} households. It supports a mechanism study conditional on one supplied simulated activity/occupancy day and explicit winter behavioral and equipment assumptions. A purposive carrier/thermal-inertia sample supports device comparisons; its average is not a population-weighted estimate.

## Input coverage and exclusions

All {s["candidate_households"]} household rows were checked. Strict existing thermal mapping succeeds for {s["thermal_mapped_households"]}; exclusions are {json.dumps(s["thermal_failures"],ensure_ascii=False)}. The activity file contains {s["trajectory_households"]} households and {s["trajectory_rows"]} 15-minute rows. Inclusion additionally requires exactly 96 distinct quarter-hour cells with known total load, occupancy and sleeping values, giving {s["thermal_and_trajectory_eligible_households"]} complete thermal/trajectory households. Explicit `No heat generator` records are excluded from the equipped heating experiment, leaving {s["eligible_households"]} eligible households. Uncertain or mixed source labels remain explicit unknown-carrier equipment assumptions. Reasons can overlap; see cohort_manifest.csv. Raw files remain read-only and their SHA256 digests are recorded.

The supplied total_kw aggregate is preserved once per household. Named appliances remain diagnostics. Across finite aggregates, {s["trajectory_totals"]["aggregate_equal_appliance_rows"]} rows equal the named appliance sum. The sum of aggregate-minus-appliance differences over those intervals is {s["trajectory_totals"]["sum_difference_kW"]*.25:.3f} kWh. Missing aggregate values are excluded, never converted to zero. Household occupancy is a boolean. One representative decision-maker and one present-person heat equivalent are modeled; household load is never multiplied by member count. The adapter retains sleeping status but has no named activity: activity-dependent rates use the declared unknown category.

## Thermal physics and equipment assumptions

C = specific Wh/m²/K × survey dwelling area × 3600; UA = specific kW/m²/K × survey dwelling area × 1000, using the existing strict mapper without legacy area/capacitance imputation. C/UA has median {s["tau_h_median"]:.2f} h (range {s["tau_h_min"]:.2f}–{s["tau_h_max"]:.2f} h). The building signature capacity is allocated using min(1, dwelling area/building ERA), as an explicit geometric approximation. Invalid building area or missing capacity uses 80 W/m² ({s["capacity_fallback_count"]} mapped households); allocation is not equipment calibration.

The four existing devices share C, UA and allocated capacity. WCC uses 45°C supply at 0°C outdoor, slope 1 K/K, limits 25–60°C and cutoff 15.5°C. The emitter is sized to allocated capacity at −7°C outdoor, 52°C supply and 20°C room with a 10 K water drop. Fixed opening is 1. The proportional terminal has 2 K band and closing target+1 K; hysteresis is ±0.5 K. Valve temperature proxy is room air. There is no manual override or building-control permission. Fixed-terminal setpoint requests remain physically unsupported and their failures are retained.

Heat-pump COP is 3; direct electric COP 1; gas/oil/biomass efficiencies are 0.90/0.85/0.80; district 1. These constants are engineering assumptions, not household observations. Existing source classification is retained. Mixed and unrecognized sources stay unknown. Unknown/other conversion factor 1 denotes a delivered-energy accounting equivalent; it supplies no electricity claim. EPW dry-bulb temperature uses Lausanne local standard-time interval means. Solar is disabled because the signature aperture scaling has not been independently established; raw values are retained in the audit.

There are {s["unique_egids"]} unique EGIDs, {s["reused_egids"]} reused EGIDs covering {s["households_on_reused_egids"]} rows. Reuse is treated as prototype reuse; no shared source capacity is enabled.

## Frozen preference, paired arms and time

The verified entity crosswalk binds predicted or survey profiles to household IDs. Each entity/replicate is sampled once by the normalization module. That FrozenProfile supplies both policy traits and scenario.persons comfort reference; scenario assembly checks exact equality. Numeric temperature preference and comfort limits are declared priors, separate from surveyed comfort labels and DR tolerance. The shared policy parameters record all response, delay, cooldown, acceptance and withdrawal mappings.

Evaluation starts 2025-01-15 at 00:00 Europe/Zurich; calendar start is moved backward by the chosen warmup length. The supplied simulated single-day activity/occupancy replay is tiled throughout warmup and evaluation, with Lausanne TMY weather progression. The default seven-day warmup uses the same policy and device and is excluded from metrics; convergence must be checked against different initial temperatures and fourteen-day warmup. Default DR is 18:00–20:00 on the first evaluation day, with 52 subsequent recovery hours in a three-day evaluation. The shared warmup checkpoint is forked to DR/no-DR arms. Daily comfort feedback stays enabled in both. Event execution, arbitration, control ownership and recovery use the shared DRSessionManager.
'''


def main() -> None:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root",required=True,type=Path)
    parser.add_argument("--output-dir",required=True,type=Path)
    args=parser.parse_args()
    result=audit_cohort(args.data_root,args.output_dir)
    summary={k:v for k,v in result["summary"].items() if k not in {"eligible_ids","source_hashes"}}
    print(json.dumps(summary,indent=2))


if __name__=="__main__":main()
