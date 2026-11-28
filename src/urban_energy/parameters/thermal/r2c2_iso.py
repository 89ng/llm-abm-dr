"""Construct a split-loss RC archetype from lumped building parameters."""
from __future__ import annotations

import math

from .models import TwoR2CParams

_EMITTER_CONVECTION = {"radiator": 0.5, "underfloor": 0.3, "convective": 0.85}


def build_iso_2r2c_params(
    area_m2: float,
    ua_W_K: float,
    c_tot_J_K: float,
    emitter_kind: str = "radiator",
    air_loss_fraction: float = 0.45,
    c_air_specific_J_m2K: float = 20000.0,
    h_mass_specific_W_m2K: float = 9.2,
) -> TwoR2CParams:
    """Split the total capacitance and the isothermal envelope conductance."""
    positive = (area_m2, c_tot_J_K, c_air_specific_J_m2K, h_mass_specific_W_m2K)
    if any(not math.isfinite(value) or value <= 0.0 for value in positive):
        raise ValueError("area, total capacitance and specific coefficients must be finite and positive")
    if not math.isfinite(ua_W_K) or ua_W_K < 0.0:
        raise ValueError("ua_W_K must be finite and nonnegative")
    if not 0.0 <= air_loss_fraction <= 1.0:
        raise ValueError("air_loss_fraction must be in [0, 1]")
    if emitter_kind not in _EMITTER_CONVECTION:
        raise ValueError(f"unknown emitter kind {emitter_kind!r}")

    c_air = min(area_m2 * c_air_specific_J_m2K, 0.25 * c_tot_J_K)
    c_mass = c_tot_J_K - c_air
    # Recover the smaller part from the complement so the stored floats sum
    # to the lumped input even when the first subtraction rounded.
    if c_air + c_mass != c_tot_J_K:
        c_air = c_tot_J_K - c_mass
        if c_air > 0.25 * c_tot_J_K:
            c_mass = math.nextafter(c_mass, math.inf)
            c_air = c_tot_J_K - c_mass
    h_air = ua_W_K * air_loss_fraction
    h_mass_out = ua_W_K - h_air
    h_air = ua_W_K - h_mass_out
    return TwoR2CParams(
        c_air_J_K=c_air,
        c_mass_J_K=c_mass,
        h_out_W_K=h_air,
        h_out_mass_W_K=h_mass_out,
        h_mass_W_K=area_m2 * h_mass_specific_W_m2K,
        gains_conv_fraction=0.5,
        solar_conv_fraction=0.15,
        heat_conv_fraction=_EMITTER_CONVECTION[emitter_kind],
        provenance=f"iso_13790_split_loss_archetype:{emitter_kind}",
    )
