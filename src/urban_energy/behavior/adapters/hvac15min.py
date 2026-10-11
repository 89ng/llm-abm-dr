"""984-household 15-minute dataset -> ``BehaviorSource``.

Source semantics (verified in data/local/derived/data_audit.md):

- 94 464 rows = 984 households x 96 steps; ``interval_minutes`` is always 15;
  ``hour`` + ``time`` give the within-day interval start -> each record is the
  household mean over ``[start, start+900)`` on a single day (repeated pattern
  source: the adapter tiles it over the run horizon by ``day_offset_s``).
- ``occupancy`` / ``sleeping`` are 0/1 *household* booleans, not person counts
  -> ``occupancy_semantics=household_presence_boolean``.  They are NOT
  expanded to member counts unless ``expand_to_members`` is explicitly set
  (``legacy_all_members_present`` declared assumption).
- ``total_kw`` is the *authoritative aggregate* non-HVAC power input.  It is
  not equal to the named appliance columns on any row and has 60 missing
  values (all in household 669): kept as ``non_hvac_electric_power_W`` with
  flag ``aggregate_composition_unverified``; when missing the aggregate stays
  ``None`` (unknown is not 0) and the appliance columns are reported via
  ``appliance_states`` as non-authoritative diagnostics.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...contracts import (
    CONTRACT_VERSION,
    BehaviorFrame,
    HouseholdBehavior,
    OccupancySemantics,
    SourceKind,
)
from .timegrid import IntervalValue, resample_bin
from .trace import sha256_file

APPLIANCE_COLS = (
    "refrigerator_kw", "washer_kw", "dryer_kw", "shared_washer_kw",
    "shared_dryer_kw", "electric_stove_kw", "oven_kw", "dishwasher_kw",
    "television_kw", "desktop_and_laptop_kw",
)

DAY_S = 86_400


@dataclass
class Hvac15MinConfig:
    path: str | Path
    source_run_id: str = "hvac-15min-single-day-pattern"
    household_ids: list[str] | None = None     # None -> all ids in file
    day_offset_s: int = 0                       # sim time where day-0 starts
    tile_days: int = 1                          # pattern repeats for N days
    expand_to_members: bool = False             # legacy_all_members_present
    day_origin_s: int = 0                       # elapsed_s of first 00:00


@dataclass(frozen=True)
class HvacRow:
    household_id: str
    start_s: int            # within-day seconds
    occupancy: bool | None
    sleeping: bool | None
    total_kw: float | None
    appliances: dict[str, float] | None
    members: float | None


def _f(v: str | None) -> float | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return None


def _b(v: str | None) -> bool | None:
    v = (v or "").strip()
    if v in ("0", "1"):
        return v == "1"
    return None


def load_15min(path: str | Path,
               household_ids: set[str] | None = None) -> dict[str, list[HvacRow]]:
    """Stream-load the 72 MB CSV once; returns per-household rows sorted by
    start_s. ``household_ids`` (str) filters to a subset."""
    path = Path(path)
    out: dict[str, list[HvacRow]] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        cols = reader.fieldnames or []
        if "interval_minutes" not in cols or "time" not in cols:
            raise ValueError(f"{path.name}: missing time columns")
        for row in reader:
            hid = row["household_id"]
            if household_ids is not None and hid not in household_ids:
                continue
            im = _f(row.get("interval_minutes"))
            hh, mm = (row.get("time") or "00:00").split(":")[:2]
            start = int(hh) * 3600 + int(mm) * 60
            if im is not None and int(im) != 15:
                raise ValueError(
                    f"{path.name}: unexpected interval_minutes {im} "
                    "(adapter assumes 900 s cells)")
            apps = {c: _f(row.get(c)) for c in APPLIANCE_COLS if c in cols}
            out.setdefault(hid, []).append(HvacRow(
                household_id=hid, start_s=start,
                occupancy=_b(row.get("occupancy")),
                sleeping=_b(row.get("sleeping")),
                total_kw=_f(row.get("total_kw")),
                appliances=apps or None,
                members=_f(row.get("Total_number_members")),
            ))
    for rows in out.values():
        rows.sort(key=lambda r: r.start_s)
    return out


class Hvac15MinSource:
    """``contracts.BehaviorSource`` over the 15-minute household dataset."""

    source_kind = SourceKind.ARCHIVED_TRACE

    def __init__(self, config: Hvac15MinConfig) -> None:
        self.config = config
        self._data: dict[str, list[HvacRow]] = {}
        self._run_id = "uninitialized"
        self._cursor_s = 0
        self._horizon_s = 0
        self._meta: dict = {}

    def reset(self, run_config: Any = None, entity_map: Any = None) -> None:
        cfg = self.config
        wanted = set(cfg.household_ids) if cfg.household_ids else None
        self._data = load_15min(cfg.path, wanted)
        self._hids = sorted(self._data, key=lambda x: (len(x), x))
        self._meta = {"path": str(cfg.path), "sha256": sha256_file(cfg.path),
                      "households": len(self._hids)}
        span = cfg.tile_days * DAY_S
        self._horizon_s = cfg.day_origin_s + span
        self._run_id = getattr(run_config, "run_id", None) or (
            run_config.get("run_id") if isinstance(run_config, dict) else None
        ) or cfg.source_run_id
        self._missing = [h for h in (wanted or set()) if h not in self._data]
        self._cursor_s = 0

    def _rows_for_interval(self, rows: list[HvacRow], start_s: int,
                           end_s: int) -> list[HvacRow]:
        """Return source rows overlapping [start_s, end_s), tiling the single
        day pattern every 86400 s."""
        sel: list[HvacRow] = []
        for r in rows:
            # source row occupies [d*DAY + r.start_s, +900) for each day d
            # check the (few) days intersecting the query span
            d0 = (start_s - self.config.day_origin_s - r.start_s - 900) // DAY_S
            d1 = (end_s - self.config.day_origin_s - r.start_s) // DAY_S + 1
            for d in range(max(0, d0), min(self.config.tile_days, d1 + 1)):
                s = self.config.day_origin_s + d * DAY_S + r.start_s
                if s < end_s and s + 900 > start_s:
                    sel.append(r)
                    break
        return sel

    async def frame(self, elapsed_s: int, dt_s: int) -> BehaviorFrame:
        if not self._data:
            raise RuntimeError("Hvac15MinSource.frame before reset()")
        households: list[HouseholdBehavior] = []
        cfg = self.config
        for hid in self._hids:
            rows = self._rows_for_interval(self._data[hid], elapsed_s,
                                           elapsed_s + dt_s)
            span = dt_s
            flags: list[str] = ["aggregate_composition_unverified"]
            # -- power: energy-conserving weighted mean over overlap --
            wsum = 0.0
            covered = 0
            missing_s = 0
            apps_acc: dict[str, float] = {}
            for r in rows:
                # reconstruct the absolute interval of this row instance
                d = (elapsed_s - cfg.day_origin_s - r.start_s) // DAY_S
                s = cfg.day_origin_s + d * DAY_S + r.start_s
                if s + 900 <= elapsed_s:
                    s += DAY_S
                ov = max(0, min(s + 900, elapsed_s + dt_s) - max(s, elapsed_s))
                if ov <= 0:
                    continue
                covered += ov
                if r.total_kw is None:
                    missing_s += ov
                else:
                    wsum += r.total_kw * ov
                if r.appliances:
                    for c, v in r.appliances.items():
                        if v is not None:
                            apps_acc[c] = apps_acc.get(c, 0.0) + v * ov
            coverage = covered / span
            if coverage < 1.0:
                flags.append("interval_partial_coverage")
            if covered == 0:
                power_W = None
            elif missing_s > 0:
                power_W = None  # unknown aggregate is not 0
                flags.append("total_kw_missing")
            else:
                power_W = wsum / covered * 1000.0
            apps_W = ({k: v / covered * 1000.0 for k, v in apps_acc.items()}
                      if apps_acc and covered else None)
            # -- occupancy booleans: dominant share, no interpolation --
            occ = _dominant_bool(rows, elapsed_s, elapsed_s + dt_s,
                                 cfg, "occupancy")
            slp = _dominant_bool(rows, elapsed_s, elapsed_s + dt_s,
                                 cfg, "sleeping")
            if occ is None:
                flags.append("occupancy_unknown")
            if slp is None:
                flags.append("sleeping_unknown")
            members = next((r.members for r in rows if r.members), None)
            if cfg.expand_to_members and members is not None and occ is not None:
                occupants = int(round(members)) if occ else 0
                sleep_n = int(round(members)) if slp else 0
                flags.append("legacy_all_members_present")
                hh = HouseholdBehavior(
                    household_id=hid, occupants_present=occupants,
                    occupants_sleeping=sleep_n,
                    occupancy_semantics=OccupancySemantics.COUNT,
                    quality_flags=flags,
                    mapping_provenance=self._prov())
            else:
                hh = HouseholdBehavior(
                    household_id=hid,
                    occupants_present=None, occupants_sleeping=None,
                    household_occupied=bool(occ) if occ is not None else False,
                    household_sleeping=bool(slp) if slp is not None else False,
                    occupancy_semantics=OccupancySemantics.HOUSEHOLD_PRESENCE_BOOLEAN,
                    quality_flags=flags + (
                        ["household_occupied_unknown_assumed_false"]
                        if occ is None else []),
                    mapping_provenance=self._prov())
            hh.non_hvac_electric_power_W = power_W
            hh.appliance_states = apps_W
            if power_W is not None:
                hh.authoritative_power = "aggregate"
            elif apps_W is not None:
                # aggregate missing: appliance columns are diagnostics, not a
                # verified total (total_kw never equals their sum)
                hh.authoritative_power = "appliance_states"
                hh.quality_flags.append("aggregate_missing_appliances_diagnostic")
            households.append(hh)
        self._cursor_s = elapsed_s + dt_s
        return BehaviorFrame(
            schema_version=CONTRACT_VERSION, run_id=self._run_id,
            tick_id=int(elapsed_s // dt_s), elapsed_s=elapsed_s, dt_s=dt_s,
            source_kind=self.source_kind, source_run_id=self.config.source_run_id,
            households=households)

    def _prov(self) -> str:
        return (f"{self.config.source_run_id};hvac15min_adapter_v1;"
                "interval_overlap_resample;total_kw_authoritative")

    def snapshot(self) -> dict:
        return {"source_run_id": self.config.source_run_id,
                "cursor_s": self._cursor_s, "horizon_s": self._horizon_s,
                "missing_requested_households": list(self._missing)}

    def restore(self, state: dict) -> None:
        if state.get("source_run_id") != self.config.source_run_id:
            raise ValueError("snapshot source_run_id mismatch")
        self._cursor_s = int(state.get("cursor_s", 0))

    @property
    def horizon_s(self) -> int:
        return self._horizon_s

    @property
    def household_ids(self) -> list[str]:
        return list(self._hids)


def _dominant_bool(rows: list[HvacRow], start_s: int, end_s: int,
                   cfg: Hvac15MinConfig, attr: str) -> bool | None:
    """Dominant boolean over [start_s,end_s) by overlap share (conserves
    occupied duration on divided grids); None when no coverage."""
    true_s = false_s = 0
    for r in rows:
        v = getattr(r, attr)
        if v is None:
            continue
        d = (start_s - cfg.day_origin_s - r.start_s) // DAY_S
        s = cfg.day_origin_s + d * DAY_S + r.start_s
        if s + 900 <= start_s:
            s += DAY_S
        ov = max(0, min(s + 900, end_s) - max(s, start_s))
        if v:
            true_s += ov
        else:
            false_s += ov
    if true_s == 0 and false_s == 0:
        return None
    return true_s >= false_s
