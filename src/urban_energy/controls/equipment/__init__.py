"""Equipment-mode implementations (M2).

Four modes share one external interface; selection is per household:

* ``ideal_room_tracking``        — heat required to reach the room target,
  clipped to [0, capacity]; unmet demand is kept, never negative;
* ``wcc_fixed_terminal``         — WCC supply + fixed terminal opening, no
  automatic room-temperature regulation and no hidden ideal control;
* ``wcc_proportional_terminal``  — WCC supply + continuous saturating
  proportional terminal (intermediate openings and saturation);
* ``wcc_hysteresis_terminal``    — WCC supply + two-state latched terminal
  (open/closed persisted in state/checkpoint).
"""
from .emitter import EmitterDemand, emitter_heat, emitter_return_temp_C
from .ideal import ideal_heating_demand_W
from .wcc_terminals import (
    TerminalEvaluation,
    fixed_terminal_opening,
    hysteresis_update,
    proportional_opening,
    wcc_terminal_evaluation,
)

__all__ = [
    "EmitterDemand",
    "emitter_heat",
    "emitter_return_temp_C",
    "ideal_heating_demand_W",
    "TerminalEvaluation",
    "fixed_terminal_opening",
    "hysteresis_update",
    "proportional_opening",
    "wcc_terminal_evaluation",
]
