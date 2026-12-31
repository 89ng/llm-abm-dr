"""Compiled household behavior and non-HVAC electricity simulation."""

from .compiler import compile_population, load_bundle
from .events import WetJob
from .ledger import assemble_days, obligation_balance, to_regional_profile_pool
from .params import ApplianceParameters
from .traces import Traces


def __getattr__(name: str):
    """The CaaS replay wheel only needs the already frozen trajectories."""
    if name == "simulate":
        from .engine import simulate
        return simulate
    if name == "render_day":
        from .render import render_day
        return render_day
    raise AttributeError(name)

__all__ = [
    "ApplianceParameters",
    "Traces",
    "WetJob",
    "assemble_days",
    "compile_population",
    "load_bundle",
    "obligation_balance",
    "render_day",
    "simulate",
    "to_regional_profile_pool",
]
