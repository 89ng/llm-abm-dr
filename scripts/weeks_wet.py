"""Resident-operated whole-cycle wet-appliance scheduling for the paired week study."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib

import numpy as np


SLOT_MINUTES = 15
WATT_TO_KWH = 1 / 4000
WET_GAIN_FRACTION = 0.5
EPS = 1e-9


@dataclass(frozen=True)
class Cycle:
    id: str
    appliance: str
    channel: int
    start: int
    end: int
    meter: str
    incomplete: bool


@dataclass(frozen=True)
class Move:
    day: str
    service_day: str
    window: str
    cycles: tuple[Cycle, ...]
    delay_slots: int
    delta_kwh: np.ndarray
    willingness: float

    @property
    def gid(self):
        return self.cycles[0].id


def as_bool(value):
    return value is True or str(value).lower() in {"true", "yes", "1"}


def uniform(*parts):
    key = "|".join(map(str, parts)).encode()
    return int.from_bytes(hashlib.sha256(key).digest()[:8], "big") / 2**64


class WetSchedule:
    """Maintain the immutable baseline and one committed schedule on a civil grid."""

    def __init__(self, timestamps, values, wet_w, cycles, fixed_laundry, probabilities,
                 deadlines, pv_kwh, master_key, allow_washer_advance=True, solar_service_days=()):
        self.timestamps = tuple(t.isoformat() if hasattr(t, "isoformat") else str(t) for t in timestamps)
        self.index = {t[:16]: i for i, t in enumerate(self.timestamps)}
        self.civil_days = tuple(dict.fromkeys(t[:10] for t in self.timestamps))
        self.solar_service_days = frozenset(solar_service_days)
        self.values = np.asarray(values, dtype=float).copy()
        self.base_wet = np.asarray(wet_w, dtype=float).copy()
        self.wet = self.base_wet.copy()
        self.pv = np.asarray(pv_kwh, dtype=float)
        n = len(self.timestamps)
        if self.values.shape != (n, 6) or self.wet.shape != (n, 5) or self.pv.shape != (n,):
            raise ValueError("Expected aligned quarter-hour replay, wet profiles and PV.")
        self.awake = (self.values[:, 4] == 1) & (self.values[:, 5] == 0)
        self.closed = set()
        self.ledger = []
        self.offers = []
        self.master_key = master_key
        self.fixed_laundry = as_bool(fixed_laundry)
        self.probabilities = probabilities
        self.overall = float(probabilities["overall_participation_probability"])
        self.deadlines = {name: min(96, int(minutes) // SLOT_MINUTES) for name, minutes in deadlines.items()}
        self.allow_washer_advance = allow_washer_advance
        rows = list(cycles)
        self.cycles = sorted((Cycle(str(r.get("cycle_id", r.get("id"))), r["appliance"],
                                    int(r["channel"]), int(r["start"]), int(r["end"]), r["meter"],
                                    as_bool(r.get("touches_day_boundary", False))
                                    and not as_bool(r.get("cross_midnight_tail_restored", False)))
                              for r in rows), key=lambda cycle: (cycle.start, cycle.channel))
        self.cycle_by_id = {cycle.id: cycle for cycle in self.cycles}
        self.links = self._link_laundry(rows)
        self.parents = {dryer.id: washer_id for washer_id, dryer in self.links.items()}

    def _link_laundry(self, rows):
        if rows and "predecessor_cycle_id" in rows[0]:
            links = {}
            for row in rows:
                predecessor = str(row["predecessor_cycle_id"])
                predecessor = predecessor.removesuffix(".0")
                if predecessor in {"", "None", "nan", "<NA>"}:
                    continue
                washer = self.cycle_by_id[predecessor]
                dryer = self.cycle_by_id[str(row.get("cycle_id", row.get("id")))]
                if (washer.appliance.removeprefix("shared_") != "washer"
                        or dryer.appliance.removeprefix("shared_") != "dryer"
                        or washer.meter != dryer.meter or washer.end > dryer.start
                        or predecessor in links):
                    raise ValueError("Invalid fitted washer–dryer link.")
                links[predecessor] = dryer
            return links
        # The fitted replay generates a downstream dryer within the washer's civil day.
        links = {}
        washers = [c for c in self.cycles if c.appliance == "washer" and c.meter == "household"]
        dryers = [c for c in self.cycles if c.appliance == "dryer" and c.meter == "household"]
        for i, washer in enumerate(washers):
            next_start = washers[i + 1].start if i + 1 < len(washers) else len(self.timestamps)
            dryer = next((c for c in dryers if washer.end <= c.start < next_start
                          and self.timestamps[washer.start][:10] == self.timestamps[c.start][:10]), None)
            if dryer is not None:
                links[washer.id] = dryer
        return links

    def _window(self, day, window):
        first, stop = (10, 15) if window == "solar" else (17, 22)
        return self.index[f"{day}T{first:02}:00"], self.index[f"{day}T{stop:02}:00"]

    def _can_place(self, group, delay):
        if any(c.id in self.closed for c in group):
            return False
        for cycle in group:
            start, end = cycle.start + delay, cycle.end + delay
            if not 0 <= start < end <= len(self.timestamps) or not self.awake[start]:
                return False
            existing = self.wet[:, cycle.channel]
            if (np.any(existing[start:min(end, cycle.start)] > EPS)
                    or np.any(existing[max(start, cycle.end):end] > EPS)):
                return False
        return True

    def can_apply(self, move):
        return self._can_place(move.cycles, move.delay_slots)

    def _response(self, group, delay):
        magnitude = abs(delay)
        response = 1.0
        for cycle in group:
            name = cycle.appliance
            prefix = f"{name}_delay_"
            # Recorded survey tolerances have already become hard start limits;
            # missing tolerances use the fitted 1h/4h/1-day probability classes.
            support = self.probabilities[prefix + "one_day_probability"]
            if magnitude <= 16:
                support += self.probabilities[prefix + "few_hours_probability"]
            if magnitude <= 4:
                support += self.probabilities[prefix + "less_1h_probability"]
            response *= self.probabilities[f"{name}_operation_shift_probability"] * np.clip(support, 0, 1)
        return float(response)

    def _move(self, day, service_day, window, group, delay):
        delta = np.zeros(len(self.timestamps))
        for cycle in group:
            src = slice(cycle.start, cycle.end)
            dst = slice(cycle.start + delay, cycle.end + delay)
            shape = self.base_wet[src, cycle.channel] * WATT_TO_KWH
            delta[src] -= shape
            delta[dst] += shape
        return Move(day, service_day, window, group, delay, delta, self._response(group, delay))

    def _static_status(self, group):
        if any(c.meter != "household" for c in group):
            return "shared_reservation_locked"
        if self.fixed_laundry and any(c.appliance != "dishwasher" for c in group):
            return "fixed_laundry_locked"
        if any(c.incomplete for c in group):
            return "unresolved_baseline_cycle_boundary"
        if any(c.id in self.closed for c in group):
            return "previously_committed"
        return ""

    def _limits(self, group):
        first = group[0]
        latest = min(self.deadlines[c.appliance] for c in group)
        early = min(12, latest) if first.appliance == "washer" and self.allow_washer_advance else 0
        return early, latest

    @staticmethod
    def _self_use_change(expectation, pv, delta):
        return float((np.minimum(expectation + delta, pv) - np.minimum(expectation, pv)).sum())

    def _catalog(self, day, window, expected_meter_kwh):
        first, stop = self._window(day, window)
        expected = np.asarray(expected_meter_kwh, dtype=float)
        day_start = self.index[f"{day}T00:00"]
        existing_export = np.maximum(self.pv - expected, 0)
        date_index = self.civil_days.index(day)
        next_dates = self.civil_days[date_index + 1:date_index + 2]
        solar_windows = [(day, first, stop)]
        if window == "solar" and next_dates and next_dates[0] in self.solar_service_days:
            solar_windows.append((next_dates[0], *self._window(next_dates[0], "solar")))
        for cycle in self.cycles:
            if window == "evening":
                if cycle.start < first < cycle.end and cycle.id not in self.closed:
                    yield (cycle,), (), "already_running_when_evening_starts"
                    continue
                if not first <= cycle.start < stop:
                    continue
                parent = self.parents.get(cycle.id)
                if parent is not None and first <= self.cycle_by_id[parent].start < stop:
                    continue
            elif cycle.start < day_start or self.timestamps[cycle.start][:10] != day:
                continue
            # A dishwasher is ready after its modeled meal. A separate dryer
            # can wait after its baseline transfer, but cannot advance.
            group = (cycle, self.links[cycle.id]) if cycle.id in self.links else (cycle,)
            status = self._static_status(group)
            if status:
                yield group, (), status
                continue
            early, latest = self._limits(group)
            destinations = [(day, first, stop, range(stop - cycle.start, latest + 1))]
            if window == "solar":
                destinations = [(date, a, b, range(max(a - cycle.start, -early),
                                                    min(b - 1 - cycle.start, latest) + 1))
                                for date, a, b in solar_windows]
            feasible = []
            physical = 0
            for service_day, a, b, bounds in destinations:
                for delay in bounds:
                    if delay == 0 or not self._can_place(group, delay):
                        continue
                    physical += 1
                    move = self._move(day, service_day, window, group, delay)
                    if window == "solar":
                        # The destination may draw partly from the grid. It must use
                        # existing export during its service window and increase net
                        # self-use after accounting for losses at the original time.
                        additions = np.maximum(move.delta_kwh[a:b], 0)
                        if (np.minimum(additions, existing_export[a:b]).sum() <= EPS
                                or self._self_use_change(expected, self.pv, move.delta_kwh) <= EPS):
                            continue
                    feasible.append(move)
            if window == "solar":
                feasible.sort(key=lambda m: (-round(self._self_use_change(expected, self.pv, m.delta_kwh), 10),
                                             abs(m.delay_slots), m.delay_slots))
            status = "feasible" if feasible else ("insufficient_incremental_export" if physical else "no_resident_slot")
            yield group, feasible, status

    def _offer(self, day, window, group, options, status, purpose):
        gid = group[0].id
        invitation = uniform(self.master_key, day, "wet-invitation")
        response = uniform(self.master_key, gid, "wet-cycle-response")
        move = options[0] if len(options) else None
        return {"day": day, "window": window, "group_id": gid, "purpose": purpose,
                "cycle_ids": [c.id for c in group], "physical_status": status,
                "candidate_count": len(options), "overall_probability": self.overall,
                "overall_draw": invitation, "cycle_draw": response,
                "candidate_service_day": None if move is None else move.service_day,
                "candidate_delay_minutes": None if move is None else move.delay_slots * SLOT_MINUTES,
                "candidate_willingness": None if move is None else move.willingness}

    def _voluntary(self, day, window, expected_meter_kwh):
        expected = np.asarray(expected_meter_kwh, dtype=float).copy()
        moves = []
        for group, options, status in self._catalog(day, window, expected):
            row = self._offer(day, window, group, options, status, "voluntary")
            outcome = status
            if len(options):
                move = options[0]
                if row["overall_draw"] >= self.overall:
                    outcome = "household_declined"
                elif row["cycle_draw"] >= move.willingness:
                    outcome = "appliance_declined"
                else:
                    self.apply(move, "voluntary", expected)
                    expected += move.delta_kwh
                    moves.append(move)
                    outcome = "shifted"
            self.offers.append({**row, "outcome": outcome})
        return moves

    def voluntary_solar(self, day, expected_meter_kwh):
        return self._voluntary(day, "solar", expected_meter_kwh)

    def conditional_solar(self, day, expected_meter_kwh):
        """Choose the largest supported net self-use increment and refresh the menu."""
        expected = np.asarray(expected_meter_kwh, dtype=float).copy()
        moves = []
        committed = set()
        while True:
            entries = list(self._catalog(day, "solar", expected))
            supported = [m for _, options, _ in entries for m in options
                         if self.overall > 0 and m.willingness > 0]
            if not supported:
                break
            move = min(supported, key=lambda m: (
                -round(self._self_use_change(expected, self.pv, m.delta_kwh), 10),
                abs(m.delay_slots), m.delay_slots, m.gid))
            group, options, status = next(entry for entry in entries if entry[0][0].id == move.gid)
            row = self._offer(day, "solar", group, [move], status, "conditional_target")
            self.offers.append({**row, "candidate_count": len(options), "outcome": "shifted"})
            self.apply(move, "conditional_target", expected)
            expected += move.delta_kwh
            committed.add(move.gid)
            moves.append(move)
        for group, options, status in entries:
            if group[0].id not in committed:
                row = self._offer(day, "solar", group, options, status, "conditional_target")
                self.offers.append({**row, "outcome": "stated_or_fitted_no_support" if options else status})
        return moves

    def voluntary_evening(self, day, expected_meter_kwh):
        return self._voluntary(day, "evening", expected_meter_kwh)

    def voluntary(self, day, regime, expected_meter_kwh):
        expected = np.asarray(expected_meter_kwh, dtype=float).copy()
        moves = []
        if regime in ("solar", "joint"):
            moves = self.voluntary_solar(day, expected)
            for move in moves:
                expected += move.delta_kwh
        if regime in ("evening", "joint"):
            moves.extend(self.voluntary_evening(day, expected))
        return moves

    def target_options(self, day, expected_meter_kwh):
        options = []
        for group, candidates, status in self._catalog(day, "evening", expected_meter_kwh):
            allowed = [m for m in candidates if self.overall > 0 and m.willingness > 0]
            row = self._offer(day, "evening", group, candidates, status, "conditional_target")
            self.offers.append({**row, "supported_count": len(allowed), "outcome": (
                "conditionally_supported" if allowed else "stated_or_fitted_no_support" if candidates else status)})
            options.extend(allowed)
        return options

    def _stamp(self, index):
        if 0 <= index < len(self.timestamps):
            return self.timestamps[index]
        from datetime import datetime, timedelta

        start = datetime.fromisoformat(self.timestamps[0])
        return (start + timedelta(minutes=index * SLOT_MINUTES)).isoformat()

    def apply(self, move, purpose, expected_meter_kwh):
        if not self.can_apply(move):
            raise ValueError("This wet-appliance action no longer fits the committed schedule.")
        delay = move.delay_slots
        expected = np.asarray(expected_meter_kwh, dtype=float)
        first, stop = self._window(move.day, "evening")
        self_use_change = self._self_use_change(expected, self.pv, move.delta_kwh)
        for cycle in move.cycles:
            src = slice(cycle.start, cycle.end)
            dst = slice(cycle.start + delay, cycle.end + delay)
            shape = self.base_wet[src, cycle.channel]
            self.wet[src, cycle.channel] -= shape
            self.wet[dst, cycle.channel] += shape
            self.closed.add(cycle.id)
            parent_id = self.parents.get(cycle.id)
            if parent_id is not None:
                self.closed.add(parent_id)
        delta_w = move.delta_kwh / WATT_TO_KWH
        self.values[:, 0] += delta_w
        self.values[:, 2] += WET_GAIN_FRACTION * delta_w
        early, _ = self._limits(move.cycles)
        cycles = []
        for cycle in move.cycles:
            ready = move.cycles[0].start - early + (cycle.start - move.cycles[0].start)
            earliest_basis = "modeled_baseline_start"
            transfer_gap = None
            if cycle.appliance == "washer" and early:
                earliest_basis = "private_wash_ready_up_to_three_hours_early"
            if cycle.appliance == "dryer" and cycle.id in self.parents:
                washer = self.cycle_by_id[self.parents[cycle.id]]
                transfer_gap = (cycle.start - washer.end) * SLOT_MINUTES
                earliest_basis = "washer_completion_plus_original_transfer_gap"
                if washer in move.cycles:
                    ready = cycle.start + delay
            cycles.append({
                "cycle_id": cycle.id, "appliance": cycle.appliance, "meter": cycle.meter,
                "baseline_start": self._stamp(cycle.start), "baseline_end": self._stamp(cycle.end),
                "shifted_start": self._stamp(cycle.start + delay), "shifted_end": self._stamp(cycle.end + delay),
                "earliest_start": self._stamp(ready),
                "earliest_start_basis": earliest_basis, "transfer_gap_minutes": transfer_gap,
                "latest_start": self._stamp(cycle.start + self.deadlines[cycle.appliance]),
                "latest_completion": self._stamp(cycle.end + self.deadlines[cycle.appliance]),
                "kwh": float((self.base_wet[cycle.start:cycle.end, cycle.channel] * WATT_TO_KWH).sum()),
            })
        evening_change = float(move.delta_kwh[first:stop].sum())
        evening_import_change = float((np.maximum(expected + move.delta_kwh - self.pv, 0)
                                       - np.maximum(expected - self.pv, 0))[first:stop].sum())
        added = np.maximum(move.delta_kwh, 0)
        solar_first, solar_stop = self._window(move.service_day, "solar")
        from_existing_export = np.minimum(np.maximum(self.pv - expected, 0), added)
        self.ledger.append({
            "day": move.day, "planning_day": move.day, "service_day": move.service_day,
            "window": move.window, "group_id": move.gid, "purpose": purpose,
            "cycles": cycles, "completion_delay_minutes": delay * SLOT_MINUTES,
            "completion_advance_minutes": max(0, -delay * SLOT_MINUTES),
            "completion_lateness_minutes": max(0, delay * SLOT_MINUTES),
            "absolute_completion_displacement_minutes": abs(delay) * SLOT_MINUTES,
            "original_cycle_kwh": sum(c["kwh"] for c in cycles),
            "destination_cycle_kwh": sum(c["kwh"] for c in cycles),
            "net_origin_intervals_kwh_removed": float(np.maximum(-move.delta_kwh, 0).sum()),
            "net_destination_intervals_kwh_added": float(added.sum()),
            "evening_load_change_kwh": evening_change, "evening_import_change_kwh": evening_import_change,
            "incremental_pv_self_consumption_kwh": self_use_change,
            "added_kwh_from_preexisting_export": float(from_existing_export.sum()),
            "added_kwh_from_preexisting_export_in_solar_window": float(from_existing_export[solar_first:solar_stop].sum()),
            "willingness_given_participation": move.willingness,
        })
        return self.ledger[-1]
