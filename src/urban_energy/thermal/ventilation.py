"""Prescribed extra air exchange for closed-loop thermal simulations."""
from __future__ import annotations

import math
from bisect import bisect_right
from typing import Annotated

from pydantic import Field, model_validator

from ..contracts.base import ContractModel
from ..contracts.enums import ThermalModel
from ..parameters.thermal.models import ThermalParameterSet


_NOMINAL_CEILING_HEIGHT_M = 2.5
_AIR_HEAT_CAPACITY_WH_M3_K = 0.33
_PositiveAirChanges = Annotated[
    float, Field(strict=True, gt=0.0, allow_inf_nan=False)
]


class ExtraVentilationWindow(ContractModel):
    """A half-open elapsed-time interval with constant additional ACH."""

    start_s: int = Field(strict=True, ge=0)
    end_s: int = Field(strict=True, gt=0)
    extra_ach_by_household: dict[str, _PositiveAirChanges]


class ExtraVentilationSchedule(ContractModel):
    """The exogenous schedule in ``closed_loop.extra_ventilation``."""

    windows: list[ExtraVentilationWindow]

    @model_validator(mode="after")
    def _validate_windows(self) -> ExtraVentilationSchedule:
        previous_end = 0
        for window in self.windows:
            if window.end_s <= window.start_s:
                raise ValueError("extra ventilation window requires start_s < end_s")
            if window.start_s < previous_end:
                raise ValueError("extra ventilation windows must be sorted and disjoint")
            previous_end = window.end_s
        return self

    def validate_clock(self, decision_check_s: int, horizon_s: int) -> None:
        for window in self.windows:
            if window.end_s > horizon_s:
                raise ValueError("extra ventilation window extends beyond scenario.horizon_s")
            if window.start_s % decision_check_s or (
                window.end_s != horizon_s and window.end_s % decision_check_s
            ):
                raise ValueError(
                    "extra ventilation window edges must align with "
                    "scenario.decision_check_s or end at scenario.horizon_s"
                )


class VentilationParameters:
    """Interval-specific thermal parameters sharing the unchanged baseline."""

    def __init__(self, baseline: ThermalParameterSet, schedule: ExtraVentilationSchedule):
        self._baseline = baseline
        self._starts: list[int] = []
        self._ends: list[int] = []
        self._parameters: list[ThermalParameterSet] = []
        for window in schedule.windows:
            if window.extra_ach_by_household:
                self._starts.append(window.start_s)
                self._ends.append(window.end_s)
                self._parameters.append(
                    self._with_extra_ventilation(window.extra_ach_by_household)
                )

    @property
    def boundaries(self) -> set[int]:
        return set(self._starts) | set(self._ends)

    def for_interval(self, elapsed_s: int, dt_s: int) -> ThermalParameterSet:
        index = bisect_right(self._starts, elapsed_s)
        end_s = elapsed_s + dt_s
        if index and elapsed_s < self._ends[index - 1]:
            if end_s <= self._ends[index - 1]:
                return self._parameters[index - 1]
        elif index == len(self._starts) or end_s <= self._starts[index]:
            return self._baseline
        raise ValueError("thermal integration interval crosses an extra ventilation boundary")

    def _with_extra_ventilation(self, extra_ach: dict[str, float]) -> ThermalParameterSet:
        households = dict(self._baseline.households)
        for hid, ach in extra_ach.items():
            if hid not in households:
                raise ValueError(f"extra ventilation: unknown household {hid!r}")
            hp = households[hid]
            if hp.area_m2 is None or not math.isfinite(hp.area_m2):
                raise ValueError(f"extra ventilation: {hid!r} needs a finite thermal area_m2")
            volume_m3 = _NOMINAL_CEILING_HEIGHT_M * hp.area_m2
            delta_H_W_K = _AIR_HEAT_CAPACITY_WH_M3_K * volume_m3 * ach
            if self._baseline.thermal_model == ThermalModel.RC_2R2C:
                r2 = hp.r2c2
                assert r2 is not None
                h_out_W_K = r2.h_out_W_K + delta_H_W_K
                if not math.isfinite(h_out_W_K):
                    raise ValueError(f"extra ventilation: {hid!r} needs finite effective h_out_W_K")
                update = {"r2c2": r2.model_copy(update={"h_out_W_K": h_out_W_K})}
            else:
                ua_W_K = hp.ua_W_K + delta_H_W_K
                if not math.isfinite(ua_W_K):
                    raise ValueError(f"extra ventilation: {hid!r} needs finite effective ua_W_K")
                update = {"ua_W_K": ua_W_K}
            households[hid] = hp.model_copy(update=update)
        return self._baseline.model_copy(update={"households": households})
