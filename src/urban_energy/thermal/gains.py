"""Internal + solar gain computation for one household and interval.

Rules (docs/handoff/03 + 04):
* people heat scales with the occupant COUNT when counts are known; boolean
  presence uses a declared persons-equivalent;
* sleeping persons still emit heat (sleep != absent);
* appliance load is a household aggregate — never multiplied by persons;
* when both aggregate power and appliance_states are present, the declared
  ``authoritative_power`` channel is used (no double counting);
* a household missing from the frame follows the parameter-set policy
  (zero gains + flag, or reject).
"""
from __future__ import annotations

from typing import NamedTuple

from ..contracts.behavior_frame import HouseholdBehavior
from ..contracts.enums import OccupancySemantics
from ..parameters.thermal.models import GainsConfig, HouseholdThermalParams


class HouseholdGains(NamedTuple):
    total_gain_W: float
    people_gain_W: float
    appliance_heat_W: float
    solar_gain_W: float
    non_hvac_power_W: float
    occupants_present: float | None
    household_occupied: bool
    quality_flags: list[str]


def household_gains(
    hb: HouseholdBehavior | None,
    params: HouseholdThermalParams,
    gains_cfg: GainsConfig,
    solar_gain_W: float,
    *,
    missing_policy: str = "zero_gains_flagged",
) -> HouseholdGains:
    if hb is None:
        if missing_policy == "reject":
            raise ValueError(
                f"{params.household_id}: missing from behavior frame"
            )
        solar = _solar(params, solar_gain_W)
        return HouseholdGains(
            total_gain_W=solar,
            people_gain_W=0.0,
            appliance_heat_W=0.0,
            solar_gain_W=solar,
            non_hvac_power_W=0.0,
            occupants_present=0.0,
            household_occupied=False,
            quality_flags=["behavior_row_missing_zero_gains_assumed"],
        )

    flags: list[str] = []

    # --- people ---
    sleep_W = (
        gains_cfg.sleeping_person_heat_W
        if gains_cfg.sleeping_person_heat_W is not None
        else gains_cfg.person_sensible_heat_W
    )
    if hb.occupants_present is not None:
        awake = hb.occupants_present - (hb.occupants_sleeping or 0)
        people = (
            awake * gains_cfg.person_sensible_heat_W
            + (hb.occupants_sleeping or 0) * sleep_W
        )
        occupants = float(hb.occupants_present)
        occupied = (
            hb.household_occupied
            if hb.household_occupied is not None
            else hb.occupants_present > 0
        )
        if hb.occupants_present > 0 and hb.household_occupied is False:
            flags.append("occupancy_count_boolean_inconsistent")
    else:
        occupied = bool(hb.household_occupied)
        people = (
            gains_cfg.presence_boolean_persons * gains_cfg.person_sensible_heat_W
            if occupied
            else 0.0
        )
        occupants = None
        flags.append("presence_boolean_gain_estimate")

    # --- non-HVAC electricity -> heat ---
    power_W: float
    if hb.appliance_states is not None and (
        hb.authoritative_power == "appliance_states"
        or hb.non_hvac_electric_power_W is None
    ):
        power_W = float(sum(hb.appliance_states.values()))
        if (
            hb.non_hvac_electric_power_W is not None
            and abs(power_W - hb.non_hvac_electric_power_W) > 1e-6
        ):
            flags.append("appliance_states_authoritative_differs_from_aggregate")
    else:
        power_W = hb.non_hvac_electric_power_W or 0.0
    if power_W < 0:
        flags.append("negative_non_hvac_power_clipped")
        power_W = 0.0
    appliance_heat = power_W * gains_cfg.non_hvac_heat_fraction
    if hb.non_hvac_sensible_gain_W is not None:
        appliance_heat = hb.non_hvac_sensible_gain_W
        flags.append("explicit_non_hvac_sensible_gain")

    solar = _solar(params, solar_gain_W)

    return HouseholdGains(
        total_gain_W=people + appliance_heat + solar,
        people_gain_W=people,
        appliance_heat_W=appliance_heat,
        solar_gain_W=solar,
        non_hvac_power_W=power_W,
        occupants_present=occupants,
        household_occupied=occupied,
        quality_flags=flags + [
            f"behavior:{f}" for f in hb.quality_flags
        ],
    )


def _solar(params: HouseholdThermalParams, solar_gain_W: float) -> float:
    if params.solar_aperture_factor is None:
        return solar_gain_W
    return solar_gain_W * params.solar_aperture_factor
