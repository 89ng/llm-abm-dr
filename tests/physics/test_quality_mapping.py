"""Parameter-source mapping and data-quality policies (04 doc table)."""
from __future__ import annotations

import pytest

from ph_builders import ideal_household, param_set
from urban_energy.contracts.enums import CarrierKind, EquipmentMode
from urban_energy.parameters.thermal import (
    LEGACY_COMPAT_DEFAULTS,
    MissingDataPolicy,
    ThermalParameterSet,
    apply_quality_policy,
    household_params_from_row,
)
from urban_energy.parameters.thermal.mapping import MissingParameterError

ROW = {
    "household_id": "r1",
    "floor_area_m2": "80",
    "qb_thermal_specific_capacity_Wh_m2_K": "110",
    "qb_thermal_transmittance_signature_kW_m2_K": "0.0015",
    "qb_power_heating_signature_kW": "8.5",
    "qb_solar_gain_factor_signature_m2": "0.05",
    "qb_source_heating": "Gas",
    "qb_egid": "9001",
    "qb_area_era_m2": "400",
}


def test_row_mapping_values_and_provenance() -> None:
    p = household_params_from_row(ROW)
    assert p.area_m2 == 80.0
    assert p.c_J_K == pytest.approx(110 * 80 * 3600)
    assert p.ua_W_K == pytest.approx(0.0015 * 1000 * 80)
    assert p.heating_capacity_W == pytest.approx(8500.0)
    assert p.heating_capacity_source == "qbuildings_signature_estimate"
    assert p.solar_aperture_factor == pytest.approx(0.05)
    assert p.building_id == "9001"
    assert p.carriers[0].carrier == CarrierKind.GAS
    assert "survey" in p.provenance["area_m2"]


def test_missing_area_rejected_by_default() -> None:
    row = dict(ROW, floor_area_m2="")
    with pytest.raises(MissingParameterError):
        household_params_from_row(row)


def test_zero_area_rejected_not_nan() -> None:
    for bad in ("0", "-5"):
        row = dict(ROW, floor_area_m2=bad)
        with pytest.raises(MissingParameterError):
            household_params_from_row(row)


def test_missing_signature_rejected() -> None:
    row = dict(ROW, qb_thermal_specific_capacity_Wh_m2_K="")
    with pytest.raises(MissingParameterError):
        household_params_from_row(row)


def test_area_imputation_flagged() -> None:
    row = dict(ROW, floor_area_m2="")
    p = household_params_from_row(row, archetype_area_m2=65.0)
    assert p.area_m2 == 65.0
    assert "area_imputed_archetype" in p.quality_flags
    assert p.provenance["area_m2"] == "archetype_imputation"


def test_legacy_compat_opt_in_only() -> None:
    """Legacy constants apply only under explicit legacy_compat=True and are
    recorded as such — never implicit defaults."""
    row = dict(
        ROW,
        qb_thermal_specific_capacity_Wh_m2_K="",
        qb_thermal_transmittance_signature_kW_m2_K="",
    )
    with pytest.raises(MissingParameterError):
        household_params_from_row(row)
    p = household_params_from_row(row, legacy_compat=True)
    assert p.c_J_K == pytest.approx(
        LEGACY_COMPAT_DEFAULTS["specific_capacity_Wh_m2_K"] * 80 * 3600
    )
    assert "legacy_compat" in p.provenance["c_J_K"]
    # 150 m2 cap rule under legacy mode
    p2 = household_params_from_row(dict(ROW, floor_area_m2="300"), legacy_compat=True)
    assert p2.area_m2 == 150.0
    assert "area_capped_legacy_150m2" in p2.quality_flags


def test_quality_policies() -> None:
    rows = [
        dict(ROW, household_id="ok1"),
        dict(ROW, household_id="no_area", floor_area_m2=""),
        dict(ROW, household_id="zero_area", floor_area_m2="0"),
        dict(ROW, household_id="no_sig", qb_thermal_specific_capacity_Wh_m2_K=""),
        dict(ROW, household_id="unknown_src", qb_source_heating=""),
    ]
    accepted, report = apply_quality_policy(
        rows, policy=MissingDataPolicy.QUARANTINE
    )
    assert set(accepted) == {"ok1", "unknown_src"}
    assert {r.row_key for r in report.rejected} == {"no_area", "zero_area", "no_sig"}
    assert accepted["unknown_src"].carriers[0].carrier == CarrierKind.UNKNOWN

    with pytest.raises(MissingParameterError):
        apply_quality_policy(rows, policy=MissingDataPolicy.REJECT)

    accepted2, report2 = apply_quality_policy(
        rows,
        policy=MissingDataPolicy.IMPUTE,
        imputation_profile={"archetype_area_m2": 70.0},
    )
    assert "no_area" in accepted2
    assert "no_area" in report2.imputed_ids


def test_composite_source_without_shares_unknown() -> None:
    p = household_params_from_row(dict(ROW, qb_source_heating="Oil/Other"))
    assert p.carriers[0].carrier == CarrierKind.UNKNOWN
    assert any("composite" in f for f in p.quality_flags)


def test_capabilities_exposed_for_resolver() -> None:
    """The backend exposes which action types physically apply (P05 path)."""
    from ph_builders import wcc_household, default_wcc
    from urban_energy.parameters.thermal import BuildingThermalParams

    fixed = wcc_household("hf", EquipmentMode.WCC_FIXED_TERMINAL)
    prop = wcc_household("hp", EquipmentMode.WCC_PROPORTIONAL_TERMINAL)
    manual = wcc_household("hm", EquipmentMode.WCC_FIXED_TERMINAL,
                         manual_override=True)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc(),
                              wcc_offset_allowed=True)
    b2 = BuildingThermalParams(building_id="b2", wcc=default_wcc(),
                               wcc_offset_allowed=False)
    prop = prop.model_copy(update={"building_id": "b2"})
    ps = param_set([fixed, prop, manual], [b, b2])
    caps = ps.capabilities()
    from urban_energy.contracts.enums import ActionType

    assert ActionType.REQUEST_LOCAL_SETPOINT not in caps.household_actions["hf"]
    assert ActionType.REQUEST_LOCAL_SETPOINT in caps.household_actions["hp"]
    assert ActionType.REQUEST_TERMINAL_OPENING in caps.household_actions["hm"]
    assert ActionType.REQUEST_WCC_OFFSET in caps.building_actions["b1"]
    assert caps.building_actions["b2"] == []
