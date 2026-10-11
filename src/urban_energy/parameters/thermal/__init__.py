"""Thermal parameter models, source mapping and data-quality policies.

See docs/handoff/04_THERMAL_CONTROLS.md "参数映射与不确定性" and
tasks/M2_THERMAL_PHYSICS.md. All parameters carry an explicit provenance;
legacy script constants (90 Wh/m2/K, 0.002 kW/m2/K, 30 m2/room, 150 m2 cap,
0.8/2 degC setback) are only reachable through ``legacy_compat=True``.
"""
from .models import (
    ActionPermissionSpec,
    BuildingThermalParams,
    CarrierComponent,
    EmitterParams,
    GainsConfig,
    HouseholdThermalParams,
    TerminalLatchRule,
    TerminalParams,
    ThermalParameterSet,
    TwoR2CParams,
    WccParams,
)
from .mapping import (
    LEGACY_COMPAT_DEFAULTS,
    household_params_from_row,
    params_from_scenario,
)
from .quality import (
    MissingDataPolicy,
    QualityReport,
    apply_quality_policy,
)

__all__ = [
    "ActionPermissionSpec",
    "BuildingThermalParams",
    "CarrierComponent",
    "EmitterParams",
    "GainsConfig",
    "HouseholdThermalParams",
    "TerminalLatchRule",
    "TerminalParams",
    "ThermalParameterSet",
    "TwoR2CParams",
    "WccParams",
    "LEGACY_COMPAT_DEFAULTS",
    "household_params_from_row",
    "params_from_scenario",
    "MissingDataPolicy",
    "QualityReport",
    "apply_quality_policy",
]
