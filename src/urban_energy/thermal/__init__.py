"""Shared thermal backend (M2): RC solver, gains, carriers, ThermalBackend."""
from .backend import ThermalBackend, WeatherSlice, initial_state_from_scenario
from .rc import RcStep, step_1r1c
from .state import BackendState, BuildingState, HouseholdState

__all__ = [
    "ThermalBackend",
    "JaxThermalBackend",
    "WeatherSlice",
    "initial_state_from_scenario",
    "RcStep",
    "step_1r1c",
    "BackendState",
    "BuildingState",
    "HouseholdState",
]


def __getattr__(name):
    # lazy import so the package works without jax installed
    if name == "JaxThermalBackend":
        from .jax_backend import JaxThermalBackend

        return JaxThermalBackend
    raise AttributeError(name)
