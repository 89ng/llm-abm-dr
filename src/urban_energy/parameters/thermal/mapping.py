"""Mapping from upstream data to HouseholdThermalParams.

Two entry points:

* ``params_from_scenario`` — build a ThermalParameterSet from a contract
  ScenarioConfig (synthetic fixtures and explicit runs).
* ``household_params_from_row`` — map one row of the matched household table
  (survey fields + QBuildings ``qb_*`` fields) with explicit provenance.

Parameter-source table (docs/handoff/04_THERMAL_CONTROLS.md):

================== =====================================================
quantity           source / handling
================== =====================================================
household area     survey ``floor_area_m2``; missing -> flagged archetype
                   estimate or quality-policy handling
building area      ``qb_area_era_m2`` kept for sanity checks only
C_J_K              ``qb_thermal_specific_capacity_Wh_m2_K`` * area * 3600
UA_W_K             ``qb_thermal_transmittance_signature_kW_m2_K`` * 1000 * area
solar aperture     ``qb_solar_gain_factor_signature_m2`` used as an
                   aperture coefficient under declared semantics
capacity           ``qb_power_heating_signature_kW`` * 1000, source kept as
                   signature estimate (not a proven nameplate)
heating carrier    ``qb_source_heating`` / survey ``energy_source_space_heating``
                   + ``space_heating_system``; composite sources need explicit
                   shares, otherwise the whole demand is reported as
                   ``unknown`` (never silently electric resistance)
================== =====================================================

Legacy script constants are only reachable via ``legacy_compat=True`` and are
reported in provenance as such.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from ...contracts.enums import CarrierKind, EquipmentMode, ThermalModel
from ...contracts.scenario import ScenarioConfig
from .models import (
    BuildingThermalParams,
    CarrierComponent,
    EmitterParams,
    HouseholdThermalParams,
    TerminalParams,
    ThermalParameterSet,
    WccParams,
)
from .r2c2_iso import build_iso_2r2c_params

# Old script assumptions. NOT implicit defaults: only used when a caller
# explicitly passes legacy_compat=True, and always recorded in provenance.
LEGACY_COMPAT_DEFAULTS: dict[str, Any] = {
    "specific_capacity_Wh_m2_K": 90.0,
    "transmittance_kW_m2_K": 0.002,
    "room_area_m2": 30.0,
    "household_area_cap_m2": 150.0,
    "setback_day_C": 0.8,
    "setback_night_C": 2.0,
    "provenance": "legacy_compat_explicit_opt_in",
}


class MissingParameterError(ValueError):
    """Raised for rows that cannot yield physically valid parameters."""


def _f(row: Mapping[str, Any], key: str) -> float | None:
    v = row.get(key)
    if v is None or v == "" or (isinstance(v, float) and v != v):
        return None
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    if out != out:  # NaN guard: never propagate
        return None
    return out


# --- heating carrier classification -----------------------------------------

_SOURCE_CARRIER: dict[str, CarrierKind] = {
    "oil": CarrierKind.OIL,
    "heating oil": CarrierKind.OIL,
    "gas": CarrierKind.GAS,
    "district heat": CarrierKind.DISTRICT,
    "district heating": CarrierKind.DISTRICT,
    "electricity": CarrierKind.ELECTRICITY,
    "wood": CarrierKind.BIOMASS,
    "biomass (wood, pellets)": CarrierKind.BIOMASS,
    "biomass": CarrierKind.BIOMASS,
    "solar (thermal)": CarrierKind.OTHER,
    "solar thermal installation": CarrierKind.OTHER,
    "others": CarrierKind.OTHER,
    "other": CarrierKind.OTHER,
    "air": CarrierKind.OTHER,  # ambient air: only electricity via heat pump below
    "geothermal probe": CarrierKind.ELECTRICITY,  # ground-source heat pump
    "heat pumps": CarrierKind.ELECTRICITY,
    "heat pump": CarrierKind.ELECTRICITY,
}


def carrier_components_from_source(
    source_label: str | None,
    system_label: str | None = None,
    *,
    composite_shares: dict[str, float] | None = None,
    hp_cop: float | None = None,
) -> tuple[list[CarrierComponent], list[str]]:
    """Classify a heating source label into carrier components.

    Composite labels ("Oil/Other") require explicit ``composite_shares`` keyed
    by CarrierKind value; without them the whole demand is reported under
    ``unknown`` (never silently electric resistance).
    """
    flags: list[str] = []
    label = (source_label or "").strip()
    if not label or label.lower() in {"not determined", "n/a", "na"}:
        flags.append("heating_source_unspecified")
        return [
            CarrierComponent(
                carrier=CarrierKind.UNKNOWN,
                provenance="carrier_unspecified_energy_reported_as_delivered",
            )
        ], flags

    parts = [p.strip() for p in label.split("/") if p.strip()]
    mapped = [_SOURCE_CARRIER.get(p.lower()) for p in parts]
    system = (system_label or "").lower()

    # survey says heat pump / system says heat pump -> electricity with COP
    is_hp = "heat pump" in system or label.lower() in {"heat pumps", "heat pump"}
    if label.lower() == "air" and "heat pump" in system:
        is_hp = True
        mapped = [CarrierKind.ELECTRICITY]
        flags.append("air_source_interpreted_as_heat_pump")

    if any(m is None for m in mapped):
        flags.append(f"heating_source_unmapped:{label}")
        return [
            CarrierComponent(
                carrier=CarrierKind.UNKNOWN,
                provenance=f"unmapped_source_label:{label}",
            )
        ], flags

    if len(set(mapped)) == 1:
        carrier = mapped[0]
        assert carrier is not None
        if is_hp or carrier == CarrierKind.ELECTRICITY:
            if is_hp:
                cop = hp_cop if hp_cop is not None else 1.0
                flags.append(
                    "hp_cop_assumed" if hp_cop is None else "hp_cop_declared"
                )
                return [
                    CarrierComponent(
                        carrier=CarrierKind.ELECTRICITY,
                        cop=cop,
                        provenance="heat_pump_declared_or_inferred",
                    )
                ], flags
            # plain electricity source: carrier known, conversion factor is a
            # declared assumption (direct electric unless stated otherwise)
            flags.append("electric_conversion_factor_assumed_direct")
            return [
                CarrierComponent(
                    carrier=CarrierKind.ELECTRICITY,
                    cop=hp_cop if hp_cop is not None else 1.0,
                    provenance="electricity_source_declared",
                )
            ], flags
        return [
            CarrierComponent(
                carrier=carrier,
                efficiency=1.0,
                provenance=f"source_label:{label};efficiency_assumed_1.0",
            )
        ], flags

    # composite source: explicit shares required
    if composite_shares:
        comps = []
        for carrier_name, share in composite_shares.items():
            comps.append(
                CarrierComponent(
                    carrier=CarrierKind(carrier_name),
                    share=share,
                    provenance=f"composite:{label};share_declared",
                )
            )
        flags.append("composite_source_explicit_shares")
        return comps, flags
    flags.append("composite_source_no_shares_reported_unknown")
    return [
        CarrierComponent(
            carrier=CarrierKind.UNKNOWN,
            provenance=f"composite_source_without_shares:{label}",
        )
    ], flags


# --- row mapping -------------------------------------------------------------


def household_params_from_row(
    row: Mapping[str, Any],
    *,
    household_id: str | None = None,
    equipment_mode: EquipmentMode = EquipmentMode.IDEAL_ROOM_TRACKING,
    archetype_area_m2: float | None = None,
    composite_shares: dict[str, float] | None = None,
    hp_cop: float | None = None,
    emitter: EmitterParams | None = None,
    wcc: WccParams | None = None,
    terminal: TerminalParams | None = None,
    legacy_compat: bool = False,
) -> HouseholdThermalParams:
    """Map one matched-household row to thermal parameters.

    Raises MissingParameterError on missing/zero core thermal fields; the
    caller (``apply_quality_policy``) decides reject/quarantine/impute.
    """
    flags: list[str] = []
    provenance: dict[str, str] = {}
    hid = household_id or str(row.get("household_id") or "")

    area = _f(row, "floor_area_m2")
    if area is not None and area <= 0:
        raise MissingParameterError(f"{hid}: zero/negative floor_area_m2={area}")
    if area is None:
        if archetype_area_m2 is not None:
            area = archetype_area_m2
            flags.append("area_imputed_archetype")
            provenance["area_m2"] = "archetype_imputation"
        elif legacy_compat:
            area = LEGACY_COMPAT_DEFAULTS["household_area_cap_m2"]
            flags.append("area_imputed_legacy_cap150")
            provenance["area_m2"] = "legacy_compat"
        else:
            raise MissingParameterError(f"{hid}: missing floor_area_m2")
    else:
        provenance["area_m2"] = "survey:floor_area_m2"
        if legacy_compat and area > LEGACY_COMPAT_DEFAULTS["household_area_cap_m2"]:
            area = LEGACY_COMPAT_DEFAULTS["household_area_cap_m2"]
            flags.append("area_capped_legacy_150m2")

    spec_cap = _f(row, "qb_thermal_specific_capacity_Wh_m2_K")
    if spec_cap is None and legacy_compat:
        spec_cap = LEGACY_COMPAT_DEFAULTS["specific_capacity_Wh_m2_K"]
        provenance["c_J_K"] = "legacy_compat:90Wh/m2/K"
    if spec_cap is None:
        raise MissingParameterError(
            f"{hid}: missing qb_thermal_specific_capacity_Wh_m2_K"
        )
    provenance.setdefault("c_J_K", "qb_thermal_specific_capacity_Wh_m2_K*area*3600")
    c_J_K = spec_cap * area * 3600.0

    ua_spec = _f(row, "qb_thermal_transmittance_signature_kW_m2_K")
    if ua_spec is None and legacy_compat:
        ua_spec = LEGACY_COMPAT_DEFAULTS["transmittance_kW_m2_K"]
        provenance["ua_W_K"] = "legacy_compat:0.002kW/m2/K"
    if ua_spec is None:
        raise MissingParameterError(
            f"{hid}: missing qb_thermal_transmittance_signature_kW_m2_K"
        )
    provenance.setdefault("ua_W_K", "qb_thermal_transmittance_signature_kW_m2_K*1000*area")
    ua_W_K = ua_spec * 1000.0 * area

    cap_sig = _f(row, "qb_power_heating_signature_kW")
    heating_capacity_W = cap_sig * 1000.0 if cap_sig is not None else None
    cap_source = (
        "qbuildings_signature_estimate" if cap_sig is not None else None
    )
    if cap_sig is None:
        flags.append("heating_capacity_signature_missing")

    qb_area = _f(row, "qb_area_era_m2")
    if qb_area is not None and area > qb_area:
        flags.append("household_area_exceeds_building_area_check")

    source_label = row.get("qb_source_heating") or row.get(
        "energy_source_space_heating"
    )
    system_label = row.get("qb_system_heating") or row.get(
        "space_heating_system"
    )
    carriers, cflags = carrier_components_from_source(
        str(source_label) if source_label else None,
        str(system_label) if system_label else None,
        composite_shares=composite_shares,
        hp_cop=hp_cop,
    )
    flags += cflags
    provenance["carriers"] = "qb_source_heating|energy_source_space_heating"

    aperture = _f(row, "qb_solar_gain_factor_signature_m2")
    if aperture is not None:
        provenance["solar_aperture_factor"] = (
            "qb_solar_gain_factor_signature_m2 as aperture coefficient; "
            "weather.solar_gain_W then means W per unit aperture"
        )

    return HouseholdThermalParams(
        household_id=hid,
        building_id=(str(row["qb_egid"]) if row.get("qb_egid") not in (None, "") else None),
        equipment_mode=equipment_mode,
        c_J_K=c_J_K,
        ua_W_K=ua_W_K,
        area_m2=area,
        solar_aperture_factor=aperture,
        heating_capacity_W=heating_capacity_W,
        heating_capacity_source=cap_source,
        carriers=carriers,
        emitter=emitter,
        wcc=wcc,
        terminal=terminal or TerminalParams(),
        parameter_source="matched_survey_qbuildings_row",
        provenance=provenance,
        quality_flags=flags,
    )


# --- scenario mapping --------------------------------------------------------

# scenario heating_source labels -> (carrier, is_heat_pump)
_SCENARIO_SOURCES: dict[str, tuple[CarrierKind, bool]] = {
    "heat_pump": (CarrierKind.ELECTRICITY, True),
    "direct_electric": (CarrierKind.ELECTRICITY, False),
    "electric": (CarrierKind.ELECTRICITY, False),
    "electricity": (CarrierKind.ELECTRICITY, False),
    "gas": (CarrierKind.GAS, False),
    "gas_boiler": (CarrierKind.GAS, False),
    "oil": (CarrierKind.OIL, False),
    "oil_boiler": (CarrierKind.OIL, False),
    "district": (CarrierKind.DISTRICT, False),
    "district_heat": (CarrierKind.DISTRICT, False),
    "biomass": (CarrierKind.BIOMASS, False),
    "wood": (CarrierKind.BIOMASS, False),
    "other": (CarrierKind.OTHER, False),
    "unknown": (CarrierKind.UNKNOWN, False),
}


def _scenario_carriers(
    heating_source: str | None, cop: float | None, cop_model: str | None
) -> tuple[list[CarrierComponent], list[str]]:
    flags: list[str] = []
    key = (heating_source or "unknown").strip().lower()
    carrier, is_hp = _SCENARIO_SOURCES.get(key, (CarrierKind.UNKNOWN, False))
    if key not in _SCENARIO_SOURCES:
        flags.append(f"heating_source_unmapped:{heating_source}")
    if carrier == CarrierKind.UNKNOWN:
        flags.append("heating_source_unspecified" if not heating_source else "heating_source_unknown")
    if carrier == CarrierKind.ELECTRICITY:
        if cop_model == "linear_t_out":
            raise MissingParameterError(
                "scenario linear_t_out cop needs explicit CarrierComponent; "
                "provide cop/cop_model=constant or extend scenario fields"
            )
        return [
            CarrierComponent(
                carrier=carrier,
                cop=cop if cop is not None else 1.0,
                cop_model="constant",
                provenance=f"scenario:{key}",
            )
        ], flags
    return [
        CarrierComponent(
            carrier=carrier,
            efficiency=1.0,
            cop=cop if cop is not None else 1.0,
            provenance=f"scenario:{key};efficiency_assumed_1.0",
        )
    ], flags


def params_from_scenario(
    scenario: ScenarioConfig,
    *,
    household_overrides: dict[str, dict[str, Any]] | None = None,
    buildings: dict[str, BuildingThermalParams] | None = None,
) -> ThermalParameterSet:
    """Build a ThermalParameterSet from a contract ScenarioConfig.

    ``household_overrides`` may carry extra per-household M2 fields not in the
    frozen contract (emitter, wcc, terminal, carriers, aperture...).
    """
    overrides = household_overrides or {}
    households: dict[str, HouseholdThermalParams] = {}
    for h in scenario.households:
        ov = dict(overrides.get(h.household_id, {}))
        r2c2 = ov.pop("r2c2", None)
        iso = ov.pop("r2c2_iso", None)
        if sum(v is not None for v in (r2c2, iso, h.r2c2)) > 1:
            raise ValueError(f"{h.household_id}: ambiguous r2c2 configuration")
        if iso is not None:
            if not isinstance(iso, Mapping) or ov.get("area_m2") is None:
                raise ValueError("r2c2_iso requires an options mapping and area_m2")
            r2c2 = build_iso_2r2c_params(ov["area_m2"], h.UA_W_K, h.C_J_K, **iso)
        elif r2c2 is None:
            r2c2 = h.r2c2
        if scenario.thermal_model == ThermalModel.RC_2R2C:
            if r2c2 is None:
                raise ValueError(f"{h.household_id}: rc_2r2c requires explicit r2c2 or r2c2_iso")
        elif r2c2 is not None or h.initial_mass_temperature_C is not None:
            raise ValueError(f"{h.household_id}: mass node requires rc_2r2c")
        carriers = ov.pop("carriers", None)
        cflags: list[str] = []
        if carriers is None:
            carriers, cflags = _scenario_carriers(h.heating_source, h.cop, h.cop_model)
        equipment_mode = EquipmentMode(ov.pop("equipment_mode", scenario.equipment_mode))
        local_eff = ov.pop(
            "local_setpoint_effective",
            equipment_mode != EquipmentMode.WCC_FIXED_TERMINAL,
        )
        households[h.household_id] = HouseholdThermalParams(
            household_id=h.household_id,
            building_id=h.building_id,
            equipment_mode=equipment_mode,
            r2c2=r2c2,
            c_J_K=h.C_J_K,
            ua_W_K=h.UA_W_K,
            area_m2=ov.pop("area_m2", None),
            solar_aperture_factor=ov.pop("solar_aperture_factor", None),
            heating_capacity_W=h.heating_capacity_W,
            heating_capacity_source=(
                ov.pop("heating_capacity_source", None) or "scenario_declared"
            ),
            cooling_enabled=h.cooling_enabled,
            cooling_capacity_W=ov.pop("cooling_capacity_W", None),
            cooling_cop=ov.pop("cooling_cop", 3.0),
            carriers=carriers,
            emitter=ov.pop("emitter", None),
            wcc=ov.pop("wcc", None),
            terminal=ov.pop("terminal", TerminalParams()),
            local_setpoint_effective=local_eff,
            parameter_source=h.parameter_source or "scenario",
            provenance={
                "c_J_K": "scenario:C_J_K",
                "ua_W_K": "scenario:UA_W_K",
                **({"equipment_evidence": json.dumps(ov.pop("equipment"),
                                                     sort_keys=True)}
                   if "equipment" in ov else {}),
            },
            quality_flags=cflags,
        )
        if ov:
            raise ValueError(
                f"unknown household_overrides keys for {h.household_id}: {sorted(ov)}"
            )

    return ThermalParameterSet(
        run_id=scenario.run_id,
        thermal_model=scenario.thermal_model,
        physics_substep_s=scenario.physics_substep_s,
        households=households,
        buildings=buildings or {},
        note="params_from_scenario",
    )
