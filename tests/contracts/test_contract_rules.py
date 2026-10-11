"""Contract rule tests: occupancy semantics, observation modes, versioning."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from urban_energy.contracts import (
    CONTRACT_VERSION,
    BehaviorFrame,
    ComfortReference,
    ComfortState,
    HouseholdBehavior,
    ObservationBatch,
    PersonObservation,
    SourceKind,
)


def _env() -> dict:
    return {
        "schema_version": CONTRACT_VERSION,
        "run_id": "t",
        "tick_id": 0,
        "elapsed_s": 0,
    }


def test_wrong_schema_version_rejected() -> None:
    bad = _env() | {"schema_version": "9.9", "dt_s": 300,
                    "source_kind": "synthetic_fixture", "households": []}
    with pytest.raises(ValidationError):
        BehaviorFrame.model_validate(bad)


def test_boolean_occupancy_requires_semantics_flag() -> None:
    base = {"household_id": "h1"}
    with pytest.raises(ValidationError):
        HouseholdBehavior.model_validate(base)
    ok = HouseholdBehavior.model_validate(
        base
        | {
            "household_occupied": True,
            "household_sleeping": False,
            "occupancy_semantics": "household_presence_boolean",
        }
    )
    assert ok.occupants_present is None


def test_dual_power_channels_need_authoritative_flag() -> None:
    with pytest.raises(ValidationError):
        HouseholdBehavior.model_validate(
            {
                "household_id": "h1",
                "occupants_present": 2,
                "non_hvac_electric_power_W": 100.0,
                "appliance_states": {"tv": 100.0},
            }
        )


def test_sensation_only_blocks_exact_temperature() -> None:
    person = {
        "person_id": "p1",
        "household_id": "h1",
        "observation_mode": "sensation_only",
        "indoor_temperature_C": 18.0,  # must not leak through sensation_only
        "sensation": "cold",
        "comfort_reference": {"low_C": 19.0, "high_C": 22.0, "source": "t"},
        "comfort_state": {},
    }
    with pytest.raises(ValidationError):
        PersonObservation.model_validate(person)


def test_exact_temperature_mode_requires_temperature() -> None:
    person = {
        "person_id": "p1",
        "household_id": "h1",
        "observation_mode": "exact_temperature",
        "comfort_reference": {"low_C": 19.0, "high_C": 22.0, "source": "t"},
        "comfort_state": {},
    }
    with pytest.raises(ValidationError):
        PersonObservation.model_validate(person)


def test_sleeping_count_cannot_exceed_present() -> None:
    with pytest.raises(ValidationError):
        HouseholdBehavior.model_validate(
            {"household_id": "h1", "occupants_present": 1, "occupants_sleeping": 2}
        )


def test_frame_roundtrip_jsonl() -> None:
    frame = BehaviorFrame(
        **_env(),
        dt_s=300,
        source_kind=SourceKind.SYNTHETIC_FIXTURE,
        households=[
            HouseholdBehavior(
                household_id="h1",
                occupants_present=1,
                non_hvac_electric_power_W=50.0,
            )
        ],
    )
    restored = BehaviorFrame.model_validate_json(frame.model_dump_json())
    assert restored == frame
