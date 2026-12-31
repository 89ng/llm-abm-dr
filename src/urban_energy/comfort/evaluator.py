"""ComfortEvaluator: sole integrator of discomfort exposure.

Per completed physics segment and per person the evaluator updates:

* current cold/hot deviation (K) at segment end;
* continuous out-of-band duration while occupied
  (``continuous_discomfort_s``);
* occupied cold / hot / total degree-hours;
* occupied uncomfortable duration (``uncomfortable_occupied_s``).

Rules (docs/handoff/04, 09):
* the comfort reference is a fixed per-person band; it never moves with DR
  targets or equipment setpoints;
* sleeping persons count as occupied (sleep != absent);
* integration uses the exact in-band/out-of-band sub-times of the segment's
  temperature path, approximating T(t) linearly between segment start/end;
* DR accept/withdraw and unexecuted-action history is recorded in the
  evaluator's own state (outside the contract ComfortState fields).
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field

from ..contracts import protocols as _protocols
from ..contracts.base import ContractModel
from ..contracts.observation import ComfortState


class PersonComfortProfile(ContractModel):
    """Fixed per-person comfort reference + provenance."""

    person_id: str
    household_id: str
    low_C: float
    high_C: float
    source: str | None = None


class ComfortSegment(ContractModel):
    """One completed physics segment for comfort integration."""

    household_id: str
    dt_s: float = Field(gt=0)
    t_start_C: float
    t_end_C: float
    t_mass_start_C: float | None = None
    t_mass_end_C: float | None = None
    # Local seconds since midnight. Unclocked segments are already windowed.
    local_start_s: float | None = None
    # person_id -> present during the segment. Persons absent from the map
    # fall back to ``household_occupied`` then to the evaluator's
    # unknown-presence policy.
    persons_present: dict[str, bool] = Field(default_factory=dict)
    household_occupied: bool | None = None


def _band_times(
    t0: float, t1: float, low: float, high: float, dt: float
) -> tuple[float, float, float, float, float]:
    """Return (in_band_s, cold_s, hot_s, cold_deg_s, hot_deg_s)."""
    k = (t1 - t0) / dt

    # breakpoints where the linear path crosses band bounds
    ts = [0.0, dt]
    if k != 0.0:
        for bound in (low, high):
            tc = (bound - t0) / k
            if 0.0 < tc < dt:
                ts.append(tc)
    ts.sort()

    in_s = cold_s = hot_s = cold_deg = hot_deg = 0.0
    for a, b in zip(ts, ts[1:]):
        ta = t0 + k * a
        tb = t0 + k * b
        seg = b - a
        ca = max(0.0, low - ta)
        cb = max(0.0, low - tb)
        ha = max(0.0, ta - high)
        hb = max(0.0, tb - high)
        cold_deg += (ca + cb) / 2.0 * seg
        hot_deg += (ha + hb) / 2.0 * seg
        mid = t0 + k * (a + b) / 2.0
        if low <= mid <= high:
            in_s += seg
        elif mid < low:
            cold_s += seg
        else:
            hot_s += seg
    return in_s, cold_s, hot_s, cold_deg, hot_deg


def _trailing_out_s(
    t0: float, t1: float, low: float, high: float, dt: float
) -> float:
    """Out-of-band time measured backward from the segment end (linear path).

    0.0 when T_end is in band; dt when the whole segment stayed out of band.
    """
    if low <= t1 <= high:
        return 0.0
    k = (t1 - t0) / dt
    crossings = [0.0]
    if k != 0.0:
        for bound in (low, high):
            tc = (bound - t0) / k
            if 0.0 < tc < dt:
                crossings.append(tc)
    return dt - max(crossings)


def positive_degree_hours(a: float, b: float, dt_s: float) -> float:
    """Exact integral of the positive part of an affine excess, including a zero crossing."""
    if min(a, b) < 0 < max(a, b):
        return max(a, b) ** 2 / abs(a - b) * dt_s / 7200
    return (max(a, 0.0) + max(b, 0.0)) * dt_s / 7200


class NormativeExposure(ContractModel):
    """Cumulative occupied evening degree-hours, independent of personal preferences."""

    c19_Kh: float = 0.0
    c20_Kh: float = 0.0
    operative_c19_Kh: float | None = None
    operative_c20_Kh: float | None = None

    def add(self, seg: ComfortSegment, occupied: bool) -> None:
        if (seg.t_mass_start_C is not None and seg.t_mass_end_C is not None
                and self.operative_c19_Kh is None):
            self.operative_c19_Kh = self.operative_c20_Kh = 0.0
        if not occupied:
            return
        start = seg.local_start_s
        if start is None:
            self._integrate(seg, 0.0, seg.dt_s)
            return
        # Clip first, interpolating the two temperatures at both window edges.
        day = start // 86400 * 86400
        while day < start + seg.dt_s:
            left = max(0.0, day + 17 * 3600 - start)
            right = min(seg.dt_s, day + 23 * 3600 - start)
            if right > left:
                self._integrate(seg, left, right)
            day += 86400

    def _integrate(self, seg: ComfortSegment, left: float, right: float) -> None:
        def exposure(a: float, b: float, threshold: float) -> float:
            slope = (b - a) / seg.dt_s
            return positive_degree_hours(threshold - a - slope * left,
                                         threshold - a - slope * right, right - left)

        self.c19_Kh += exposure(seg.t_start_C, seg.t_end_C, 19)
        self.c20_Kh += exposure(seg.t_start_C, seg.t_end_C, 20)
        if seg.t_mass_start_C is not None and seg.t_mass_end_C is not None:
            a = (seg.t_start_C + seg.t_mass_start_C) / 2
            b = (seg.t_end_C + seg.t_mass_end_C) / 2
            self.operative_c19_Kh = (self.operative_c19_Kh or 0) + exposure(a, b, 19)
            self.operative_c20_Kh = (self.operative_c20_Kh or 0) + exposure(a, b, 20)


class _PersonInternal(ContractModel):
    """Evaluator-private accumulators per person (float, exact)."""

    continuous_discomfort_s: float = 0.0
    polarity: Literal["cold", "hot"] | None = None
    normative: NormativeExposure = Field(default_factory=NormativeExposure)
    uncomfortable_occupied_s: float = 0.0
    action_history: list[dict] = Field(default_factory=list)


class ComfortEvaluator(_protocols.ComfortEvaluator):
    """Implements contracts.ComfortEvaluator (advance/snapshot/restore)."""

    def __init__(self, *, unknown_presence_occupied: bool = True) -> None:
        # when a person's presence is unknown for a segment, default to
        # occupied=True is the conservative choice for exposure accounting;
        # configurable and recorded.
        self._unknown_presence_occupied = unknown_presence_occupied
        self._profiles: dict[str, PersonComfortProfile] = {}
        self._internal: dict[str, _PersonInternal] = {}

    # -- protocol ---------------------------------------------------------

    def reset(self, profiles: Any, initial_state: Any = None) -> None:
        profs: list[Any] = []
        if isinstance(profiles, Mapping):
            profs = profiles.get("persons") or profiles.get("profiles") or []
        elif profiles is not None:
            profs = list(profiles)
        self._profiles = {}
        for p in profs:
            prof = (
                p
                if isinstance(p, PersonComfortProfile)
                else PersonComfortProfile(
                    person_id=p.person_id,
                    household_id=p.household_id,
                    low_C=(
                        p.comfort_low_C
                        if getattr(p, "comfort_low_C", None) is not None
                        else getattr(p, "low_C")
                    ),
                    high_C=(
                        p.comfort_high_C
                        if getattr(p, "comfort_high_C", None) is not None
                        else getattr(p, "high_C")
                    ),
                    source=getattr(p, "trait_source", None)
                    or getattr(p, "source", None),
                )
            )
            self._profiles[prof.person_id] = prof
        self._internal = {
            pid: _PersonInternal() for pid in self._profiles
        }
        if initial_state:
            self.restore(initial_state)

    def advance(
        self,
        comfort_state: Any,
        completed_physics_segments: Any,
        profiles: Any = None,
    ) -> dict[str, ComfortState]:
        """Integrate discomfort exposure over completed segments.

        ``comfort_state``: {person_id: ComfortState|dict} (may be empty to
        start). Returns the updated mapping; does not mutate inputs.
        """
        if profiles is not None:
            self._ingest_profiles(profiles)
        out: dict[str, ComfortState] = {}
        for pid, prof in self._profiles.items():
            cur = (comfort_state or {}).get(pid)
            out[pid] = (
                cur
                if isinstance(cur, ComfortState)
                else ComfortState.model_validate(cur or {})
            ).model_copy()

        by_household: dict[str, list[PersonComfortProfile]] = {}
        for prof in self._profiles.values():
            by_household.setdefault(prof.household_id, []).append(prof)
        segments = list(completed_physics_segments or [])
        for seg_raw in segments:
            seg = (
                seg_raw
                if isinstance(seg_raw, ComfortSegment)
                else ComfortSegment.model_validate(dict(seg_raw))
            )
            for prof in by_household.get(seg.household_id, []):
                pid = prof.person_id
                occupied = seg.persons_present.get(pid)
                if occupied is None:
                    occupied = seg.household_occupied
                if occupied is None:
                    occupied = self._unknown_presence_occupied

                in_s, cold_s, hot_s, cold_deg, hot_deg = _band_times(
                    seg.t_start_C, seg.t_end_C, prof.low_C, prof.high_C, seg.dt_s
                )
                cs = out[pid]
                internal = self._internal[pid]
                internal.normative.add(seg, occupied)
                if occupied:
                    cs.occupied_cold_degree_hours = (
                        cs.occupied_cold_degree_hours or 0.0
                    ) + cold_deg / 3600.0
                    cs.occupied_hot_degree_hours = (
                        cs.occupied_hot_degree_hours or 0.0
                    ) + hot_deg / 3600.0
                    cs.occupied_degree_hours = (
                        cs.occupied_cold_degree_hours
                        + cs.occupied_hot_degree_hours
                    )
                    out_s = cold_s + hot_s
                    internal.uncomfortable_occupied_s += out_s
                    cs.uncomfortable_occupied_s = int(
                        round(internal.uncomfortable_occupied_s)
                    )
                    trailing = _trailing_out_s(
                        seg.t_start_C, seg.t_end_C,
                        prof.low_C, prof.high_C, seg.dt_s,
                    )
                    polarity: Literal["cold", "hot"] | None = ("cold" if seg.t_end_C < prof.low_C else
                                "hot" if seg.t_end_C > prof.high_C else None)
                    continues = (
                        polarity == internal.polarity and
                        ((polarity == "cold" and seg.t_start_C < prof.low_C)
                         or (polarity == "hot" and seg.t_start_C > prof.high_C))
                    )
                    internal.continuous_discomfort_s = (
                        internal.continuous_discomfort_s + trailing if continues else trailing
                    )
                    internal.polarity = polarity
                else:
                    internal.continuous_discomfort_s = 0.0
                    internal.polarity = None
                cs.continuous_discomfort_s = round(internal.continuous_discomfort_s)
                # current deviations are reported regardless of presence
                cs.cold_excess_K = max(0.0, prof.low_C - seg.t_end_C)
                cs.hot_excess_K = max(0.0, seg.t_end_C - prof.high_C)
        return out

    def record_action_event(
        self, person_id: str, event: dict[str, Any]
    ) -> None:
        """Record DR accept/withdraw/unexecuted-action history."""
        if person_id in self._internal:
            self._internal[person_id].action_history.append(dict(event))

    def snapshot(self) -> dict:
        return {
            "profiles": {
                pid: p.model_dump() for pid, p in self._profiles.items()
            },
            "internal": {
                pid: i.model_dump() for pid, i in self._internal.items()
            },
            "unknown_presence_occupied": self._unknown_presence_occupied,
        }

    def restore(self, state: dict) -> None:
        for pid, p in (state.get("profiles") or {}).items():
            self._profiles[pid] = PersonComfortProfile.model_validate(p)
        for pid, i in (state.get("internal") or {}).items():
            self._internal[pid] = _PersonInternal.model_validate(i)
        if "unknown_presence_occupied" in state:
            self._unknown_presence_occupied = bool(
                state["unknown_presence_occupied"]
            )

    @property
    def profiles(self) -> dict[str, PersonComfortProfile]:
        return dict(self._profiles)

    def normative_exposure(self, person_id: str) -> NormativeExposure:
        return self._internal[person_id].normative.model_copy()

    def continuous_discomfort_s(self, person_id: str) -> float:
        return self._internal[person_id].continuous_discomfort_s

    def _ingest_profiles(self, profiles: Any) -> None:
        profs = profiles if isinstance(profiles, list) else [profiles]
        for p in profs:
            prof = (
                p
                if isinstance(p, PersonComfortProfile)
                else PersonComfortProfile.model_validate(dict(p))
            )
            self._profiles[prof.person_id] = prof
            self._internal.setdefault(prof.person_id, _PersonInternal())
