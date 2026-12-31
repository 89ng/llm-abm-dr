"""One intersection of resident authority, actuators and protocol phase."""

from __future__ import annotations

from .enums import ActionType as A
from .observation import PersonObservation

PROTOCOL = frozenset({A.ACCEPT_DR, A.DECLINE_DR, A.WITHDRAW_DR})
DEVICE_UNITS = {
    A.REQUEST_LOCAL_SETPOINT: "degC",
    A.REQUEST_WCC_OFFSET: "K",
    A.REQUEST_TERMINAL_OPENING: "fraction",
}


def has_local_setpoint(permissions: set[A], capabilities: set[A], authority: bool) -> bool:
    return authority and A.REQUEST_LOCAL_SETPOINT in permissions & capabilities


def phase_actions(phase: str) -> frozenset[A]:
    if phase == "offered":
        return frozenset({A.ACCEPT_DR, A.DECLINE_DR})
    if phase == "accepted":
        return frozenset({A.WITHDRAW_DR})
    return frozenset()


def feasible_actions(person: PersonObservation, *, phase: str | None = None) -> frozenset[A]:
    """The session manager can supply the phase of a specifically bound event."""
    permissions = set(person.control_permissions)
    capabilities = set(person.control_capabilities)
    allowed = {A.HOLD}
    if not person.local_heating_authority:
        return frozenset(allowed)
    allowed.update(permissions & capabilities & DEVICE_UNITS.keys())
    event = person.dr_event
    if event is not None and not has_local_setpoint(
        permissions, capabilities, person.local_heating_authority
    ):
        return frozenset(allowed)
    if phase is None:
        if event is None:
            # Legacy observation producers advertised the protocol phase
            # directly as capabilities, without embedding a DRSpec.
            return frozenset(allowed | (permissions & capabilities & PROTOCOL))
        phase = event.status or "offered"
        permissions &= capabilities
    allowed.update(permissions & phase_actions(phase))
    return frozenset(allowed)
