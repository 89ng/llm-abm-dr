"""Common message envelope and constants for contract v0.1."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, field_validator

CONTRACT_VERSION = "0.1"

# Unit constants (SI canonical inside the framework)
J_PER_WH = 3600.0
J_PER_KWH = 3_600_000.0


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=False)


class Envelope(ContractModel):
    """Every message carries schema_version, run_id, tick_id, elapsed_s."""

    schema_version: str
    run_id: str
    tick_id: int
    elapsed_s: int

    @field_validator("schema_version")
    @classmethod
    def _check_version(cls, v: str) -> str:
        if v != CONTRACT_VERSION:
            raise ValueError(
                f"unsupported schema_version {v!r}; contract version is {CONTRACT_VERSION!r}"
            )
        return v


def envelope_fields(version: str = CONTRACT_VERSION) -> dict:
    """Convenience for constructing messages inside the framework."""
    return {"schema_version": version}
