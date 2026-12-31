"""Enumerations for the shared contract v0.1.

See docs/handoff/03_SHARED_CONTRACT.md and 04_THERMAL_CONTROLS.md.
"""
from __future__ import annotations

from enum import Enum


class ActionType(str, Enum):
    """Actions a resident policy may request. Optional actions only appear in
    capabilities when their physical effect and permission path are implemented."""

    HOLD = "hold"
    REQUEST_LOCAL_SETPOINT = "request_local_setpoint"
    ACCEPT_DR = "accept_dr"
    DECLINE_DR = "decline_dr"
    WITHDRAW_DR = "withdraw_dr"
    # optional
    REQUEST_TERMINAL_OPENING = "request_terminal_opening"
    REQUEST_WCC_OFFSET = "request_wcc_offset"
    CHANGE_CLOTHING = "change_clothing"
    OPEN_WINDOW = "open_window"
    DEFER_APPLIANCE = "defer_appliance"


class OutcomeStatus(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CLIPPED = "clipped"
    DEFERRED = "deferred"
    DUPLICATE = "duplicate"


class EquipmentMode(str, Enum):
    IDEAL_ROOM_TRACKING = "ideal_room_tracking"
    WCC_FIXED_TERMINAL = "wcc_fixed_terminal"
    WCC_PROPORTIONAL_TERMINAL = "wcc_proportional_terminal"
    WCC_HYSTERESIS_TERMINAL = "wcc_hysteresis_terminal"


class ThermalModel(str, Enum):
    RC_1R1C = "rc_1r1c"
    RC_2R2C = "rc_2r2c"


class CarrierKind(str, Enum):
    ELECTRICITY = "electricity"
    GAS = "gas"
    OIL = "oil"
    DISTRICT = "district"
    BIOMASS = "biomass"
    OTHER = "other"
    UNKNOWN = "unknown"


class OccupancySemantics(str, Enum):
    COUNT = "count"
    HOUSEHOLD_PRESENCE_BOOLEAN = "household_presence_boolean"


class ObservationMode(str, Enum):
    EXACT_TEMPERATURE = "exact_temperature"
    SENSATION_ONLY = "sensation_only"


class SourceKind(str, Enum):
    ARCHIVED_TRACE = "archived_trace"
    SYNTHETIC_FIXTURE = "synthetic_fixture"
    GENERATED_REALTIME = "generated_realtime"
    SCRIPTED = "scripted"


class PolicyKind(str, Enum):
    LLM = "llm"
    DECISION_ONLY = "decision_only"
    DECISION_REPLAY = "decision_replay"
    SURVEY_FEEDBACK_V0 = "survey_feedback_v0"
    SCRIPTED_FEEDBACK = "scripted_feedback"
    STOCHASTIC_GENERATOR = "stochastic_generator"
    MOCK = "mock"
    # coordinator-emitted DR companion controls (apply/restore). Not a
    # resident policy; used so traces attribute the control request to the
    # shared DR session layer rather than to any strategy (M6 DR repair).
    DR_SESSION = "dr_session"


class DecisionStatus(str, Enum):
    READY = "ready"
    DEFERRED = "deferred"
    CANCELLED = "cancelled"


class TransportMessageType(str, Enum):
    BEHAVIOR_FRAME = "behavior_frame"
    FRAME_END = "frame_end"
