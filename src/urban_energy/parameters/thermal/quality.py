"""Data-quality handling for thermal parameter rows.

Missing/zero-area rows are rejected, quarantined or imputed under a declared
policy — NaN is never propagated and a missing load is never treated as 0.

Policies:
* ``reject``      — the row raises; the run aborts listing all bad rows.
* ``quarantine``  — the row is separated into ``rejected`` with a reason; the
  run proceeds on the remaining households.
* ``impute``      — missing fields are filled from a declared imputation
  profile (archetype values with explicit provenance flags).
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Mapping

from pydantic import Field

from ...contracts.base import ContractModel
from .mapping import MissingParameterError, household_params_from_row
from .models import HouseholdThermalParams


class MissingDataPolicy(str, Enum):
    REJECT = "reject"
    QUARANTINE = "quarantine"
    IMPUTE = "impute"


class RejectedRow(ContractModel):
    row_key: str
    reason: str


class QualityReport(ContractModel):
    policy: MissingDataPolicy
    accepted_ids: list[str] = Field(default_factory=list)
    rejected: list[RejectedRow] = Field(default_factory=list)
    imputed_ids: list[str] = Field(default_factory=list)
    flags_summary: dict[str, int] = Field(default_factory=dict)


def apply_quality_policy(
    rows: list[Mapping[str, Any]],
    *,
    policy: MissingDataPolicy = MissingDataPolicy.QUARANTINE,
    id_field: str = "household_id",
    imputation_profile: dict[str, Any] | None = None,
    map_kwargs: dict[str, Any] | None = None,
) -> tuple[dict[str, HouseholdThermalParams], QualityReport]:
    """Map raw rows to household params under a declared missing-data policy.

    ``imputation_profile`` may carry ``archetype_area_m2`` and
    ``legacy_compat`` which are forwarded to ``household_params_from_row``
    only when ``policy == IMPUTE``.
    """
    kwargs = dict(map_kwargs or {})
    profile = dict(imputation_profile or {})
    accepted: dict[str, HouseholdThermalParams] = {}
    rejected: list[RejectedRow] = []
    imputed: list[str] = []
    flag_counts: dict[str, int] = {}

    for i, row in enumerate(rows):
        key = str(row.get(id_field) or f"row{i}")
        try:
            if policy == MissingDataPolicy.IMPUTE:
                params = household_params_from_row(row, **profile, **kwargs)
            else:
                params = household_params_from_row(row, **kwargs)
        except MissingParameterError as exc:
            if policy == MissingDataPolicy.REJECT:
                raise
            rejected.append(RejectedRow(row_key=key, reason=str(exc)))
            continue
        except Exception as exc:  # defensive: never propagate NaN-style errors
            if policy == MissingDataPolicy.REJECT:
                raise
            rejected.append(RejectedRow(row_key=key, reason=f"unexpected:{exc}"))
            continue

        if params is None:
            continue
        accepted[params.household_id] = params
        if "area_imputed_archetype" in params.quality_flags or any(
            "legacy" in f for f in params.quality_flags
        ):
            imputed.append(params.household_id)
        for f in params.quality_flags:
            flag_counts[f] = flag_counts.get(f, 0) + 1

    report = QualityReport(
        policy=policy,
        accepted_ids=sorted(accepted),
        rejected=rejected,
        imputed_ids=sorted(imputed),
        flags_summary=flag_counts,
    )
    return accepted, report
