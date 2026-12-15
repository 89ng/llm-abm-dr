"""Run the HERUS Lausanne 2050 regional thermal, appliance and PV study."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import shutil
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import NamedTuple

import numpy as np

from ..behavior.adapters.epw import parse_epw
from ..parameters.thermal.models import CarrierComponent
from ..parameters.thermal.r2c2_iso import build_iso_2r2c_params
from ..thermal.rc import step_2r2c
from ..thermal.solar_gains import DEFAULT_SHADING_FACTORS
from .cohort import EngineeringPriors
from .herus_sampler import COUPLED_EXISTING, STRATUM_FIELDS, TRANSFERRED_DESIGN, load_herus_population
from .location_tiers import LOCATION_BY_COMMUNE, STALAN2012
from .weekend_scenario import apply_weekend_daytime_presence

STEPS_DAY = 96
WEEK = 7 * STEPS_DAY
RECOVERY = 2 * STEPS_DAY
DT_H = 0.25
DT_S = 900
WH_MWH = DT_H / 1e6
WH_KWH = DT_H / 1000
CARRIERS = ("HeatPump", "DistrictHeating", "Other")
OTHER_SYSTEMS = ("Gas", "Oil", "Wood")
ARMS = ("baseline", "voluntary_dual", "direct_2h_sync", "direct_2h_staggered", "direct_5h")
COVERAGES = {"pv_50": 0.50, "pv_70": 0.70}
ORIENTATIONS = ("south", "sw", "ew")
WET_DEVICES = ("dishwasher", "washer", "dryer")
WET_GAIN = 0.5
ALPHA = 0.25
HEATING_AVERAGE_STEPS = 2 * STEPS_DAY
EVENING_VENTILATION_ACH = 0.25
PRIORS = EngineeringPriors()
OUTPUT = Path("outputs/lausanne_480_study_2026-11-29")
APPLIANCE_ROOT = Path("outputs/joint_weeks_2026-11-28/appliance")
SURVEY = Path("outputs/postal_matching_2026-11-25/assignments_final/households_with_reassigned_qbuildings.csv")
RAW_SURVEY = Path("data/local/raw/households/data_survey_for_llm.csv")
CROSSWALK = Path("data/local/derived/entity_crosswalk.csv")
EPW = Path("data/local/raw/weather/CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw")
DEFAULT_WEATHER_LABEL = "TMYx (Lausanne AP)"
SWISSTOPO = "https://www.swisstopo.admin.ch/dam/en/sd-web/KLRCX9XIdXDu/ch1903wgs84-EN.pdf"
COP = CarrierComponent(carrier="electricity", cop_model="carnot_supply", cop=3.0,
                       cop_min=1.8, cop_max=5.5)

def csv_rows(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def stable_int(*parts) -> int:
    key = "|".join(map(str, parts)).encode()
    return int.from_bytes(hashlib.sha256(key).digest()[:8], "big")


def probability_draw(*parts) -> float:
    return stable_int(*parts) / 2**64


def boolean(value) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes"}


def load_sample(path: Path, limit: int | None) -> list[dict]:
    rows = csv_rows(path)
    if limit is not None:
        # Interleave strata so a subset exercises all carrier/control paths.
        groups = defaultdict(list)
        for row in sorted(rows, key=lambda row: stable_int("subset", row["egid"])):
            groups[tuple(row[key] for key in STRATUM_FIELDS)].append(row)
        ranked = [(rank, stable_int("subset", row["egid"]), row)
                  for group in groups.values() for rank, row in enumerate(group)]
        rows = [row for _, _, row in sorted(ranked, key=lambda item: item[:2])[:limit]]
    result = []
    for row in sorted(rows, key=lambda row: row["egid"]):
        parsed = dict(row)
        for key in ("x", "y", "w_h", "area_m2", "ua_W_K", "c_J_K", "area_roof_solar_m2",
                    "cooling_capacity_W", "cooling_cop"):
            parsed[key] = float(row[key])
        for key in ("grid_x", "grid_y", "dwelling_count"):
            parsed[key] = int(row[key])
        for key in ("is_new_build", "pvAdopted"):
            parsed[key] = boolean(row[key])
        result.append(parsed)
    if not result or len({row["egid"] for row in result}) != len(result):
        raise ValueError("sample must contain unique EGIDs")
    return result


@dataclass(frozen=True)
class Weather:
    starts: tuple[datetime, ...]
    outdoor: np.ndarray
    facade: np.ndarray
    pv_specific: np.ndarray
    weeks: dict[str, int]
    outdoor_48h: np.ndarray = field(init=False, repr=False)

    def __post_init__(self):
        # Each mean includes the current interval and the preceding 191.
        history = np.take(self.outdoor, np.arange(1 - HEATING_AVERAGE_STEPS, 0), mode="wrap")
        cumulative = np.cumsum(np.r_[0.0, history, self.outdoor])
        average = (cumulative[HEATING_AVERAGE_STEPS:] - cumulative[:-HEATING_AVERAGE_STEPS])
        object.__setattr__(self, "outdoor_48h", average / HEATING_AVERAGE_STEPS)

    def __len__(self):
        return len(self.starts)


def load_weather(epw_path: Path, solar_csv: Path) -> Weather:
    epw = parse_epw(epw_path, allow_hour_end_minute=True)
    solar = csv_rows(solar_csv)
    first = datetime.fromisoformat(solar[0]["timestamp"])
    if (len(solar) != 8760 or epw.n_rows != 8760 or len(epw.cells) != 8760
            or first != first.replace(month=1, day=1, hour=0, minute=0, second=0)
            or first.utcoffset() != timedelta(hours=epw.location["gmt_offset_h"])):
        raise ValueError("expected one complete EPW-standard-time solar and weather year")
    columns = ["facade_mean_w_m2", *(f"pv_kw_per_kwp_{name}" for name in ORIENTATIONS)]
    outdoor = np.empty(8760)
    radiation = np.empty((8760, len(columns)))
    for hour, row in enumerate(solar):
        stamp = first + timedelta(hours=hour)
        if datetime.fromisoformat(row["timestamp"]) != stamp:
            raise ValueError(f"misaligned solar hour at {stamp}")
        outdoor[hour] = epw.at(stamp.month, stamp.day, stamp.hour).dry_bulb_C
        radiation[hour] = [float(row[key]) for key in columns]
    if not np.isfinite(outdoor).all() or not np.isfinite(radiation).all() or (radiation < 0).any():
        raise ValueError("weather and solar inputs must be finite, and radiation nonnegative")
    daily = outdoor.reshape(-1, 24).mean(axis=1)
    hottest = int(np.convolve(daily, np.ones(7), mode="valid").argmax())
    starts = tuple(first + timedelta(seconds=DT_S * i) for i in range(8760 * 4))
    weeks = {"winter": 14 * STEPS_DAY,
             "spring": (first.replace(month=4, day=16) - first).days * STEPS_DAY,
             "summer": hottest * STEPS_DAY}
    return Weather(starts, np.repeat(outdoor, 4), np.repeat(radiation[:, 0], 4),
                   np.repeat(radiation[:, 1:], 4, axis=0), weeks)


class Traits(NamedTuple):
    voluntary_accept_prob: float
    tolerance_K: float
    never_evening: bool
    hems_consent: bool
    wet_delay_max_h: tuple[int, int, int]
    hems_wet_devices: tuple[bool, bool, bool]


def load_survey(path: Path, raw_path: Path, crosswalk_path: Path):
    raw = {row["id"]: row for row in csv_rows(raw_path)}
    source_hash = hashlib.sha256(raw_path.read_bytes()).hexdigest()
    links = {r["household_id"]: r["survey_id"] for r in csv_rows(crosswalk_path)
             if r["verification_status"] == "verified" and r["source_hash"] == source_hash}
    groups = {"SFH": [], "MFH": []}
    housing = {}
    apertures = defaultdict(list)
    delays = {"less than 1 hour": 1, "few hours (eg 3-4 hours)": 4,
              "by one day": 24, "more than one day": 24}
    rows = sorted(csv_rows(path), key=lambda record: record["household_id"])
    for row in rows:
        hid = row["household_id"]
        response = raw[links[hid]]
        kind = row["housing_type"].strip()
        if kind not in {"House", "Apartment"}:
            continue
        kind = "SFH" if kind == "House" else "MFH"
        housing[hid] = kind
        heat = sum(float(row[f"heating_dr_willingness_prob_{answer}"]) for answer in ("always", "sometimes"))
        evening = sum(float(row[f"set_point_willingness_evening_prob_{answer}"])
                      for answer in ("mostly", "sometime"))
        temperature = row["temperature_set_point_change_predicted_class"].strip()
        tolerance = {"0 C / 0 F": 0.0, "1-2 C / 2-4 F": 1.5, "3+ C / 5+ F": 3.0}[temperature]
        wet_delays = tuple(delays.get(response[f"{device}_delay_time"].strip().lower(), 1)
                           for device in WET_DEVICES)
        wet_consent = tuple(response[field].strip() == "Allow HEMS to control the operation"
                            for field in ("dishwasher_control", "washer_delay_control", "dryer_delay_control"))
        traits = Traits(
            min(1.0, max(0.0, heat * evening)), tolerance,
            row["set_point_willingness_evening_predicted_class"] == "Rarely/Never",
            any(wet_consent), wet_delays, wet_consent,
        )
        groups[kind].append(traits)
        aperture = row["qb_solar_gain_factor_signature_m2"]
        if aperture and math.isfinite(float(aperture)) and float(aperture) >= 0.0:
            apertures[kind].append(float(aperture))
    return groups, housing, {kind: float(np.median(apertures[kind])) for kind in groups}, len(rows)


class Cycle(NamedTuple):
    channel: int
    start: int
    end: int


@dataclass(frozen=True)
class ProfilePool:
    keys: tuple[tuple[int, str], ...]
    meter: np.ndarray
    gain: np.ndarray
    occupancy: np.ndarray
    sleeping: np.ndarray
    wet: np.ndarray
    jobs: tuple[tuple[tuple[Cycle, ...], ...], ...]
    start: datetime
    evaluation_first: int
    gmm_clusters: tuple[int, ...]
    weekday_cluster_overrides: tuple[int | None, ...]


def load_profiles(root: Path, season: str) -> ProfilePool:
    keys, meter, gain, occupancy, sleeping, wet, jobs = [], [], [], [], [], [], []
    clusters, overrides = [], []
    for repeat in range(10):
        folder = root / season / f"r{repeat:03d}"
        manifest = json.loads((folder / "manifest.json").read_text())
        with np.load(folder / "baseline.npz", allow_pickle=False) as archive:
            ids = archive["household_id"].tolist()
            columns = archive["channels"].tolist()
            devices = archive["wet_channels"].tolist()
            values = archive["values"]
            watts = archive["wet_w"][:, :, [devices.index(name) for name in WET_DEVICES]]
            reference = archive["timestamps"]
            if repeat == 0:
                stamps = reference
                first = int(manifest["evaluation_first"])
            if (len(ids) != 16 or len(reference) != 24 * STEPS_DAY
                    or not np.array_equal(stamps, reference)
                    or manifest["evaluation_first"] != first or manifest["step_minutes"] != 15
                    or not np.isfinite(values).all() or not np.isfinite(watts).all()):
                raise ValueError(f"invalid appliance replay {folder}")
            keys.extend((repeat, hid) for hid in ids)
            meter.extend(values[:, :, columns.index("private_meter_w")])
            gain.extend(values[:, :, columns.index("private_gain_w")])
            occupancy.extend(values[:, :, columns.index("occupancy")].astype(bool))
            sleeping.extend(values[:, :, columns.index("sleeping")].astype(bool))
            wet.extend(watts)
        by_household = defaultdict(list)
        for row in csv_rows(folder / "cycles.csv"):
            if row["meter"] == "household":
                by_household[row["household_id"]].append(row)
        metadata = json.loads((folder / "household_metadata.json").read_text())
        for hid, trace in zip(ids, watts, strict=True):
            clusters.append(metadata[hid]["gmm_cluster"])
            overrides.append(metadata[hid].get("weekday_cluster_override"))
            rows = by_household[hid]
            cycles = {r["cycle_id"]: Cycle(WET_DEVICES.index(r["appliance"]), int(r["start"]),
                                           int(r["end"])) for r in rows}
            linked = {r["predecessor_cycle_id"]: r for r in rows if r["predecessor_cycle_id"]}
            fixed = metadata[hid]["fixed_laundry"]
            eligible = []
            ledger = np.zeros_like(trace)
            for row in rows:
                cycle = cycles[row["cycle_id"]]
                shape = trace[cycle.start:cycle.end, cycle.channel]
                ledger[cycle.start:cycle.end, cycle.channel] += shape
                if not math.isclose(shape.sum() * WH_KWH, float(row["kwh"]), abs_tol=1e-9):
                    raise ValueError(f"wet cycle energy differs from ledger in {folder}")
                complete = abs(float(row["kwh"]) - float(row["full_cycle_kwh"])) < 1e-9
                if not complete or row["predecessor_cycle_id"] or (fixed and cycle.channel != 0):
                    continue
                child_row = linked.get(row["cycle_id"])
                if child_row is None:
                    eligible.append((cycle,))
                    continue
                child = cycles[child_row["cycle_id"]]
                child_complete = abs(float(child_row["kwh"]) - float(child_row["full_cycle_kwh"])) < 1e-9
                if cycle.channel != 1 or child.channel != 2 or child.start < cycle.end:
                    raise ValueError(f"invalid linked laundry cycles in {folder}")
                if child_complete:
                    eligible.append((cycle, child))
            if not np.allclose(ledger, trace, rtol=0, atol=1e-8):
                raise ValueError(f"private wet trace differs from catalog in {folder}")
            jobs.append(tuple(sorted(eligible, key=lambda group: group[0].start)))
    return ProfilePool(tuple(keys), np.array(meter), np.array(gain), np.array(occupancy),
                       np.array(sleeping), np.array(wet), tuple(jobs),
                       datetime.fromisoformat(stamps[0]), first, tuple(clusters), tuple(overrides))


def append_wfh_twins(base: ProfilePool, twins: ProfilePool) -> ProfilePool:
    by_key = {key: i for i, key in enumerate(twins.keys)}
    if (len(base.keys) != len(twins.keys) or len(by_key) != len(twins.keys)
            or by_key.keys() != set(base.keys)
            or (base.start, base.evaluation_first) != (twins.start, twins.evaluation_first)):
        raise ValueError("WFH twins must match the base appliance replay keys and time grid")
    order = [by_key[key] for key in base.keys]
    if (any(override is not None for override in base.weekday_cluster_overrides)
            or any(override != 0 for override in twins.weekday_cluster_overrides)
            or tuple(twins.gmm_clusters[i] for i in order) != base.gmm_clusters):
        raise ValueError("WFH twins must preserve donor clusters and use weekday cluster 0")
    traces = {name: np.concatenate((getattr(base, name), getattr(twins, name)[order]))
              for name in ("meter", "gain", "occupancy", "sleeping", "wet")}
    return replace(base, keys=base.keys * 2, **traces,
                   jobs=base.jobs + tuple(twins.jobs[i] for i in order),
                   gmm_clusters=base.gmm_clusters * 2,
                   weekday_cluster_overrides=base.weekday_cluster_overrides + (0,) * len(order))


@dataclass(frozen=True)
class Dwellings:
    building: np.ndarray
    offsets: np.ndarray
    count: np.ndarray
    profiles: np.ndarray
    traits: tuple[Traits, ...]
    accepts: np.ndarray

    def sum(self, values):
        return np.add.reduceat(values, self.offsets, axis=-1)


def assign_dwellings(sample, pools, survey, housing) -> Dwellings:
    count = np.array([row["dwelling_count"] for row in sample])
    building = np.repeat(np.arange(len(sample)), count)
    kinds = {kind: [i for i, (_, hid) in enumerate(pools["winter"].keys) if housing.get(hid) == kind]
             for kind in survey}
    if pools["winter"].keys != pools["spring"].keys:
        raise ValueError("seasonal appliance household/replicate pools differ")
    profiles, traits, accepts = [], [], []
    for row in sample:
        kind = "SFH" if row["dwelling_class"] == "SFH" else "MFH"
        for dwelling in range(row["dwelling_count"]):
            key = (row["egid"], dwelling)
            choices = kinds[kind]
            profiles.append(choices[stable_int("appliances", *key) % len(choices)])
            trait = survey[kind][stable_int("survey", *key) % len(survey[kind])]
            traits.append(trait)
            accepts.append(probability_draw("voluntary", *key) < trait.voluntary_accept_prob)
    return Dwellings(building, np.r_[0, np.cumsum(count)[:-1]], count,
                     np.array(profiles), tuple(traits), np.array(accepts))


def assign_wfh_twins(sample, dwellings, donor_clusters, target_share):
    weights = np.array([row["w_h"] for row in sample])[dwellings.building]
    cluster0 = np.asarray(donor_clusters)[dwellings.profiles] == 0
    cluster0_weight = weights[cluster0].sum()
    promoted = 0
    if target_share is not None:
        def promotion_order(i):
            building = dwellings.building[i]
            egid = sample[building]["egid"]
            dwelling_index = i - dwellings.offsets[building]
            return stable_int("wfh", egid, dwelling_index), egid, dwelling_index

        candidates = np.array(sorted(np.flatnonzero(~cluster0), key=promotion_order), dtype=int)
        prefix_weights = np.r_[0.0, np.cumsum(weights[candidates])]
        promoted = int(np.argmin(np.abs(cluster0_weight + prefix_weights - target_share * weights.sum())))
        profiles = dwellings.profiles.copy()
        profiles[candidates[:promoted]] += len(donor_clusters)
        dwellings = replace(dwellings, profiles=profiles)
        cluster0_weight += prefix_weights[promoted]
    return dwellings, dict(
        occupancy_scenario="expanded_wfh" if target_share is not None else "baseline",
        target_cluster0_share=target_share,
        achieved_cluster0_share=ratio(cluster0_weight, weights.sum()),
        promoted_dwellings=promoted,
    )


@dataclass(frozen=True)
class Inputs:
    meter: np.ndarray
    gain: np.ndarray
    wet: np.ndarray
    occupied: np.ndarray

    def with_wet(self, change: np.ndarray) -> Inputs:
        return Inputs(self.meter + change, self.gain + WET_GAIN * change,
                      self.wet + change, self.occupied)


@dataclass(frozen=True)
class Replay:
    """Map seasonal traces onto a fixed-standard-time calendar by weekday."""
    weather: Weather
    pools: dict[str, ProfilePool]
    dwellings: Dwellings
    profile_steps: np.ndarray
    spring: np.ndarray
    occupied: dict[str, np.ndarray]

    @classmethod
    def build(cls, weather, pools, dwellings, weekend_enabled):
        first_day = weather.starts[0].date()
        steps = np.arange(len(weather))
        days = steps // STEPS_DAY
        starts = weather.starts
        spring = np.array([4 <= t.month <= 10 for t in starts])
        indexes = {}
        for name, pool in pools.items():
            source_day = (pool.start.date() - first_day).days
            indexes[name] = (days - source_day) % 21 * STEPS_DAY + steps % STEPS_DAY
        profile_steps = np.where(spring, indexes["spring"], indexes["winter"])
        for week, start in weather.weeks.items():
            name = "winter" if week == "winter" else "spring"
            pool = pools[name]
            expected = pool.start + timedelta(seconds=pool.evaluation_first * DT_S)
            source = pool.evaluation_first
            if week == "summer":
                weekday_offset = (starts[start].weekday() - expected.weekday()) % 7
                source = pool.evaluation_first - WEEK + weekday_offset * STEPS_DAY
            span = slice(start, start + WEEK + RECOVERY)
            profile_steps[span] = np.arange(source, source + WEEK + RECOVERY)
            spring[span] = name == "spring"

        occupied = {}
        for name, pool in pools.items():
            mask = spring if name == "spring" else ~spring
            dates = np.flatnonzero(mask)
            indices = profile_steps[mask]
            home = pool.occupancy[:, indices]
            if weekend_enabled:
                target = [i for i, offset in enumerate(dates)
                          if starts[offset].weekday() >= 5 and 9 <= starts[offset].hour < 17]
                stamps = [starts[dates[i]] for i in target]
                asleep = pool.sleeping[:, indices[target]]
                for i, key in enumerate(pool.keys):
                    result = apply_weekend_daytime_presence(stamps, home[i, target], asleep[i],
                                                           f"r{key[0]:03d}:{key[1]}", 42)
                    home[i, target] = result.occupancy_bool
            occupied[name] = np.zeros((len(pool.keys), len(weather)), dtype=bool)
            occupied[name][:, dates] = home
        return cls(weather, pools, dwellings, profile_steps, spring, occupied)

    def weekday_daytime_presence(self, building_weights):
        slots = np.array([i for i, stamp in enumerate(self.weather.starts)
                          if stamp.weekday() < 5 and 9 <= stamp.hour < 17])
        weights = building_weights[self.dwellings.building]
        profile_weights = np.bincount(self.dwellings.profiles, weights=weights,
                                      minlength=len(self.pools["winter"].keys))
        occupied_intervals = sum(home[:, slots].sum(axis=1) for home in self.occupied.values())
        return ratio(occupied_intervals @ profile_weights, len(slots) * weights.sum())

    def inputs(self, start, stop) -> Inputs:
        steps = self.profile_steps[start:stop]
        spring = self.spring[start:stop]
        profiles = self.dwellings.profiles
        shape = (stop - start, len(profiles))
        load = np.zeros(shape)
        gain = np.zeros(shape)
        wet = np.zeros(shape)
        home = np.zeros(shape, dtype=np.int32)
        for name, pool in self.pools.items():
            mask = spring if name == "spring" else ~spring
            indexes = np.ix_(profiles, steps[mask])
            load[mask] = pool.meter[indexes].T
            gain[mask] = pool.gain[indexes].T
            wet[mask] = pool.wet[indexes].sum(axis=2).T
            home[mask] = self.occupied[name][np.ix_(profiles, np.flatnonzero(mask) + start)].T
        return Inputs(self.dwellings.sum(load),
                      self.dwellings.sum(gain + 90.0 * home),
                      self.dwellings.sum(wet), self.dwellings.sum(home))


class Move(NamedTuple):
    building: int
    dwelling: int
    device: str
    src: int
    dst: int
    kwh: float
    window: str


def shift_cycles(wet, jobs, awake, pv, delays, eval_steps=WEEK):
    """Move complete private cycles, locking linked washer/dryer offsets."""
    changed = wet.copy()
    moves = []
    size = len(wet)
    positions = np.arange(size)
    clock = positions % STEPS_DAY
    is_solar = (clock >= 40) & (clock < 60) & (pv > 0)
    for group in jobs:
        first = group[0].start
        if first < 0 or first >= eval_steps or group[-1].end > size:
            continue
        evening = 68 <= first % STEPS_DAY < 88
        cutoff = first + min(delays[c.channel] * 4 for c in group)
        candidates = positions[first + 1:min(size, cutoff + 1)]
        candidates = candidates[awake[candidates]]
        solar = is_solar[candidates]
        post_peak = evening & (candidates // STEPS_DAY == first // STEPS_DAY) & (clock[candidates] >= 88)
        candidates = candidates[solar | post_peak]
        if not len(candidates):
            continue
        delta = candidates - first
        best_base = 0.0
        scores = np.zeros(len(candidates))
        feasible = np.ones(len(candidates), dtype=bool)
        for channel, start, end in group:
            starts = start + delta
            ends = end + delta
            feasible &= (ends <= size) & awake[np.minimum(starts, size - 1)]
            prefix = np.r_[0, np.cumsum(changed[:, channel] > 1e-8)]
            own_prefix = np.r_[0, np.cumsum(wet[start:end, channel] > 1e-8)]
            overlap_start = np.clip(starts - start, 0, end - start)
            overlap_end = np.clip(ends - start, 0, end - start)
            feasible &= (prefix[np.minimum(ends, size)] - prefix[np.minimum(starts, size)]
                         == own_prefix[overlap_end] - own_prefix[overlap_start])
            watts = wet[start:end, channel]
            best_base += watts @ (pv[start:end] * is_solar[start:end])
            slots = np.minimum(starts[:, None] + np.arange(end - start), size - 1)
            scores += (pv[slots] * is_solar[slots]) @ watts
            if evening:
                feasible &= ~((clock[slots] >= 68) & (clock[slots] < 88)).any(axis=1)
        solar_ok = is_solar[candidates] & (scores > best_base + 1e-8) & feasible
        if solar_ok.any():
            choice = np.where(solar_ok, scores, -np.inf).argmax()
            window = "daytime_pv"
        else:
            feasible &= evening & (clock[candidates] >= 88)
            if not feasible.any():
                continue
            choice = feasible.argmax()
            window = "evening_deferral"
        offset = int(delta[choice])
        for channel, start, end in group:
            watts = wet[start:end, channel]
            changed[start:end, channel] -= watts
            changed[start + offset:end + offset, channel] += watts
            moves.append((WET_DEVICES[channel], start, start + offset, watts.sum() * WH_KWH, window))
    if not np.allclose(changed.sum(axis=0), wet.sum(axis=0), rtol=0, atol=1e-7):
        raise AssertionError("wet schedule changed the cycle energy")
    return changed, moves


def schedule_week(stock, replay, week, pv, voluntary):
    start = replay.weather.weeks[week]
    stop = start + WEEK + RECOVERY
    name = "winter" if week == "winter" else "spring"
    pool = replay.pools[name]
    dwellings = replay.dwellings
    source = int(replay.profile_steps[start])
    steps = slice(source, source + WEEK + RECOVERY)
    regional = weighted_power(pv, stock.weight) / stock.weight.sum()
    delta = np.zeros((len(regional), len(dwellings.count)))
    moves = []
    for i, (profile, building, trait) in enumerate(zip(dwellings.profiles, dwellings.building, dwellings.traits)):
        if voluntary and not (dwellings.accepts[i] and trait.hems_consent):
            continue
        wet = pool.wet[profile, steps]
        awake = replay.occupied[name][profile, start:stop] & ~pool.sleeping[profile, steps]
        jobs = tuple(
            tuple(Cycle(c.channel, c.start - source, c.end - source) for c in job)
            for job in pool.jobs[profile]
            if source <= job[0].start < source + WEEK
            and (not voluntary or all(trait.hems_wet_devices[c.channel] for c in job))
        )
        solar = pv[:, building] if pv[:, building].any() else regional
        changed, ledger = shift_cycles(wet, jobs, awake, solar, trait.wet_delay_max_h)
        delta[:, building] += (changed - wet).sum(axis=1)
        moves.extend(Move(int(building), i, *entry) for entry in ledger)
    if not np.allclose(delta.sum(axis=0), 0.0, rtol=0, atol=1e-7):
        raise AssertionError("building wet energy changed over the evaluation and recovery period")
    return delta, moves


class Propagator(NamedTuple):
    aa: np.ndarray
    am: np.ndarray
    ma: np.ndarray
    mm: np.ndarray
    ac: np.ndarray
    ar: np.ndarray
    mc: np.ndarray
    mr: np.ndarray

    def step(self, air, mass, outdoor, conv, rad):
        da, dm = air - outdoor, mass - outdoor
        return (outdoor + self.aa * da + self.am * dm + self.ac * conv + self.ar * rad,
                outdoor + self.ma * da + self.mm * dm + self.mc * conv + self.mr * rad)


def vector_propagator(h_air, h_mass_out, h_mass, c_air, c_mass, dt=DT_S):
    """Exact affine split-loss RC update using the two eigenprojectors."""
    h_air, h_mass_out, h_mass, c_air, c_mass = map(
        lambda x: np.asarray(x, dtype=float), (h_air, h_mass_out, h_mass, c_air, c_mass))
    aa, am = -(h_air + h_mass) / c_air, h_mass / c_air
    ma, mm = h_mass / c_mass, -(h_mass_out + h_mass) / c_mass
    gap = np.hypot(aa - mm, 2 * np.sqrt(am * ma))
    fast = (aa + mm - gap) / 2
    det = (h_air * h_mass_out + h_mass * (h_air + h_mass_out)) / (c_air * c_mass)
    slow = np.divide(det, fast, out=np.zeros_like(fast), where=fast != 0)
    # Physical repeated eigenvalues imply equal diagonals and zero coupling.
    gap = np.where(gap > 0, gap, 1.0)
    ea, em, ef = np.exp(slow * dt), np.exp(fast * dt), np.exp(slow * dt) * -np.expm1(-gap * dt)
    decay_diff = np.where(slow == fast, 0.0, ef) / gap

    def integral(rate):
        return np.divide(np.expm1(rate * dt), rate, out=np.full_like(rate, dt), where=rate != 0)

    ia, im = integral(slow), integral(fast)
    int_diff = (ia - im) / gap
    return Propagator(
        em + decay_diff * (aa - fast), decay_diff * am,
        decay_diff * ma, ea - decay_diff * (slow - mm),
        (im + int_diff * (aa - fast)) / c_air, int_diff * am / c_mass,
        int_diff * ma / c_air, (ia - int_diff * (slow - mm)) / c_mass,
    )


def verify_propagator(params, h_air, h_mass_out, h_mass, c_air, c_mass):
    n = len(h_air)
    air, mass = np.linspace(17, 25, n), np.linspace(24, 18, n)
    conv, rad = np.linspace(-300, 3100, n), np.linspace(2100, -500, n)
    a, m = params.step(air, mass, -7.3, conv, rad)
    ref = np.asarray([
        (step.t_air_end_C, step.t_mass_end_C)
        for step in (step_2r2c(*values, DT_S, loss) for values, loss in zip(
            zip(air, mass, np.full(n, -7.3), conv, rad, h_air, h_mass, c_air, c_mass), h_mass_out))
    ])
    errors = np.max(np.abs(np.column_stack((a, m)) - ref), axis=0)
    if not np.all(errors < 1e-9):
        raise AssertionError(f"split-loss 2R2C parity failed, errors K {errors}")
    return dict(t_air_K=float(errors[0]), t_mass_K=float(errors[1]))


class Stock:
    """Building geometry, production thermal parameters and HT expansion."""
    def __init__(self, rows, dwellings, apertures, *, evening_ventilation_ach=EVENING_VENTILATION_ACH,
                 damped_heating_season=True):
        self.rows = rows
        self.dwellings = dwellings
        self.damped_heating_season = damped_heating_season
        self.area = np.array([r["area_m2"] for r in rows])
        self.weight = np.array([r["w_h"] for r in rows])
        self.dw_weight = self.weight * dwellings.count
        self.masks = {name: np.array([r["heatingSystem"] == name for r in rows]) for name in CARRIERS}
        raw_systems = {r["raw_heating_system"] for r in rows if r["heatingSystem"] == "Other"}
        self.raw_masks = {name: np.array([r["raw_heating_system"] == name for r in rows])
                          for name in sorted(raw_systems | set(OTHER_SYSTEMS))}
        self.hp = self.masks["HeatPump"]
        self.orientation = np.array([stable_int("PV orientation", r["egid"]) % 3 for r in rows])
        self.roof_kwp = np.array([r["area_roof_solar_m2"] * 0.20 if r["pvAdopted"] else 0.0
                                  for r in rows])
        self.aperture = np.array([
            apertures["SFH" if r["dwelling_class"] == "SFH" else "MFH"]
            * r["area_m2"] * DEFAULT_SHADING_FACTORS["Urban"] for r in rows])
        self.cool_capacity = np.array([r["cooling_capacity_W"] if hp else 0.0
                                      for r, hp in zip(rows, self.hp)])
        self.cool_cop = np.array([r["cooling_cop"] for r in rows])
        ua_m2 = np.array([r["ua_W_K"] / r["area_m2"] for r in rows])
        base_hg = np.clip(12.5 + (ua_m2 - 0.83) / (2.05 - 0.83) * 3.0, 12.5, 15.5)
        jitter = np.array([((stable_int("hg", r["egid"]) % 201) / 100.0 - 1.0) * 1.5 for r in rows])
        self.heating_limit_C = base_hg + jitter
        self.heat_capacity = np.array([r["ua_W_K"] * 24.3 for r in rows])
        self.max_mc = self.heat_capacity / PRIORS.emitter_water_drop_K
        t_supply_design = PRIORS.wcc_supply_ref_C + PRIORS.wcc_slope * (
            PRIORS.wcc_outdoor_ref_C - PRIORS.design_outdoor_C)
        delta = t_supply_design - PRIORS.design_room_C
        self.emitter_ua = -self.max_mc * np.log1p(-PRIORS.emitter_water_drop_K / delta)
        self.cohort = np.empty(len(rows), dtype=int)
        # Sort by EGID hash; distribute cohort sizes within one building.
        order = sorted(range(len(rows)), key=lambda i: stable_int("stagger", rows[i]["egid"]))
        self.cohort[order] = np.arange(len(rows)) % 3
        models = [build_iso_2r2c_params(r["area_m2"], r["ua_W_K"], r["c_J_K"], r["emitter_kind"])
                  for r in rows]
        self.conv = np.array([m.heat_conv_fraction for m in models])
        self.gain_conv = np.array([m.gains_conv_fraction for m in models])
        self.solar_conv = np.array([m.solar_conv_fraction for m in models])
        self.tolerance = np.array([trait.tolerance_K for trait in dwellings.traits])
        self.never = np.array([trait.never_evening for trait in dwellings.traits])
        self.eligible = {
            period: np.array([dwellings.sum(dwellings.accepts & (self.tolerance == k) & mask)
                              / dwellings.count for k in (1.5, 3.0)])
            for period, mask in (("day", True), ("evening", ~self.never))
        }
        self.indices = np.arange(len(rows))
        self._setup_rc(models, evening_ventilation_ach)

    def _setup_rc(self, models, evening_ventilation_ach):
        h_air, h_mass_out, h_mass, c_air, c_mass = (
            np.array([getattr(model, attr) for model in models]) for attr in
            ("h_out_W_K", "h_out_mass_W_K", "h_mass_W_K", "c_air_J_K", "c_mass_J_K")
        )
        occupied = np.arange(1 + self.dwellings.count.max())[:, None]
        ventilation = evening_ventilation_ach * 0.33 * 2.5 * self.area / self.dwellings.count
        self.rc = vector_propagator(h_air + occupied * ventilation, h_mass_out, h_mass, c_air, c_mass)
        self.base_rc = Propagator(*(value[0] for value in self.rc))
        self.parity = verify_propagator(self.base_rc, h_air, h_mass_out, h_mass, c_air, c_mass)
        index = (self.dwellings.count, self.indices)
        vent_rc = Propagator(*(value[index] for value in self.rc))
        vent_parity = verify_propagator(vent_rc, h_air + ventilation * self.dwellings.count,
                                        h_mass_out, h_mass, c_air, c_mass)
        self.parity = {key: max(self.parity[key], vent_parity[key]) for key in self.parity}

    def pv(self, weather, start, stop):
        return self.roof_kwp * weather.pv_specific[start:stop, self.orientation] * 1000.0


def heating_status(heating_limit, heating_on, outdoor_48h, outdoor, air):
    """Return the updated Heizgrenze latch and the interval's heat permissions."""
    heating_on = np.where(outdoor_48h < heating_limit - 0.5, True,
                          np.where(outdoor_48h > heating_limit + 0.5, False, heating_on))
    heating_active = (heating_on & (outdoor < heating_limit + 2.0)) | ((air < 19.3) & (outdoor < 18.0))
    return heating_on, heating_active


def heat_output(stock, air, outdoor, alpha, target=20.0, offset=0.0, active_mask=None):
    if active_mask is None and outdoor >= PRIORS.wcc_outdoor_cutoff_C:
        return np.zeros_like(air)
    effective = PRIORS.feedback_reference_C + alpha * (air - PRIORS.feedback_reference_C)
    opening = (target + PRIORS.close_offset_K - effective) / PRIORS.proportional_band_K
    mc = stock.max_mc * np.clip(opening, 0.0, 1.0)
    ratio = np.divide(stock.emitter_ua, mc, out=np.zeros_like(mc), where=mc > 0)
    supply = np.clip(PRIORS.wcc_supply_ref_C + PRIORS.wcc_slope * (PRIORS.wcc_outdoor_ref_C - outdoor)
                     + offset, PRIORS.wcc_supply_min_C, PRIORS.wcc_supply_max_C)
    heat = np.minimum(stock.heat_capacity, mc * -np.expm1(-ratio) * np.maximum(supply - air, 0.0))
    return heat if active_mask is None else np.where(active_mask, heat, 0.0)


def direct_stop(arm, slot, cohort):
    if arm == "direct_2h_staggered":
        start = 68 + 2 * cohort
        return (slot >= start) & (slot < start + 8)
    return (68 <= slot < (88 if arm == "direct_5h" else 76))


class ThermalState(NamedTuple):
    air: np.ndarray
    mass: np.ndarray
    heating_on: np.ndarray


@dataclass(frozen=True)
class Physics:
    air: np.ndarray
    mass: np.ndarray
    heat: np.ndarray
    hp: np.ndarray
    cool: np.ndarray
    blinds: np.ndarray
    called: np.ndarray
    final: ThermalState


def simulate(stock, weather, inputs, start, initial, *, arm="baseline", alpha=ALPHA,
             season=None, reference=None, civil_slots=None, hp_cut=None):
    """Advance states with quarter-hour held inputs.

    Optional civil slots and HP heat interruptions align with the input slice.
    The default clock uses the study's fixed standard-time grid.
    """
    n, buildings = inputs.meter.shape
    air, mass = (value.copy() for value in initial[:2])
    heating_on = initial[2].copy() if len(initial) == 3 else np.zeros(buildings, dtype=bool)
    air_series, mass_series, heat_series, hp_series, cool_series = (
        np.empty((n, buildings)) for _ in range(5))
    blinds_series = np.empty((n, buildings), dtype=bool)
    called = np.zeros(buildings, dtype=bool)
    direct = arm.startswith("direct")
    voluntary = arm == "voluntary_dual"
    for i, (outdoor, facade) in enumerate(zip(weather.outdoor[start:start + n],
                                           weather.facade[start:start + n], strict=True)):
        slot = (start + i) % STEPS_DAY if civil_slots is None else civil_slots[i]
        evening = 68 <= slot < 88
        rc = stock.base_rc
        if evening:
            select = (inputs.occupied[i], stock.indices)
            rc = Propagator(*(value[select] for value in stock.rc))
        blinds = (air > 24.0) & (facade > 200.0)
        solar = facade * stock.aperture * np.where(blinds, 0.30, 1.0)
        conv = stock.gain_conv * inputs.gain[i] + stock.solar_conv * solar
        rad = inputs.gain[i] + solar - conv
        free_air, free_mass = rc.step(air, mass, outdoor, conv, rad)
        air_gain = rc.ac * stock.conv + rc.ar * (1.0 - stock.conv)
        mass_gain = rc.mc * stock.conv + rc.mr * (1.0 - stock.conv)
        supply_offset = 0.0
        if stock.damped_heating_season:
            heating_on, heating_active = heating_status(
                stock.heating_limit_C, heating_on, weather.outdoor_48h[start + i], outdoor, air)
            active_mask = heating_active
        else:
            heating_on.fill(outdoor < PRIORS.wcc_outdoor_cutoff_C)
            heating_active = heating_on
            active_mask = None
        heat = heat_output(stock, air, outdoor, alpha, active_mask=active_mask)
        cool = np.where(heat == 0.0, np.clip((free_air - 26.0) / air_gain, 0.0, stock.cool_capacity), 0.0)
        if hp_cut is not None and hp_cut[i]:
            called |= stock.hp & heating_active
            heat = np.where(stock.hp, 0.0, heat)

        if i < WEEK and arm != "baseline":
            precondition = 52 <= slot < 60
            summer = season == "summer"
            if direct:
                if precondition:
                    if summer:
                        heat = np.where(stock.hp, 0.0, heat)
                        cool = np.clip((free_air - 23.0) / air_gain, 0.0, stock.cool_capacity)
                    elif np.any(heating_active):
                        supply_offset = 5.0
                        heat = heat_output(stock, air, outdoor, alpha, offset=supply_offset,
                                           active_mask=active_mask)
                        cool = np.where(heat == 0.0, cool, 0.0)
                stop = direct_stop(arm, slot, stock.cohort)
                if np.any(stop):
                    called |= stop & (heating_active | stock.hp)
                    heat = np.where(stop, 0.0, heat)
                    cool = np.where(stop, 0.0, cool)
            elif voluntary and (precondition or evening):
                # Terminal changes affect the enrolled dwelling fraction of the
                # shared zone. Bound the proposed change by the paired baseline
                # temperature and withdraw when the occupied comfort guard trips.
                guard = (air >= 19.0) & (air <= 26.0)
                unacted_air = free_air + air_gain * (heat - cool)
                paired = reference.air[i]
                weights = stock.eligible["day" if precondition else "evening"]
                heat_change = np.zeros_like(air)
                cool_change = np.zeros_like(air)
                for j, limit in enumerate((1.5, 3.0)):
                    if precondition:
                        h = heat_output(stock, air, outdoor, alpha, target=20.0 + limit,
                                        active_mask=active_mask)
                        c = np.clip((free_air - (26.0 - limit)) / air_gain, 0.0, stock.cool_capacity)
                    else:
                        h = heat_output(stock, air, outdoor, alpha, target=20.0 - limit,
                                        active_mask=active_mask)
                        c = np.clip((free_air - (26.0 + limit)) / air_gain, 0.0, stock.cool_capacity)
                    if summer:
                        h = heat
                    c = np.where((h == 0.0) & (summer | ~heating_active), c, cool)
                    thermal_change = (h - heat - c + cool) * air_gain
                    lower = np.minimum(0.0, np.maximum(19.0, paired - limit) - unacted_air)
                    upper = np.maximum(0.0, np.minimum(26.0, paired + limit) - unacted_air)
                    clipped = np.clip(thermal_change, lower, upper)
                    fraction = np.divide(clipped, thermal_change, out=np.zeros_like(air),
                                         where=thermal_change != 0) * weights[j] * guard
                    heat_change += (h - heat) * fraction
                    cool_change += (c - cool) * fraction
                if evening:
                    called |= (np.abs(heat_change) + np.abs(cool_change)) > 1e-9
                heat += heat_change
                cool += cool_change

        air = free_air + air_gain * (heat - cool)
        mass = free_mass + mass_gain * (heat - cool)
        supply = min(PRIORS.wcc_supply_max_C, max(PRIORS.wcc_supply_min_C,
                     PRIORS.wcc_supply_ref_C + PRIORS.wcc_slope * (PRIORS.wcc_outdoor_ref_C - outdoor)
                     + supply_offset))
        air_series[i], mass_series[i], heat_series[i] = air, mass, heat
        hp_series[i] = np.where(stock.hp, heat / COP.cop_at(outdoor, supply), 0.0)
        cool_series[i], blinds_series[i] = cool / stock.cool_cop, blinds
    return Physics(air_series, mass_series, heat_series, hp_series, cool_series, blinds_series,
                   called, ThermalState(air, mass, heating_on))


def regional_pv_absorption(generation, load):
    """Coincident city-level absorption, in the units of the input powers."""
    return np.minimum(generation, load)


def weighted_power(values, weights):
    return np.einsum("tb,b->t", values, weights)


def ratio(num, den):
    return float(num / den) if den else 0.0


def pv_quantities(stock, pv, load):
    generation = weighted_power(pv, stock.weight)
    demand = weighted_power(load, stock.weight)
    absorbed = regional_pv_absorption(generation, demand)
    imports = demand - absorbed
    pv_owners = np.array([r["pvAdopted"] for r in stock.rows])
    return dict(
        generation_mwh=generation.sum() * WH_MWH,
        private_self_consumed_mwh=weighted_power(np.minimum(pv, load), stock.weight).sum() * WH_MWH,
        private_pv_building_load_mwh=weighted_power(load, stock.weight * pv_owners).sum() * WH_MWH,
        regional_absorption_mwh=absorbed.sum() * WH_MWH,
        regional_load_mwh=demand.sum() * WH_MWH,
        grid_net_import_mwh=imports.sum() * WH_MWH,
        grid_net_import_peak_mw=imports.max() / 1e6,
    )


def pv_rates(quantities):
    private = quantities["private_self_consumed_mwh"]
    generation = quantities["generation_mwh"]
    pooled = quantities["regional_absorption_mwh"]
    return dict(quantities,
                private_self_consumption=ratio(private, generation),
                private_self_sufficiency=ratio(private, quantities["private_pv_building_load_mwh"]),
                regional_self_consumption=ratio(pooled, generation),
                regional_self_sufficiency=ratio(pooled, quantities["regional_load_mwh"]))


def exposures(air, occupied):
    return (np.maximum(19.0 - air, 0.0) * occupied * DT_H,
            np.maximum(air - 26.0, 0.0) * occupied * DT_H)


def comfort_totals(stock, air, home, cold, hot, mask, delta):
    weight = stock.weight[mask]
    occupancy = home[:, mask]
    temperatures = air[:, mask]
    cold_20 = np.maximum(20.0 - temperatures, 0.0) * occupancy * DT_H
    hot_28 = np.maximum(temperatures - 28.0, 0.0) * occupancy * DT_H
    return dict(
        occupied_cold_dwelling_K_h=(cold[:, mask].sum(axis=0) @ weight),
        occupied_cold_20_dwelling_K_h=(cold_20.sum(axis=0) @ weight),
        occupied_hot_dwelling_K_h=(hot[:, mask].sum(axis=0) @ weight),
        occupied_hot_28_dwelling_K_h=(hot_28.sum(axis=0) @ weight),
        occupied_dwelling_h=(occupancy.sum(axis=0) @ weight) * DT_H,
        occupied_temperature_dwelling_K_h=((temperatures * occupancy).sum(axis=0) @ weight) * DT_H,
        minimum_t_air_C=temperatures.min(initial=np.inf) if mask.any() else None,
        maximum_t_air_C=temperatures.max(initial=-np.inf) if mask.any() else None,
        max_drop_K=max(0.0, -delta[:, mask].min(initial=0.0)),
        max_rise_K=delta[:, mask].max(initial=0.0),
    )


def comfort_rates(totals, days, weighted_dwellings):
    result = dict(totals)
    for status in ("cold", "cold_20", "hot", "hot_28"):
        name = f"occupied_{status}_dwelling_K_h"
        result[f"{name}_per_day"] = totals[name] / days
        result[f"{name}_per_dwelling_day"] = ratio(totals[name], days * weighted_dwellings)
    result["occupied_mean_t_air_C"] = ratio(totals["occupied_temperature_dwelling_K_h"],
                                            totals["occupied_dwelling_h"])
    return result


def thermal_loads(stock, result):
    return {"HeatPump": result.hp + result.cool,
            "DistrictHeating": result.heat * stock.masks["DistrictHeating"],
            "Other": result.heat * stock.masks["Other"]}


def energy_totals(stock, physics, inputs):
    heat, hp, cool = physics.heat, physics.hp, physics.cool
    sum_energy = lambda watts, mask=1: float(watts.sum(axis=0) @ (stock.weight * mask) * WH_MWH)
    return dict(
        useful_heat_mwh_th=sum_energy(heat),
        hp_heating_mwh_e=sum_energy(hp),
        hp_cooling_mwh_e=sum_energy(cool),
        non_hvac_mwh_e=sum_energy(inputs.meter),
        dh_mwh_th=sum_energy(heat, stock.masks["DistrictHeating"]),
        fossil_mwh_th=sum_energy(heat, stock.raw_masks["Gas"] | stock.raw_masks["Oil"]),
        other_mwh_th=sum_energy(heat, stock.masks["Other"]),
        other_by_raw_heating_system={name: sum_energy(heat, mask)
                                     for name, mask in stock.raw_masks.items()},
        total_electric_mwh_e=sum_energy(hp + cool + inputs.meter),
    )


def period_totals(stock, result, inputs, pv):
    zeros = np.zeros_like(result.air)
    cold, hot = exposures(result.air, inputs.occupied)
    all_buildings = np.ones(len(stock.rows), dtype=bool)
    return dict(
        steps=len(pv),
        **energy_totals(stock, result, inputs),
        **{key: pv_quantities(stock, pv * coverage, result.hp + result.cool + inputs.meter)
           for key, coverage in COVERAGES.items()},
        comfort={name: comfort_totals(stock, result.air, inputs.occupied, cold, hot, mask, zeros)
                 for name, mask in dict(stock.masks, all=all_buildings).items()},
    )


def merge_totals(current, additional):
    """Merge additive annual accumulators and extrema over disjoint intervals."""
    for key, value in additional.items():
        if isinstance(value, dict):
            merge_totals(current.setdefault(key, {}), value)
        elif key not in current or current[key] is None:
            current[key] = value
        elif value is not None:
            if key.startswith("minimum_"):
                current[key] = min(current[key], value)
            elif key.startswith(("maximum_", "max_")) or "_peak_" in key:
                current[key] = max(current[key], value)
            else:
                current[key] += value


def format_period(stock, values):
    result = dict(values, days=values["steps"] / STEPS_DAY)
    for key in COVERAGES:
        result[key] = pv_rates(values[key])
    result["comfort"] = {
        key: comfort_rates(data, result["days"],
                           stock.dw_weight[stock.masks[key]].sum() if key != "all" else stock.dw_weight.sum())
        for key, data in values["comfort"].items()
    }
    return result


def warm_state(stock, replay, alpha=ALPHA):
    start = len(replay.weather) - 14 * STEPS_DAY
    n = len(stock.rows)
    state = ThermalState(np.full(n, 20.0), np.full(n, 20.0), np.zeros(n, dtype=bool))
    return simulate(stock, replay.weather, replay.inputs(start, len(replay.weather)),
                    start, state, alpha=alpha).final


def annual_baseline(stock, replay, *, observe_heat=None):
    weather = replay.weather
    state = warm_state(stock, replay)
    ends = {start + WEEK + RECOVERY for start in weather.weeks.values()}
    snapshots = {}
    months = {m: {} for m in range(1, 13)}
    annual_pv = np.zeros(len(stock.rows))
    boundaries = sorted({0, len(weather), *weather.weeks.values(), *ends,
                         *(i for i, t in enumerate(weather.starts) if t.day == 1 and t.hour == t.minute == 0),
                         *range(0, len(weather), WEEK)})
    for start, stop in zip(boundaries, boundaries[1:]):
        if start in weather.weeks.values() or start in ends:
            snapshots[start] = state
        inputs = replay.inputs(start, stop)
        result = simulate(stock, weather, inputs, start, state)
        if observe_heat is not None:
            observe_heat(result.heat)
        state = result.final
        pv = stock.pv(weather, start, stop)
        annual_pv += pv.sum(axis=0) * COVERAGES["pv_50"] * WH_MWH
        merge_totals(months[weather.starts[start].month], period_totals(stock, result, inputs, pv))
    snapshots[len(weather)] = state
    seasons = {"winter": (12, 1, 2), "spring": (3, 4, 5),
               "summer": (6, 7, 8), "autumn": (9, 10, 11)}
    periods = {}
    for key, season in dict(seasons, year=tuple(months)).items():
        period = {}
        for month in season:
            merge_totals(period, months[month])
        periods[key] = format_period(stock, period)
    annual = dict(monthly={str(m): format_period(stock, period) for m, period in months.items()},
                  seasonal={s: periods[s] for s in seasons}, total=periods["year"])
    return annual, snapshots, annual_pv


def baseline_replay_error(actual: ThermalState, expected: ThermalState) -> float:
    if not np.array_equal(actual.heating_on, expected.heating_on):
        raise AssertionError("weekly baseline did not replay the annual heating-season latch")
    return float(max(np.max(np.abs(actual.air - expected.air)),
                     np.max(np.abs(actual.mass - expected.mass))))


@dataclass(frozen=True)
class Branch:
    inputs: Inputs
    physics: Physics
    moves: list[Move]


def run_week(stock, replay, week, initial, arms=ARMS, alpha=ALPHA):
    start = replay.weather.weeks[week]
    stop = start + WEEK + RECOVERY
    base_inputs = replay.inputs(start, stop)
    pv = stock.pv(replay.weather, start, stop)
    branches = {}
    controls = {}

    for arm in arms:
        moves = []
        if arm == "baseline":
            inputs = base_inputs
        else:
            voluntary = arm == "voluntary_dual"
            if voluntary not in controls:
                controls[voluntary] = schedule_week(stock, replay, week, pv * COVERAGES["pv_50"], voluntary)
            change, moves = controls[voluntary]
            inputs = base_inputs.with_wet(change)
        result = simulate(stock, replay.weather, inputs, start, initial, arm=arm, season=week,
                          alpha=alpha, reference=branches["baseline"].physics if branches else None)
        branches[arm] = Branch(inputs, result, moves)
    return branches, pv


def weighted_quantile(values, weights, quantile):
    if not len(values):
        return 0.0
    order = np.argsort(values)
    cumulative = np.cumsum(weights[order])
    return float(values[order[np.searchsorted(cumulative, quantile * cumulative[-1])]])


def appliance_kpis(stock, moves, baseline_wet, wet, dry_load, pv):
    weights = np.array([stock.weight[move.building] for move in moves])
    delay = np.array([(move.dst - move.src) * DT_H for move in moves])
    kwh = np.array([move.kwh for move in moves])
    daytime = np.array([move.window == "daytime_pv" for move in moves], dtype=bool)
    slots = np.arange(len(wet)) % STEPS_DAY
    solar_slots = (slots >= 40) & (slots < 60)
    # Marginal PV use of the wet schedule with baseline dry load held fixed.
    loads = (dry_load + wet)[solar_slots]
    reference = (dry_load + baseline_wet)[solar_slots]
    solar_pv = pv[solar_slots]
    solar_delta = weighted_power(
        np.minimum(solar_pv, loads) - np.minimum(solar_pv, reference), stock.weight
    ).sum() * WH_KWH
    regional_generation = weighted_power(solar_pv, stock.weight)
    regional_delta = (regional_pv_absorption(regional_generation, weighted_power(loads, stock.weight))
                      - regional_pv_absorption(regional_generation, weighted_power(reference, stock.weight)))
    return dict(
        wet_kwh_shifted=kwh @ weights,
        daytime_pv_wet_kwh_shifted=kwh[daytime] @ weights[daytime],
        evening_deferral_wet_kwh_shifted=kwh[~daytime] @ weights[~daytime],
        daytime_private_wet_pv_gain_kwh=solar_delta,
        daytime_regional_wet_pv_gain_kwh=regional_delta.sum() * WH_KWH,
        chore_delay_median_h=weighted_quantile(delay, weights, 0.5),
        chore_delay_p90_h=weighted_quantile(delay, weights, 0.9),
        chore_delay_total_task_h=delay @ weights,
        moved_tasks=weights.sum(),
        wet_energy_balance_kwh=weighted_power(wet - baseline_wet, stock.weight).sum() * WH_KWH,
        by_device={name: sum(move.kwh * w for move, w in zip(moves, weights) if move.device == name)
                   for name in WET_DEVICES},
    )


def willingness_masks(stock, arm, branch, baseline):
    dwellings = stock.dwellings
    called = branch.physics.called[dwellings.building]
    if arm == "voluntary_dual":
        called = called & dwellings.accepts & ~stock.never & (stock.tolerance > 0)
    max_delta = np.max(np.abs(branch.physics.air[:WEEK] - baseline.physics.air[:WEEK]), axis=0)
    exceeded = (max_delta[dwellings.building] > stock.tolerance + 1e-9) & called
    unwilling = called & stock.never
    return called, unwilling, exceeded


def willingness(stock, arm, branch, baseline):
    weights = stock.weight[stock.dwellings.building]
    called, unwilling, exceeded = willingness_masks(stock, arm, branch, baseline)
    return dict(
        called_dwellings=weights @ called,
        called_never_evening_dwellings=weights @ unwilling,
        exceeded_tolerance_dwellings=weights @ exceeded,
        share_never_evening_called=ratio(weights @ unwilling, weights.sum()),
        share_exceeded_tolerance=ratio(weights @ exceeded, weights.sum()),
        share_any_violation=ratio(weights @ (unwilling | exceeded), weights.sum()),
        share_any_violation_among_called=ratio(weights @ (unwilling | exceeded), weights @ called),
    )


def power_kpis(power, base, unit, arm):
    slots = np.arange(WEEK) % STEPS_DAY
    peak = (slots >= 68) & (slots < 88)
    base_index = np.flatnonzero(peak)[base[peak].argmax()]
    first, last = (88, 88) if arm == "direct_5h" else (76, 80)
    restart = slots >= first
    restart_events = np.flatnonzero((slots >= first) & (slots <= last))
    return {
        f"energy_mwh_{unit}": power.sum() * WH_MWH,
        f"energy_change_mwh_{unit}": (power - base).sum() * WH_MWH,
        f"daily_peak_mw_{unit}": power.max() / 1e6,
        f"evening_peak_mw_{unit}": power[peak].max() / 1e6,
        f"evening_peak_reduction_mw_{unit}": (base[peak].max() - power[peak].max()) / 1e6,
        f"shed_at_baseline_evening_peak_mw_{unit}": (base[base_index] - power[base_index]) / 1e6,
        f"peak_shed_mw_{unit}": (base[peak] - power[peak]).max() / 1e6,
        f"restart_peak_mw_{unit}": power[restart].max() / 1e6,
        f"restart_first_slot_peak_mw_{unit}": power[slots == first].max() / 1e6,
        f"restart_max_15min_ramp_mw_{unit}": (
            power[restart_events] - power[restart_events - 1]).max() / 1e6,
        f"restart_uplift_mw_{unit}": (power[restart] - base[restart]).max() / 1e6,
    }


def weekly_kpis(stock, arm, branch, baseline, pv):
    physics, reference = branch.physics, baseline.physics
    loads, refs = thermal_loads(stock, physics), thermal_loads(stock, reference)
    load = physics.hp + physics.cool + branch.inputs.meter
    load0 = reference.hp + reference.cool + baseline.inputs.meter
    air = physics.air[:WEEK]
    home = branch.inputs.occupied[:WEEK]
    delta = air - reference.air[:WEEK]
    cold, hot = exposures(air, home)
    all_buildings = np.ones(len(stock.rows), dtype=bool)
    comfort = {name: comfort_rates(
        comfort_totals(stock, air, home, cold, hot, mask, delta), 7, stock.dw_weight[mask].sum())
        for name, mask in dict(stock.masks, all=all_buildings).items()}
    kpis = dict(
        HeatPump=power_kpis(weighted_power(loads["HeatPump"][:WEEK], stock.weight),
                           weighted_power(refs["HeatPump"][:WEEK], stock.weight), "e", arm),
        DistrictHeating=power_kpis(weighted_power(loads["DistrictHeating"][:WEEK], stock.weight),
                                  weighted_power(refs["DistrictHeating"][:WEEK], stock.weight), "th", arm),
        Other={"raw_heating_system": {
            name: dict(power_kpis(weighted_power(physics.heat[:WEEK], stock.weight * mask),
                                  weighted_power(reference.heat[:WEEK], stock.weight * mask), "th", arm),
                       **comfort_rates(comfort_totals(stock, air, home, cold, hot, mask, delta),
                                       7, stock.dw_weight[mask].sum()))
            for name, mask in stock.raw_masks.items()},
            **power_kpis(weighted_power(loads["Other"][:WEEK], stock.weight),
                         weighted_power(refs["Other"][:WEEK], stock.weight), "th", arm)},
        total_electric=power_kpis(weighted_power(load[:WEEK], stock.weight),
                                  weighted_power(load0[:WEEK], stock.weight), "e", arm),
        appliances=appliance_kpis(stock, branch.moves, baseline.inputs.wet, branch.inputs.wet,
                                  load0 - baseline.inputs.wet, pv * COVERAGES["pv_50"]),
        comfort=comfort,
        willingness_violations=willingness(stock, arm, branch, baseline),
    )
    for key, watts in (("heating", physics.hp), ("cooling", physics.cool)):
        kpis["HeatPump"][f"{key}_mwh_e"] = weighted_power(watts[:WEEK], stock.weight).sum() * WH_MWH
    kpis["total_electric"]["non_hvac_mwh_e"] = weighted_power(branch.inputs.meter[:WEEK],
                                                             stock.weight).sum() * WH_MWH
    for name, coverage in COVERAGES.items():
        power = pv[:WEEK] * coverage
        savings = pv_quantities(stock, power, load0[:WEEK])
        current = pv_rates(pv_quantities(stock, power, load[:WEEK]))
        generation = weighted_power(power, stock.weight)
        current["delta_E_reg_mwh"] = (
            regional_pv_absorption(generation, weighted_power(load[:WEEK], stock.weight))
            - regional_pv_absorption(generation, weighted_power(load0[:WEEK], stock.weight))
        ).sum() * WH_MWH
        current["grid_net_import_savings_mwh"] = (
            savings["grid_net_import_mwh"] - current["grid_net_import_mwh"])
        current["grid_net_import_peak_reduction_mw"] = (
            savings["grid_net_import_peak_mw"] - current["grid_net_import_peak_mw"])
        kpis[name] = current
    tail = slice(WEEK, WEEK + RECOVERY)
    kpis["recovery_48h"] = {
        "hp_mwh_e": weighted_power(loads["HeatPump"][tail], stock.weight).sum() * WH_MWH,
        "dh_mwh_th": weighted_power(loads["DistrictHeating"][tail], stock.weight).sum() * WH_MWH,
        "other_mwh_th": weighted_power(loads["Other"][tail], stock.weight).sum() * WH_MWH,
        "total_electric_mwh_e": weighted_power(load[tail], stock.weight).sum() * WH_MWH,
        "total_electric_change_mwh_e": weighted_power((load - load0)[tail], stock.weight).sum() * WH_MWH,
        "wet_mwh_e": weighted_power(branch.inputs.wet[tail], stock.weight).sum() * WH_MWH,
        "max_final_air_delta_K": np.max(np.abs(physics.final[0] - reference.final[0])),
        "max_final_mass_delta_K": np.max(np.abs(physics.final[1] - reference.final[1])),
    }
    return kpis


def number_series(values, places):
    rounded = np.round(values, places).tolist()
    return [int(value) if value.is_integer() else value for value in rounded]


def week_timeseries(stock, branch, pv, weather, start):
    p, inputs = branch.physics, branch.inputs
    sl = slice(start, start + WEEK)
    output = dict(
        timestamps=[t.isoformat(timespec="minutes") for t in weather.starts[sl]],
        t_out_C=number_series(weather.outdoor[sl], 2),
    )
    powers = {
        "hp_elec_mw": p.hp,
        "cool_elec_mw": p.cool,
        "non_hvac_mw": inputs.meter,
        "wet_mw": inputs.wet,
        "total_elec_mw": p.hp + p.cool + inputs.meter,
        "pv_50_mw": pv * COVERAGES["pv_50"],
        "pv_70_mw": pv * COVERAGES["pv_70"],
        "dh_th_mw": p.heat * stock.masks["DistrictHeating"],
        "other_th_mw": p.heat * stock.masks["Other"],
    }
    for field, power in powers.items():
        output[field] = number_series(weighted_power(power[:WEEK], stock.weight) / 1e6, 4)
    for suffix, carrier in zip(("hp", "dh", "other"), CARRIERS):
        weights = stock.dw_weight * stock.masks[carrier]
        result = weighted_power(p.air[:WEEK], weights)
        output[f"mean_t_air_{suffix}"] = number_series(result / weights.sum() if weights.any() else result, 3)
    return output


def dr_potential(stock, baseline, staggered):
    """Signed energy changes over the study clock windows, in regional MWh."""
    def regional_mw(watts):
        return weighted_power(watts[:WEEK], stock.weight) / 1e6

    h_base = regional_mw(baseline.physics.hp) + regional_mw(baseline.physics.cool)
    h_stag = regional_mw(staggered.physics.hp) + regional_mw(staggered.physics.cool)
    w_base = regional_mw(baseline.inputs.wet)
    w_stag = regional_mw(staggered.inputs.wet)
    slots = np.arange(WEEK) % STEPS_DAY

    def energy(delta, first, stop):
        return DT_H * delta[(slots >= first) & (slots < stop)].sum()

    hp_shed = energy(h_base - h_stag, 68, 88)
    wet_shed = energy(w_base - w_stag, 68, 88)
    hp_add = energy(h_stag - h_base, 52, 60)
    wet_add = energy(w_stag - w_base, 40, 60)
    return dict(hp_evening_shed_mwh=hp_shed, wet_evening_shed_mwh=wet_shed,
                hp_daytime_add_mwh=hp_add, wet_daytime_add_mwh=wet_add,
                evening_total_shed_mwh=hp_shed + wet_shed, daytime_total_add_mwh=hp_add + wet_add)


def lv95_to_wgs84(x, y):
    """Swisstopo's approximate projection conversion, returning lat/lon."""
    e = (x - 2_600_000) / 1e6
    n = (y - 1_200_000) / 1e6
    lon = 2.6779094 + 4.728982 * e + 0.791484 * e * n + 0.1306 * e * n**2 - 0.0436 * e**3
    lat = 16.9023892 + 3.238272 * n - 0.270978 * e**2 - 0.002528 * n**2 - 0.0447 * e**2 * n - 0.0140 * n**3
    return round(lat * 100 / 36, 6), round(lon * 100 / 36, 6)


DISTRICT_SOURCE = (
    "https://www.lausanne.ch/.binaryData/website/path/lausanne/officiel/statistique/quartiers/"
    "cartes-thematiques/contentAutogenerated/autogeneratedContainer/col1/01/linkList/0/"
    "websitedownload/00_Quartiers-et-sous-secteurs-statistiques.2018-01-18-15-45-07.pdf"
)
# Representative points in the 17 urban statistical districts for nearest
# sampled-building selection. The HERUS frame also extends outside the city.
DISTRICT_ANCHORS = {
    "Centre": (46.520, 6.633),
    "Maupas / Valency": (46.527, 6.615),
    "Sébeillon / Malley": (46.524, 6.605),
    "Montoie / Bourdonnette": (46.516, 6.602),
    "Montriond / Cour": (46.513, 6.619),
    "Sous-Gare / Ouchy": (46.511, 6.628),
    "Montchoisi": (46.510, 6.637),
    "Florimont / Chissiez": (46.515, 6.646),
    "Mousquines / Bellevue": (46.519, 6.651),
    "Vallon / Béthusy": (46.525, 6.642),
    "Chailly / Rovéréaz": (46.530, 6.657),
    "Sallaz / Vennes / Séchaud": (46.544, 6.655),
    "Sauvabelin": (46.535, 6.638),
    "Borde / Bellevaux": (46.539, 6.632),
    "Vinet / Pontaise": (46.530, 6.628),
    "Bossons / Blécherette": (46.542, 6.614),
    "Beaulieu / Grey / Boisy": (46.534, 6.618),
}


def stratum(row):
    return tuple(row[key] for key in STRATUM_FIELDS)


def building_metrics(stock, branches):
    baseline = branches["baseline"].physics
    metrics = {}
    for arm, branch in branches.items():
        p = branch.physics
        delta = p.air[:WEEK] - baseline.air[:WEEK]
        cold, hot = exposures(p.air[:WEEK], branch.inputs.occupied[:WEEK])
        hot_28 = np.maximum(p.air[:WEEK] - 28.0, 0.0) * branch.inputs.occupied[:WEEK] * DT_H
        cold_20 = np.maximum(20.0 - p.air[:WEEK], 0.0) * branch.inputs.occupied[:WEEK] * DT_H
        home = branch.inputs.occupied[:WEEK]
        metrics[arm] = dict(
            hp_heating_kwh_e=p.hp[:WEEK].sum(axis=0) * WH_KWH,
            hp_cooling_kwh_e=p.cool[:WEEK].sum(axis=0) * WH_KWH,
            dh_kwh_th=p.heat[:WEEK].sum(axis=0) * WH_KWH * stock.masks["DistrictHeating"],
            other_kwh_th=p.heat[:WEEK].sum(axis=0) * WH_KWH * stock.masks["Other"],
            occupied_cold_K_h_per_dw=cold.sum(axis=0) / stock.dwellings.count,
            occupied_cold_20_K_h_per_dw=cold_20.sum(axis=0) / stock.dwellings.count,
            occupied_hot_K_h_per_dw=hot.sum(axis=0) / stock.dwellings.count,
            occupied_hot_28_K_h_per_dw=hot_28.sum(axis=0) / stock.dwellings.count,
            min_t_air_C=p.air[:WEEK].min(axis=0),
            max_t_air_C=p.air[:WEEK].max(axis=0),
            max_drop_K=np.maximum(0.0, -delta.min(axis=0)),
            max_rise_K=np.maximum(0.0, delta.max(axis=0)),
            occupied_h_per_dw=home.sum(axis=0) * DT_H / stock.dwellings.count,
            wet_kwh_shifted=np.bincount([m.building for m in branch.moves],
                                        weights=[m.kwh for m in branch.moves], minlength=len(stock.rows)),
        )
    return metrics


def building_table(stock, metrics, annual_pv):
    rows = []
    fields = ("egid", "grid_x", "grid_y", "dwelling_class", "raw_heating_system",
              "heatingSystem", "pvAdopted", "mass_class", "emitter_kind", "is_new_build", "w_h")
    for i, row in enumerate(stock.rows):
        lat, lon = lv95_to_wgs84(row["x"], row["y"])
        rows.append(dict(
            {key: row[key] for key in fields},
            lat=lat, lon=lon, dwellings=row["dwelling_count"], era=row["construction_era"],
            area_m2=row["area_m2"], area_source=row.get("area_source", ""),
            area_roof_solar_m2=row["area_roof_solar_m2"],
            roof_solar_source=row.get("roof_solar_source", ""),
            sector=row.get("sector", ""), renovationState=row.get("renovationState", "NotRenovated"),
            pv_orientation=ORIENTATIONS[stock.orientation[i]] if row["pvAdopted"] else None,
            installed_kwp_50=stock.roof_kwp[i] * COVERAGES["pv_50"],
            installed_kwp_70=stock.roof_kwp[i] * COVERAGES["pv_70"],
            pv_50_annual_mwh=annual_pv[i],
            location_tier=LOCATION_BY_COMMUNE[str(row["id_city"])],
            **{week: {arm: {key: result[i] for key, result in data.items()}
                      for arm, data in metrics[week].items()} for week in ("winter", "summer")},
        ))
    return rows


def winter_peak_shed(stock, winter):
    """Active-window mean evening shedding per building (kW_e for HP/wet, kW_th for DH/Other)."""
    base = thermal_loads(stock, winter["baseline"].physics)
    stagger = thermal_loads(stock, winter["direct_2h_staggered"].physics)
    stop5 = thermal_loads(stock, winter["direct_5h"].physics)
    slots = np.arange(WEEK) % STEPS_DAY
    stag_window = (slots >= 68) & (slots < 80)   # 17:00–20:00 active staggered shed window
    ev_window = (slots >= 68) & (slots < 88)     # 17:00–22:00 full evening peak window
    result = {
        carrier: (base[carrier][:WEEK][stag_window] - stagger[carrier][:WEEK][stag_window]).mean(axis=0) / 1000
        for carrier in CARRIERS
    }
    result["HeatPump_5h"] = (base["HeatPump"][:WEEK][ev_window] - stop5["HeatPump"][:WEEK][ev_window]).mean(axis=0) / 1000
    base_wet = winter["baseline"].inputs.wet[:WEEK]
    dr_wet = winter["direct_2h_staggered"].inputs.wet[:WEEK]
    result["wet_evening_kw"] = (base_wet[ev_window] - dr_wet[ev_window]).mean(axis=0) / 1000
    return result


def summer_peak_shed(stock, summer):
    """Active-window mean cooling power shed per building, in electrical kW."""
    base = summer["baseline"].physics
    stagger = summer["direct_2h_staggered"].physics
    slots = np.arange(WEEK) % STEPS_DAY
    stag_window = (slots >= 68) & (slots < 80)
    return (base.cool[:WEEK][stag_window] - stagger.cool[:WEEK][stag_window]).mean(axis=0) / 1000.0


def spatial_grids(stock, population, metrics, winter, summer, annual_pv, *,
                  allow_factorized_fallback: bool = False):
    sample_index = {r["egid"]: i for i, r in enumerate(stock.rows)}
    fallback_enabled = allow_factorized_fallback or any(
        row.get("sampling_component") in {COUPLED_EXISTING, TRANSFERRED_DESIGN} for row in stock.rows
    )
    groups = defaultdict(list)
    thermal_groups = defaultdict(list)
    pv_groups = defaultdict(list)
    for i, row in enumerate(stock.rows):
        key = stratum(row)
        groups[key].append(i)
        if fallback_enabled:
            thermal_groups[key[:3]].append(i)
            pv_groups[key[:2] + key[3:]].append(i)
    shed = winter_peak_shed(stock, winter)
    values = np.column_stack((
        shed["HeatPump"], shed["DistrictHeating"], shed["Other"],
        metrics["winter"]["direct_5h"]["occupied_cold_K_h_per_dw"],
        metrics["summer"]["baseline"]["occupied_hot_K_h_per_dw"],
        metrics["summer"]["baseline"]["occupied_hot_28_K_h_per_dw"],
        annual_pv,
        shed["HeatPump_5h"],
        shed["wet_evening_kw"],
        metrics["winter"]["direct_2h_staggered"]["wet_kwh_shifted"],
        metrics["winter"]["voluntary_dual"]["wet_kwh_shifted"],
        metrics["winter"]["direct_2h_staggered"]["occupied_cold_K_h_per_dw"],
        summer_peak_shed(stock, summer),
        metrics["summer"]["direct_2h_staggered"]["occupied_hot_28_K_h_per_dw"],
    ))

    # Per-building power/PV/wet-shift, per-dwelling comfort, for cells with little
    # or no sample support. The known frame supplies the exact cell mix.
    def weighted_means(indices):
        return np.r_[
            np.average(values[indices, :3], axis=0, weights=stock.weight[indices]),
            np.average(values[indices, 3:6], axis=0, weights=stock.dw_weight[indices]),
            np.average(values[indices, 6:11], axis=0, weights=stock.weight[indices]),
            np.average(values[indices, 11], weights=stock.dw_weight[indices]),
            np.average(values[indices, 12], weights=stock.weight[indices]),
            np.average(values[indices, 13], weights=stock.dw_weight[indices]),
        ]

    means = {key: weighted_means(indices) for key, indices in groups.items()}
    fallback_means = {}
    cells = defaultdict(list)
    for row in population:
        cells[row["grid_x"], row["grid_y"]].append(row)
    output = []
    for (gx, gy), rows in sorted(cells.items()):
        n = len(rows)
        dwellings = sum(r["dwelling_count"] for r in rows)
        estimates = np.zeros(values.shape[1])
        observed = []
        unresolved = 0
        fallback_imputed = 0
        for row in rows:
            if (index := sample_index.get(row["egid"])) is not None:
                prediction = values[index]
                observed.append(row["egid"])
            else:
                key = stratum(row)
                prediction = means.get(key)
                if prediction is None and fallback_enabled:
                    if key not in fallback_means:
                        thermal = thermal_groups.get(key[:3])
                        pv = pv_groups.get(key[:2] + key[3:])
                        fallback_means[key] = None
                        if thermal and pv:
                            fallback = weighted_means(thermal)
                            fallback[6] = np.average(annual_pv[pv], weights=stock.weight[pv])
                            fallback_means[key] = fallback
                    prediction = fallback_means[key]
                    fallback_imputed += prediction is not None
            if prediction is None:
                unresolved += 1
                continue
            dw = row["dwelling_count"]
            estimates += prediction * [1, 1, 1, dw, dw, dw, 1, 1, 1, 1, 1, dw, 1, dw]
        x, y = gx * 250 + 125, gy * 250 + 125
        lat, lon = lv95_to_wgs84(x, y)
        output.append(dict(
            grid_x=gx, grid_y=gy, x=x, y=y, lat=lat, lon=lon,
            n_buildings=n, n_dwellings=dwellings, sampled_egids=sorted(observed),
            hp_share=sum(r["heatingSystem"] == "HeatPump" for r in rows) / n,
            dh_share=sum(r["heatingSystem"] == "DistrictHeating" for r in rows) / n,
            pv_share=sum(r["pvAdopted"] for r in rows) / n,
            renovated_share=sum(r.get("renovationState") in {"LR", "HR"} for r in rows) / n,
            lr_share=sum(r.get("renovationState") == "LR" for r in rows) / n,
            hr_share=sum(r.get("renovationState") == "HR" for r in rows) / n,
            new_share=sum(r["is_new_build"] for r in rows) / n,
            winter_peak_shed_kw=estimates[0] if not unresolved else None,
            winter_dh_peak_shed_kw_th=estimates[1] if not unresolved else None,
            winter_other_peak_shed_kw_th=estimates[2] if not unresolved else None,
            winter_cold_kh_per_dw=estimates[3] / dwellings if not unresolved else None,
            summer_overheat_kh_per_dw=estimates[4] / dwellings if not unresolved else None,
            summer_overheat_28_kh_per_dw=estimates[5] / dwellings if not unresolved else None,
            pv_50_annual_mwh=estimates[6] if not unresolved else None,
            winter_hp_shed_5h_kw=estimates[7] if not unresolved else None,
            wet_evening_shed_kw=estimates[8] if not unresolved else None,
            wet_shifted_kwh_week=estimates[9] if not unresolved else None,
            wet_shifted_voluntary_kwh_week=estimates[10] if not unresolved else None,
            winter_cold_staggered_kh_per_dw=estimates[11] / dwellings if not unresolved else None,
            n_without_stratum_estimate=unresolved,
            summer_peak_shed_kw=estimates[12] if not unresolved else None,
            summer_overheat_28_staggered_kh_per_dw=estimates[13] / dwellings if not unresolved else None,
            n_fallback_imputed=fallback_imputed,
        ))
    return output


def equity_table(stock, weeks):
    groups = defaultdict(list)
    for i, row in enumerate(stock.rows):
        groups[stratum(row)].append(i)
    output = []
    for key, indices in sorted(groups.items()):
        entity = dict(zip(STRATUM_FIELDS, key))
        weights = stock.weight[indices]
        dwelling_weights = stock.dw_weight[indices]
        carrier = entity["heatingSystem"]
        unit = "e" if carrier == "HeatPump" else "th"
        building_mask = np.isin(stock.dwellings.building, indices)
        dw_index = stock.dwellings.building[building_mask]
        dw_weight = stock.weight[dw_index]
        never = stock.never[building_mask]
        tolerance = stock.tolerance[building_mask]
        actions = {}
        for week, (branches, pv) in weeks.items():
            base = branches["baseline"].physics
            base_load = thermal_loads(stock, base)[carrier][:WEEK, indices]
            records = {}
            for arm, branch in branches.items():
                p = branch.physics
                air = p.air[:WEEK, indices]
                cold, hot = exposures(air, branch.inputs.occupied[:WEEK, indices])
                hot_28 = np.maximum(air - 28.0, 0.0) * branch.inputs.occupied[:WEEK, indices] * DT_H
                load = thermal_loads(stock, p)[carrier][:WEEK, indices]
                total = (p.hp + p.cool + branch.inputs.meter)[:WEEK, indices]
                called = p.called[dw_index]
                if arm == "voluntary_dual":
                    called = (called & stock.dwellings.accepts[building_mask] & ~never & (tolerance > 0))
                departure = np.abs(p.air[:WEEK, dw_index] - base.air[:WEEK, dw_index]).max(axis=0)
                violates = called & (never | (departure > tolerance + 1e-9))
                moves = np.array([m.kwh * stock.weight[m.building] for m in branch.moves if m.building in indices])
                record = power_kpis(weighted_power(load, weights), weighted_power(base_load, weights), unit, arm)
                records[arm] = dict(
                    record,
                    cold_K_h_per_dw_day=(cold.sum(axis=0) @ weights) / (7 * dwelling_weights.sum()),
                    hot_K_h_per_dw_day=(hot.sum(axis=0) @ weights) / (7 * dwelling_weights.sum()),
                    hot_28_K_h_per_dw_day=(hot_28.sum(axis=0) @ weights) / (7 * dwelling_weights.sum()),
                    wet_kwh_shifted=moves.sum(),
                    chore_delay_h_per_dw=sum((m.dst - m.src) * DT_H * stock.weight[m.building]
                                             for m in branch.moves if m.building in indices) / dwelling_weights.sum(),
                    share_called=(dw_weight @ called) / dwelling_weights.sum(),
                    share_willingness_violation=(dw_weight @ violates) / dwelling_weights.sum(),
                    private_pv_50_self_consumed_mwh=weighted_power(
                        np.minimum(pv[:WEEK, indices] * COVERAGES["pv_50"], total), weights).sum() * WH_MWH,
                )
            actions[week] = records
        output.append(dict(entity, n_sampled=len(indices), weighted_buildings=weights.sum(),
                           weighted_dwellings=dwelling_weights.sum(), weeks=actions))
    return output


def location_equity(stock, population, weeks, metrics):
    """Exact frame counts and HT-weighted outcomes by STALAN2012 and native class."""
    def domain(row):
        return LOCATION_BY_COMMUNE[str(row["id_city"])], row["class"]

    frame_groups = defaultdict(list)
    for row in population:
        frame_groups[domain(row)].append(row)
    sample_groups = defaultdict(list)
    for i, row in enumerate(stock.rows):
        sample_groups[domain(row)].append(i)

    output = []
    dw_building = stock.dwellings.building
    for tier in STALAN2012:
        for kind in ("SFH", "MFH"):
            frame = frame_groups[tier, kind]
            indices = sample_groups[tier, kind]
            dw_mask = np.isin(dw_building, indices)
            weights = stock.weight[indices]
            dwelling_weights = stock.dw_weight[indices]
            weighted_dwellings = dwelling_weights.sum()
            row = {
                "location_tier": tier, "class": kind,
                "pop_buildings": len(frame),
                "pop_dwellings": sum(r["dwelling_count"] for r in frame),
                "pop_hp_buildings": sum(r["heatingSystem"] == "HeatPump" for r in frame),
                "pop_pv_buildings": sum(r["pvAdopted"] for r in frame),
                "n_sampled_buildings": len(indices),
                "n_sampled_dwellings": int(dw_mask.sum()),
                "weighted_buildings": weights.sum(),
                "weighted_dwellings": weighted_dwellings,
                "thin_support": len(indices) < 10,
                "weeks": {},
            }
            dw_weights = stock.weight[dw_building[dw_mask]]
            for week, (branches, _) in weeks.items():
                arms = {}
                for arm, branch in branches.items():
                    result = metrics[week][arm]
                    cold = result["occupied_cold_K_h_per_dw"][indices] @ dwelling_weights
                    hot = result["occupied_hot_28_K_h_per_dw"][indices] @ dwelling_weights
                    _, unwilling, exceeded = willingness_masks(stock, arm, branch, branches["baseline"])
                    violations = dw_weights @ (unwilling | exceeded)[dw_mask]
                    wet = result["wet_kwh_shifted"][indices] @ weights
                    delay = sum((move.dst - move.src) * DT_H * stock.weight[move.building]
                                for move in branch.moves if move.building in indices)
                    arms[arm] = dict(
                        occupied_cold_dwelling_K_h=cold,
                        occupied_hot_28_dwelling_K_h=hot,
                        willingness_violation_dwellings=violations,
                        wet_kwh_shifted=wet,
                        chore_delay_total_task_h=delay,
                        cold_K_h_per_dw_day=ratio(cold, 7 * weighted_dwellings),
                        hot_28_K_h_per_dw_day=ratio(hot, 7 * weighted_dwellings),
                        share_willingness_violation=ratio(violations, weighted_dwellings),
                        wet_kwh_shifted_per_dw=ratio(wet, weighted_dwellings),
                        chore_delay_h_per_dw=ratio(delay, weighted_dwellings),
                    )
                row["weeks"][week] = arms
            output.append(row)
    return output


def inspector_roster(stock, table, metrics):
    """Select district examples and extremes, then cover remaining strata."""
    selected = {}
    stratum_keys = [stratum(row) for row in stock.rows]
    winter = metrics["winter"]["direct_5h"]["occupied_cold_K_h_per_dw"]
    summer = metrics["summer"]["baseline"]["occupied_hot_K_h_per_dw"]
    for metric, reason in ((winter, "top_winter_cold"), (summer, "top_summer_overheating")):
        for index in sorted(range(len(table)), key=lambda i: (-metric[i], table[i]["egid"]))[:5]:
            selected.setdefault(index, []).append(reason)
    lat = np.array([r["lat"] for r in table])
    lon = np.array([r["lon"] for r in table])
    for district, (y, x) in DISTRICT_ANCHORS.items():
        distance = np.hypot((lat - y) * 111_100, (lon - x) * 76_400)
        closest = distance.min()
        # A reduced fixture can omit all buildings in a district's vicinity.
        candidates = np.flatnonzero(distance <= min(600, closest + 150))
        if len(candidates):
            covered = {stratum_keys[i] for i in selected}
            chosen = min(candidates, key=lambda i: (
                i not in selected and stratum_keys[i] in covered, distance[i], table[i]["egid"]))
            selected.setdefault(chosen, []).append(f"near_district:{district}")
    covered = {stratum_keys[i] for i in selected}
    for i, key in enumerate(stratum_keys):
        if key not in covered:
            selected.setdefault(i, []).append("stratum")
            covered.add(key)
    for i in range(len(table)):
        if len(selected) >= 36:
            break
        selected.setdefault(i, ["additional_sample"])
    return selected


def inspector_records(stock, table, metrics, weeks, snapshots, weather):
    roster = inspector_roster(stock, table, metrics)
    output = {}
    building_fields = ("egid", "heatingSystem", "raw_heating_system", "dwelling_class",
                       "is_new_build", "pvAdopted", "grid_x", "grid_y")
    for i, reasons in roster.items():
        data = {}
        for week, (branches, pv) in weeks.items():
            start = weather.weeks[week]
            arms = {}
            for arm, branch in branches.items():
                p, sequence = branch.physics, branch.inputs
                arms[arm] = dict(
                    t_air_C=number_series(p.air[:WEEK, i], 2),
                    t_mass_C=number_series(p.mass[:WEEK, i], 2),
                    heat_th_kw=number_series(p.heat[:WEEK, i] / 1000, 3),
                    cool_th_kw=number_series(p.cool[:WEEK, i] * stock.cool_cop[i] / 1000, 3),
                    hp_elec_kw=number_series(p.hp[:WEEK, i] / 1000, 3),
                    cool_elec_kw=number_series(p.cool[:WEEK, i] / 1000, 3),
                    dh_th_kw=number_series(p.heat[:WEEK, i] * stock.masks["DistrictHeating"][i] / 1000, 3),
                    other_th_kw=number_series(p.heat[:WEEK, i] * stock.masks["Other"][i] / 1000, 3),
                    non_hvac_kw=number_series(sequence.meter[:WEEK, i] / 1000, 3),
                    wet_kw=number_series(sequence.wet[:WEEK, i] / 1000, 3),
                    pv_50_kw=number_series(pv[:WEEK, i] * COVERAGES["pv_50"] / 1000, 3),
                    pv_70_kw=number_series(pv[:WEEK, i] * COVERAGES["pv_70"] / 1000, 3),
                    occupied=sequence.occupied[:WEEK, i].tolist(),
                    blinds_on=p.blinds[:WEEK, i].astype(np.uint8).tolist(),
                )
            initial = snapshots[start]
            data[week] = dict(initial_t_air_C=initial.air[i], initial_t_mass_C=initial.mass[i],
                              initial_heating_on=bool(initial.heating_on[i]), arms=arms)
        output[table[i]["egid"]] = dict(
            {field: table[i][field] for field in building_fields}, selection=reasons, weeks=data)
    egids = list(output)
    return ({k: output[k] for k in egids[:36]}, {k: output[k] for k in egids[36:]})


def sensitivity_summary(stock, branches, pv):
    base = branches["baseline"]
    return {arm: weekly_kpis(stock, arm, branch, base, pv) for arm, branch in branches.items()}


def run_study(args):
    started = perf_counter()
    sample = load_sample(args.sample_csv, args.limit)
    provenance = {key: str(getattr(args, key)) for key in (
        "sample_csv", "herus_root", "epw", "solar_csv", "appliance_root",
        "survey_csv", "raw_survey_csv", "crosswalk_csv", "wfh_twins_dir",
    ) if getattr(args, key) is not None}
    provenance["weather_label"] = getattr(args, "weather_label", DEFAULT_WEATHER_LABEL)
    weather_summary = getattr(args, "weather_summary_json", None)
    if weather_summary is not None:
        provenance["weather_summary"] = json.loads(weather_summary.read_text(encoding="utf-8"))
    components = Counter(row["sampling_component"] for row in sample if row.get("sampling_component"))
    if components:
        provenance["sampling_design"] = dict(components)
    population = load_herus_population(args.herus_root, growth=args.growth,
                                      scenario=args.scenario, herus_seed=args.herus_seed)
    frame = {r["egid"]: r for r in population}
    for row in sample:
        original = frame[row["egid"]]
        if stratum(row) != stratum(original) or any(row[k] != original[k] for k in
                                                   ("grid_x", "grid_y", "dwelling_count")):
            raise ValueError(f"sample and HERUS frame disagree for EGID {row['egid']}")
        row.update(id_city=original["id_city"], **{"class": original["class"]})
    weather = load_weather(args.epw, args.solar_csv)
    survey, housing, apertures, survey_rows = load_survey(args.survey_csv, args.raw_survey_csv, args.crosswalk_csv)
    pools = {season: load_profiles(args.appliance_root, season) for season in ("winter", "spring")}
    dwellings = assign_dwellings(sample, pools, survey, housing)
    donor_clusters = pools["winter"].gmm_clusters
    if donor_clusters != pools["spring"].gmm_clusters:
        raise ValueError("seasonal appliance pools disagree on donor clusters")
    if args.wfh_twins_dir is not None:
        pools = {season: append_wfh_twins(pool, load_profiles(args.wfh_twins_dir, season))
                 for season, pool in pools.items()}
    dwellings, occupancy_meta = assign_wfh_twins(sample, dwellings, donor_clusters, args.wfh_target_share)
    stock = Stock(sample, dwellings, apertures)
    replay = Replay.build(weather, pools, dwellings, args.weekend_enabled)
    occupancy_meta["realized_weekday_daytime_presence_09_17"] = replay.weekday_daytime_presence(stock.weight)
    print(f"Loaded {len(sample)} sampled buildings, {int(dwellings.count.sum())} sampled dwellings, "
          f"{len(population)} population buildings in {perf_counter() - started:.2f}s", flush=True)
    stage = perf_counter()
    annual, snapshots, annual_pv = annual_baseline(stock, replay)
    annual_seconds = perf_counter() - stage
    print(f"Annual baseline {len(weather):,} steps in {annual_seconds:.2f}s. "
          f"2R2C parity air {stock.parity['t_air_K']:.2e} K, mass {stock.parity['t_mass_K']:.2e} K",
          flush=True)
    stage = perf_counter()
    full_weeks = {}
    weeks = {}
    metrics = {}
    max_replay_error = 0.0
    for week, start in weather.weeks.items():
        branches, pv = run_week(stock, replay, week, snapshots[start])
        expected = snapshots[start + WEEK + RECOVERY]
        replay_error = baseline_replay_error(branches["baseline"].physics.final, expected)
        if replay_error >= 1e-9:
            raise AssertionError(f"{week} baseline did not replay the annual states")
        max_replay_error = max(max_replay_error, replay_error)
        summary = sensitivity_summary(stock, branches, pv)
        weeks[week] = dict(
            start=weather.starts[start].isoformat(timespec="minutes"),
            stop_exclusive=weather.starts[start + WEEK].isoformat(timespec="minutes"),
            recovery_stop_exclusive=(weather.starts[start + WEEK + RECOVERY - 1]
                                     + timedelta(seconds=DT_S)).isoformat(timespec="minutes"),
            mean_t_out_C=weather.outdoor[start:start + WEEK].mean(),
            dr_potential=dr_potential(stock, branches["baseline"], branches["direct_2h_staggered"]),
            arms={arm: dict(kpis=summary[arm],
                            timeseries_15min=week_timeseries(stock, branch, pv, weather, start))
                  for arm, branch in branches.items()},
        )
        metrics[week] = building_metrics(stock, branches)
        full_weeks[week] = branches, pv

    alpha_arms = ("baseline", "direct_2h_staggered", "direct_5h")
    winter_start = weather.weeks["winter"]
    alpha_reports = {}
    for alpha in (0.0, ALPHA, 1.0):
        if alpha == ALPHA:
            alpha_reports[str(alpha)] = {arm: weeks["winter"]["arms"][arm]["kpis"] for arm in alpha_arms}
        else:
            seed = simulate(stock, weather, replay.inputs(0, winter_start), 0,
                            warm_state(stock, replay, alpha), alpha=alpha).final
            reports = run_week(stock, replay, "winter", seed, alpha_arms, alpha)
            alpha_reports[str(alpha)] = sensitivity_summary(stock, *reports)

    spring_start = weather.weeks["spring"]
    alternative = Replay.build(weather, pools, dwellings, not args.weekend_enabled)
    # Hold the boundary states fixed so the spring comparison is a weekend
    # presence intervention on the same initial conditions and paired traces.
    alternative_week = run_week(stock, alternative, "spring", snapshots[spring_start])
    weekend = {
        str(args.weekend_enabled).lower(): {arm: data["kpis"] for arm, data in weeks["spring"]["arms"].items()},
        str(not args.weekend_enabled).lower(): sensitivity_summary(stock, *alternative_week),
    }
    weekend_gain = {
        arm: {key: weekend["true"][arm]["appliances"][key] - weekend["false"][arm]["appliances"][key]
              for key in ("daytime_pv_wet_kwh_shifted", "daytime_private_wet_pv_gain_kwh",
                          "daytime_regional_wet_pv_gain_kwh")}
        for arm in ARMS
    }
    sensitivities = dict(
        alpha_winter=alpha_reports,
        weekend_spring=dict(weekend, enabled_minus_disabled=weekend_gain),
        pv_coverage={name: {week: {arm: result["kpis"][name] for arm, result in data["arms"].items()}
                            for week, data in weeks.items()} for name in COVERAGES},
    )
    table = building_table(stock, metrics, annual_pv)
    inspector, supplemental = inspector_records(stock, table, metrics, full_weeks, snapshots, weather)
    grids = spatial_grids(stock, population, metrics, full_weeks["winter"][0], full_weeks["summer"][0], annual_pv,
                          allow_factorized_fallback=getattr(args, "allow_factorized_fallback", False))
    equity = equity_table(stock, full_weeks)
    locations = location_equity(stock, population, full_weeks, metrics)
    meta = dict(
        schema_version=1, scenario=f"HERUS 2050 {args.growth} {args.scenario} seed {args.herus_seed}",
        **occupancy_meta,
        run_timestamp_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        sample_buildings=len(sample), sample_dwellings=int(dwellings.count.sum()),
        population_buildings=len(population), population_dwellings=sum(r["dwelling_count"] for r in population),
        weighted_buildings=stock.weight.sum(), weighted_dwellings=stock.dw_weight.sum(),
        survey_rows=survey_rows, survey_housing_matched_rows=sum(len(rows) for rows in survey.values()),
        appliance_trajectories_per_season={name: len(pool.keys) for name, pool in pools.items()},
        time_step_minutes=15, annual_steps=len(weather), evaluation_steps=WEEK, recovery_steps=RECOVERY,
        annual_runtime_s=annual_seconds, weeks_and_reporting_runtime_s=perf_counter() - stage,
        propagator_parity=stock.parity, annual_week_final_replay_max_error_K=float(max_replay_error),
        alpha=ALPHA, weekend_enabled=args.weekend_enabled, pv_coverages=COVERAGES,
        provenance=provenance,
        assumptions=dict(
            thermal="ISO 13790 split-loss 2R2C, one thermal zone per building",
            equipment=PRIORS.version,
            heating="WCC proportional terminal, 20 C room target and 24.3 K times UA capacity",
            era_outlier_repair="Observed ERA below 20 m²/dwelling uses 0.85 × floors × footprint when the "
                               "estimate is at least 25 m²/dwelling. Otherwise use the inventory class × period "
                               "median among buildings with at least 25 m²/dwelling, then class median or "
                               "dwelling-class proxy. Dwelling counts are preserved.",
            renovation_coupling="REAL LR and HR reduce excess specific heat loss above 0.83 W/(m²·K) "
                                "by 20% and 65%, respectively. NotRenovated uses the raw era loss.",
            heating_season="Causal circular 48 h outdoor mean with an effective H/A-based per-building "
                           "Heizgrenze (12.5–15.5°C base, ±1.5°C EGID spread, ±0.5 K hysteresis). "
                           "Heating is permitted when latched on and outdoor temperature is below Heizgrenze + 2 K, "
                           "or when the room is below 19.3°C and outdoors is below 18°C.",
            cop_model=COP.cop_model, cop_calibration={"outdoor_C": 2, "supply_C": 45, "cop": 3},
            heating_cop_bounds=[1.8, 5.5],
            cooling="HeatPump only, production cooling-node split, sampled capacity and cooling COP, 26 C baseline",
            solar_aperture={"unshaded_ERA_fractions": apertures, "urban_transmission": DEFAULT_SHADING_FACTORS["Urban"],
                            "irradiance_column": "facade_mean_w_m2"},
            blinds={"indoor_above_C": 24, "facade_above_W_m2": 200, "transmission": 0.30},
            ventilation={"full_occupancy_ACH": EVENING_VENTILATION_ACH, "ceiling_m": 2.5,
                         "loss_Wh_m3_K": 0.33, "hours": "17:00–22:00", "node": "air",
                         "description": "Incremental occupied-evening airing, scaled by occupied dwelling "
                                        "fraction and retained in production after the paired ablation."},
            weather_clock="EPW local standard time, hourly weather and solar held for four intervals",
            behavior_clock="Civil clock labels and weekdays projected onto the EPW standard-time grid",
            weekday_daytime_presence="Annual HT-weighted fraction of occupied dwelling intervals, "
                                      "weekdays 09:00–17:00 on the study clock.",
            location_equity="Swiss Federal Statistical Office STALAN2012 by id_city and HERUS native class. "
                            "Frame counts are exact. Outcome totals and dwelling denominators use HT weights.",
            year_replay="21-day weekday-preserving blocks, winter Nov–Mar and spring Apr–Oct. "
                        "Exact winter/spring evaluation and tail traces, weekday-aligned spring proxy in summer.",
            summer_selection="Maximum mean dry-bulb temperature over rolling seven whole days",
            initialization="14 December days before the annual start. Alpha sensitivity runs its own warmup. "
                           "Spring weekend comparison uses the same annual boundary state.",
            gains="Colleague private appliance sensible gains plus 90 W per present household-equivalent. "
                  "A shifted private wet circuit adds half of its power change to the indoor sensible gains.",
            voluntary_accept_prob="P(heating always or sometimes) * P(evening mostly or sometime)",
            hems_consent="Raw survey consent to HEMS on at least one wet device. The voluntary arm requires "
                         "voluntary acceptance and HEMS consent for every automated wet device in a move.",
            wet_delay_tolerance="Device-specific raw survey answers binned to 1, 4 or 24 h, 1 h for unknown. "
                                "Only whole private cycles and awake starts. Shared and fixed laundry stay locked.",
            willingness="Weighted unique dwellings with an evening HVAC call. Tolerance measured as maximum "
                        "absolute indoor departure from the paired baseline during the seven-day week.",
            comfort="End-of-step indoor temperature times the number of occupied dwellings at interval start. "
                    "Cold below 19 C and hot above 26 C.",
            pv_sizing="Adopted only. PV50 uses suitable solar roof area × 0.10 kWp/m² and PV70 uses "
                      "× 0.14 kWp/m². Three EGID-hashed orientations (south, southwest and east-west) "
                      "proxy roof orientation because the regional roof summary omits tilt and azimuth. "
                      "Coverage changes accounting, with schedules fixed.",
            pv_private="Sum of per-building coincident PV and electric load. Self-sufficiency uses PV-owner load.",
            pv_regional="Min of HT-expanded PV and HT-expanded total electric load at each interval. "
                        "Delta relative to the matched no-DR arm. Net import is the positive regional deficit.",
            peak_reporting="Evening 17:00–22:00. Restart peak 19:00–24:00 for both 2h arms, "
                           "22:00–24:00 for 5h. Restart ramp is the maximum 15-min increase "
                           "from 19:00 through 20:00 (2h arms) or at 22:00 (5h). Carrier-specific units.",
            spatial="Known population shares by building. Unsampled building estimates from matching study strata. "
                    "Winter staggered HVAC shed is the mean over 17:00–20:00. "
                    "Summer cooling shed uses the same active window. Winter cold uses direct_5h and "
                    "direct_2h_staggered. Summer overheating uses baseline and direct_2h_staggered. "
                    "Winter HVAC shed in kW_e is HP-only. For empty strata with fallback enabled, "
                    "thermal, comfort and appliance estimates pool by heating system across PV adoption, "
                    "and PV estimates pool by adoption across heating systems within the same dwelling "
                    "class and stock vintage.",
            district_inspection="Sampled buildings close to approximate reference points in 17 urban districts, "
                                "prioritizing representation of additional strata.",
            inspectors="36 curated primary buildings. Supplemental buildings cover strata outside the primary roster.",
            inspector_flags="blinds_on uses 1 for deployed and 0 for retracted. Occupied is a dwelling count.",
            swisstopo_lv95_to_wgs84=SWISSTOPO, district_source=DISTRICT_SOURCE,
        ),
    )
    return dict(meta=meta, annual_baseline=annual, weeks=weeks, sensitivities=sensitivities,
                equity=equity, location_equity=locations, spatial_grids=grids, buildings_table=table,
                inspector_buildings=inspector,
                inspector_buildings_supplemental=supplemental)


def json_numbers(value):
    """Round scalar metrics while preserving full precision in parity checks."""
    if isinstance(value, dict):
        return {key: json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_numbers(item) if isinstance(item, (dict, list)) else item for item in value]
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return float(f"{value:.10g}")
    return value


def flatten(row, prefix=""):
    output = {}
    for key, value in row.items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            output.update(flatten(value, name))
        elif isinstance(value, list):
            output[name] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            output[name] = value
    return output


def write_csv(path, rows):
    rows = [flatten(row) for row in rows]
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def write_bundle(bundle, out):
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".regional-480-", dir=out) as directory:
        staging = Path(directory)
        provenance = bundle["meta"]["provenance"]
        bundle = json_numbers(bundle)
        bundle["meta"]["provenance"] = provenance
        target = staging / "dashboard_data.json"
        with target.open("w", encoding="utf-8") as stream:
            # Bulk encoding keeps the inspector arrays inexpensive to serialize.
            stream.write(json.dumps(bundle, allow_nan=False, ensure_ascii=False, separators=(",", ":")))
            stream.write("\n")
        compressed_path = staging / "dashboard_data.json.gz"
        with target.open("rb") as source, gzip.open(compressed_path, "wb", compresslevel=7) as compressed:
            shutil.copyfileobj(source, compressed)
        write_bundle_csvs(bundle, staging)
        for path in sorted(staging.iterdir()):
            if path != target:
                path.replace(out / path.name)
        target.replace(out / target.name)


def write_bundle_csvs(bundle, out):
    annual = bundle["annual_baseline"]
    write_csv(out / "annual_baseline.csv", [dict(period_type=kind, period=key, **record)
              for kind in ("monthly", "seasonal") for key, record in annual[kind].items()]
              + [dict(period_type="annual", period="year", **annual["total"])])
    arm_kpis, timeseries = [], []
    for week, data in bundle["weeks"].items():
        for arm, result in data["arms"].items():
            arm_kpis.append(dict(week=week, arm=arm, **result["kpis"]))
            columns = result["timeseries_15min"]
            timeseries.extend(dict(week=week, arm=arm, **dict(zip(columns, values)))
                              for values in zip(*columns.values(), strict=True))
    write_csv(out / "weekly_kpis.csv", arm_kpis)
    write_csv(out / "weekly_timeseries_15min.csv", timeseries)
    write_csv(out / "spatial_grids.csv", bundle["spatial_grids"])
    write_csv(out / "buildings_table.csv", bundle["buildings_table"])
    write_csv(out / "equity.csv", bundle["equity"])


def add_study_input_arguments(parser):
    parser.add_argument("--sample-csv", type=Path, default=OUTPUT / "herus_480_sample.csv")
    parser.add_argument("--epw", type=Path, default=EPW)
    parser.add_argument("--solar-csv", type=Path, default=OUTPUT / "lausanne_solar_8760h.csv")
    parser.add_argument("--appliance-root", type=Path, default=APPLIANCE_ROOT)
    parser.add_argument("--survey-csv", type=Path, default=SURVEY)
    parser.add_argument("--raw-survey-csv", type=Path, default=RAW_SURVEY)
    parser.add_argument("--crosswalk-csv", type=Path, default=CROSSWALK)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    parser.add_argument("--limit", type=int, help="optional smaller stratified subset for smoke runs")
    parser.add_argument("--weekend-enabled", action=argparse.BooleanOptionalAction, default=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_study_input_arguments(parser)
    parser.add_argument("--allow-factorized-fallback", action="store_true")
    parser.add_argument("--weather-label", default=DEFAULT_WEATHER_LABEL)
    parser.add_argument("--weather-summary-json", type=Path)
    parser.add_argument("--herus-root", type=Path, default=Path("HERUS_ABM_data"))
    parser.add_argument("--growth", choices=("1pct", "2pct"), default="1pct")
    parser.add_argument("--scenario", choices=("TE", "M1M2M3"), default="M1M2M3")
    parser.add_argument("--herus-seed", type=int, default=20000)
    parser.add_argument("--wfh-twins-dir", type=Path, help="paired cluster-0 weekday appliance profiles")
    parser.add_argument("--wfh-target-share", type=float, help="HT-weighted target share of cluster-0 dwellings")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if (args.wfh_twins_dir is None) != (args.wfh_target_share is None):
        parser.error("--wfh-twins-dir and --wfh-target-share must be supplied together")
    if args.wfh_target_share is not None and not 0.0 <= args.wfh_target_share <= 1.0:
        parser.error("--wfh-target-share must be between 0 and 1")
    started = perf_counter()
    bundle = run_study(args)
    write_bundle(bundle, args.output_dir)
    total = bundle["annual_baseline"]["total"]
    winter = bundle["weeks"]["winter"]["arms"]
    spring = bundle["weeks"]["spring"]["arms"]
    print(f"Annual HP heat {total['hp_heating_mwh_e']:,.1f} MWh_e, "
          f"cooling {total['hp_cooling_mwh_e']:,.1f} MWh_e, "
          f"DH {total['dh_mwh_th']:,.1f} MWh_th, PV50 {total['pv_50']['generation_mwh']:,.1f} MWh")
    print("Winter HP restart peaks "
          f"{winter['direct_2h_sync']['kpis']['HeatPump']['restart_peak_mw_e']:.2f} MW_e synchronized, "
          f"{winter['direct_2h_staggered']['kpis']['HeatPump']['restart_peak_mw_e']:.2f} MW_e staggered. "
          "Spring staggered regional absorption gain at PV50 "
          f"{spring['direct_2h_staggered']['kpis']['pv_50']['delta_E_reg_mwh']:+.2f} MWh")
    print("Winter HP maximum 15-minute restart ramps "
          f"{winter['direct_2h_sync']['kpis']['HeatPump']['restart_max_15min_ramp_mw_e']:.2f} MW_e synchronized, "
          f"{winter['direct_2h_staggered']['kpis']['HeatPump']['restart_max_15min_ramp_mw_e']:.2f} MW_e staggered")
    print(f"Wrote {args.output_dir} in {perf_counter() - started:.2f}s", flush=True)


if __name__ == "__main__":
    main()
