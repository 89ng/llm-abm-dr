"""Equipment inputs. Only the optional source sync reads the reference checkout."""
from __future__ import annotations

import ast
from collections.abc import Mapping
import hashlib
from types import MappingProxyType
from dataclasses import dataclass, fields, replace
from functools import cached_property
import json
import math
from pathlib import Path

import numpy as np

from ._defaults import DEFAULTS


def _inspect(root):
    # Evaluate the trusted modules' constant declarations only. No imports,
    # fitted artifacts, pandas or Python bytecode in the reference tree.
    directory = Path(root) / "household_simulator" / "engine"
    scope = {"np": np}
    for name in ("config", "appliance_simulation", "energy_load_simulation"):
        path = directory / f"{name}.py"
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        tree.body = [node for node in tree.body
                     if isinstance(node, (ast.Assign, ast.AnnAssign, ast.For))
                     or isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)]
        exec(compile(tree, str(path), "exec"), scope)
    return {k: v for k, v in scope.items() if k.isupper() and k not in
            {"RANDOM_SEED", "HOURS_18", "HOURS_24", "SOCIO_FEATURES"}}


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(map(_freeze, value))
    if isinstance(value, (set, frozenset)):
        return frozenset(value)
    return value


def _plain(value):
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return list(map(_plain, value))
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    return value


def _convert(old, new, key):
    if isinstance(old, dict):
        if not isinstance(new, Mapping):
            raise ValueError(key)
        out = old.copy()
        for k, value in new.items():
            if old and isinstance(next(iter(old)), int):
                k = int(k)
            if k not in old:
                raise ValueError(f"Unknown key {key}.{k}")
            out[k] = _convert(old[k], value, f"{key}.{k}")
        return out
    if isinstance(old, (tuple, list, set)):
        if not isinstance(new, (list, tuple, set, frozenset)):
            raise ValueError(key)
        if isinstance(old, tuple) and len(old) != len(new) and not (
                key.startswith("WET_APPLIANCE_PROGRAM_MIX.") and isinstance(old[0], dict)
                or key == "SMALL_KITCHEN_DAYTIME_WINDOWS" and isinstance(old[0], tuple)
                or key == "COOKING_STOVE_OVEN_TIMING_MODES"):
            raise ValueError(key)
        items = list(old)
        return type(old)(_convert(items[min(i, len(items)-1)], x, key) for i, x in enumerate(new))
    if isinstance(old, (str, bool)):
        if type(old) != type(new):
            raise ValueError(key)
    elif isinstance(new, bool) or not isinstance(new, (float, int)) or not math.isfinite(new):
        raise ValueError(key)
    elif new < 0 and key not in ("LIGHTING_TWILIGHT_LOW_ELEVATION_DEG",
                                 "LIGHTING_LOCATION_LATITUDE_DEG", "LIGHTING_TWILIGHT_HIGH_ELEVATION_DEG"):
        raise ValueError(key)
    elif ("probability" in key.lower() or "fraction" in key) and new > 1:
        raise ValueError(key)
    return new


@dataclass(frozen=True)
class ApplianceParameters:
    """Field names match the simulator. Nested JSON objects merge by key."""
    ACTIVITY_COLS: Mapping
    SLEEP_COL: str
    OCCUPANCY_COL: str
    APPLIANCE_COUNT_COLS: tuple
    APPLIANCE_USAGE_COLS: tuple
    APPLIANCE_SHORT_TO_COUNT: Mapping
    APPLIANCE_SHORT_TO_USAGE: Mapping
    ACTIVITY_APPLIANCE_MAP: Mapping
    EXPECTED_HOURS: Mapping
    USAGE_LEVEL_TO_DAILY_MEAN: Mapping
    DISHWASHER_USAGE_LEVEL_TO_DAILY_MEAN: Mapping
    COOKING_USAGE_LEVEL_TO_DAILY_MEAN: Mapping
    OVEN_USAGE_LEVEL_TO_DAILY_MEAN: Mapping
    DEFAULT_ACTIVITY_ALLOWED_HOURS: Mapping
    TV_DAYTIME_HOURS: frozenset
    TV_EVENING_HOURS: frozenset
    TV_DAILY_SESSION_RANGE: tuple
    TV_SESSION_CONTINUE_PROBABILITY: float
    TV_NONWORKING_DAYTIME_WEIGHT_MULTIPLIER: float
    TV_NONWORKING_DAYTIME_SESSION_PROBABILITY: float
    PC_DAILY_SESSION_RANGE: tuple
    PC_SESSION_DURATION_HOURS: tuple
    PC_NONWORKING_DAYTIME_WEIGHT_MULTIPLIER: float
    TIME_STEP_MINUTES: int
    INTERVALS_PER_HOUR: int
    INTERVAL_HOURS: float
    APPLIANCE_EFFECTIVE_POWER_W: Mapping
    APPLIANCE_POWER_ALIAS: Mapping
    SHARED_LAUNDRY_APPLIANCES: frozenset
    WET_LOAD_APPLIANCES: frozenset
    DR_WILLINGNESS_SIMULATED_PREDICTOR_COLS: tuple
    EXCLUDED_LOAD_APPLIANCES: frozenset
    OCCUPANCY_GATED_LOAD_APPLIANCES: frozenset
    APPLIANCE_EFFECTIVE_POWER_RANGE_W: Mapping
    DESKTOP_LAPTOP_WORKING_USE_MULTIPLIER_RANGE: tuple
    DESKTOP_LAPTOP_DAYTIME_MULTI_DEVICE_HOURS: frozenset
    DESKTOP_LAPTOP_DAYTIME_TWO_DEVICE_PROBABILITY: float
    DEVICE_CHARGER_LOAD_RANGE_KW: tuple
    DEVICE_CHARGER_NOISE: float
    EXTERNAL_MONITOR_OWNERSHIP_PROBABILITY: float
    EXTERNAL_MONITOR_POWER_RANGE_KW: tuple
    SET_TOP_BOX_OWNERSHIP_PROBABILITY: float
    SET_TOP_BOX_STANDBY_POWER_RANGE_KW: tuple
    SET_TOP_BOX_ACTIVE_POWER_RANGE_KW: tuple
    TV_SECOND_DEVICE_PROBABILITY_BY_MEMBERS: Mapping
    SHORT_USE_APPLIANCES: Mapping
    EVENT_DURATION_APPLIANCES: Mapping
    SHORT_USE_APPLIANCE_POWER_RANGE_W: Mapping
    CYCLE_APPLIANCES: Mapping
    DISHWASHER_PROGRAM_MIX: Mapping
    DISHWASHER_EVENT_ENERGY_RANGE_KWH: Mapping
    WET_APPLIANCE_PROGRAM_MIX: Mapping
    DRYER_TRANSFER_DELAY_MINUTES: int
    DISHWASHER_AFTER_COOKING_DELAY_RANGE_MINUTES: tuple
    COOKING_STOVE_OVEN_GAP_MINUTES: tuple
    COOKING_STOVE_OVEN_TIMING_MODES: tuple
    CYCLE_PHASE_PROFILES: Mapping
    MISC_BASE_LOAD_W: int
    MISC_BASE_LOAD_RANGE_W: tuple
    MISC_BASE_HALF_HOUR_NOISE: float
    MISC_BASE_DIURNAL_AMPLITUDE: float
    ENABLE_DAYTIME_MISC_LOAD: bool
    DAYTIME_MISC_LOAD_MEAN_KW: float
    DAYTIME_MISC_LOAD_RANGE_KW: tuple
    DAYTIME_MISC_START_HOUR: int
    DAYTIME_MISC_END_HOUR: int
    DAYTIME_MISC_RAMP_HOURS: float
    DAYTIME_MISC_OCCUPIED_MULTIPLIER: float
    DAYTIME_MISC_UNOCCUPIED_MULTIPLIER: float
    DAYTIME_MISC_SLEEPING_MULTIPLIER: float
    DAYTIME_MISC_NOISE: float
    ENABLE_OCCUPANCY_TRANSITION_JITTER: bool
    OCCUPANCY_TRANSITION_JITTER_MINUTES: int
    ENABLE_ACTIVITY_EVENT_START_JITTER: bool
    ACTIVITY_EVENT_START_JITTER_MINUTES: int
    ENABLE_SMALL_KITCHEN_PLUG_EVENTS: bool
    SMALL_KITCHEN_EVENT_ENERGY_RANGE_KWH: tuple
    SMALL_KITCHEN_EVENT_DURATION_MINUTES: int
    SMALL_KITCHEN_EVENT_PROBABILITY_BY_MEMBERS: Mapping
    SMALL_KITCHEN_EVENT_COUNT_WEIGHTS_BY_MEMBERS: Mapping
    SMALL_KITCHEN_DAYTIME_WINDOWS: tuple
    SMALL_KITCHEN_COOKING_OVERLAP_WEIGHT: float
    REFRIGERATOR_HALF_HOUR_NOISE: float
    REFRIGERATOR_DIURNAL_AMPLITUDE: float
    REFRIGERATOR_INCLUDED_IN_CALIBRATED_BASE: bool
    CALIBRATED_BASE_REFRIGERATOR_SHARE_RANGE: tuple
    LIGHTING_POWER_PER_ROOM_RANGE_W: tuple
    LIGHTING_USE_DAYLIGHT_PROXY: bool
    LIGHTING_LOCATION_LATITUDE_DEG: float
    LIGHTING_SIMULATION_MONTH: int
    LIGHTING_DARK_PROBABILITY: float
    LIGHTING_DAYLIGHT_PROBABILITY: float
    LIGHTING_TWILIGHT_LOW_ELEVATION_DEG: float
    LIGHTING_TWILIGHT_HIGH_ELEVATION_DEG: float
    ELECTRIC_STOVE_EVENT_ENERGY_BY_MEMBERS_KWH: Mapping
    OVEN_LONG_EVENT_PROBABILITY: float
    OVEN_LONG_EVENT_DURATION_RANGE_MINUTES: tuple
    OVEN_EFFECTIVE_POWER_RANGE_KW: tuple
    OVEN_EVENT_ENERGY_BOUNDS_KWH: Mapping
    CYCLE_EVENT_ENERGY_RANGE_KWH: Mapping
    APARTMENT_BASE_LOAD_BY_MEMBERS_KW: Mapping
    HOUSE_BASE_LOAD_BY_MEMBERS_KW: Mapping
    APPLIANCE_TO_ACTIVITY: Mapping
    TV_EVENING_WEIGHT: float
    TV_EXTRA_SESSION_THRESHOLD: float
    TV_EXTRA_SESSION_PROBABILITY: float
    REFRIGERATOR_DUTY_RANGE: tuple
    REFRIGERATOR_PERIOD_RANGE: tuple
    EXTRA_REFRIGERATOR_MEAN_POWER_RANGE_KW: tuple
    ENABLE_EXTRA_REFRIGERATORS: bool
    ENABLE_VACUUM: bool
    ENABLE_AIR_CONDITIONER: bool
    MISC_BASE_PHASE: float
    REFRIGERATOR_PHASE: float
    MISC_BASE_MIN_MULTIPLIER: float
    LIGHTING_FALLBACK: tuple
    base_sensible_fraction: float
    wet_sensible_fraction: float

    @classmethod
    def default(cls):
        from copy import deepcopy
        return cls(**deepcopy(DEFAULTS))

    @classmethod
    def from_simulator_package(cls, simulator_root):
        return cls.default().with_overrides(_inspect(simulator_root))

    def with_overrides(self, mapping):
        if not isinstance(mapping, dict):
            raise ValueError("Overrides must be a JSON object")
        changes = {}
        for name, value in mapping.items():
            key = name if name in DEFAULTS else name.upper()
            if key not in DEFAULTS:
                raise ValueError(f"Unknown parameter {name}")
            current = _convert(DEFAULTS[key], getattr(self, key), key)
            if isinstance(current, (tuple, set, list)) and not current:
                current = DEFAULTS[key]
            changes[key] = _convert(current, value, key)
        # Mirror the aliases made by the source .update() calls.
        for key in ("CYCLE_APPLIANCES", "CYCLE_PHASE_PROFILES", "WET_APPLIANCE_PROGRAM_MIX",
                    "CYCLE_EVENT_ENERGY_RANGE_KWH"):
            supplied = mapping.get(key, mapping.get(key.lower(), {}))
            for name in ("washer", "dryer"):
                if name in supplied and "shared_" + name not in supplied:
                    changes[key]["shared_" + name] = changes[key][name]
        return replace(self, **changes)

    @classmethod
    def from_json(cls, path):
        return cls.default().with_overrides(json.loads(Path(path).read_text()))

    def _resolved(self):
        return {f.name: _plain(getattr(self, f.name)) for f in fields(self)}

    def __reduce__(self):
        # MappingProxyType itself cannot cross a process boundary.
        return type(self), tuple(self._resolved().values())

    def sha256(self):
        payload = {"version": 1, "parameters": self._resolved()}
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def to_json(self, path):
        Path(path).write_text(json.dumps(self._resolved(), indent=2, allow_nan=False) + "\n")

    def __post_init__(self):
        for field in fields(self):
            k = field.name
            value = getattr(self, k)
            value = _convert(DEFAULTS[k], value, k)
            object.__setattr__(self, k, _freeze(value))
            if (isinstance(value, tuple) and len(value) == 2
                    and isinstance(value[0], (int, float)) and value[0] > value[1]):
                raise ValueError(k)
        if (self.TIME_STEP_MINUTES, self.INTERVALS_PER_HOUR, self.INTERVAL_HOURS) != (15, 4, .25):
            raise ValueError("Only 15-minute models are supported")
        if not (isinstance(self.LIGHTING_SIMULATION_MONTH, int)
                and 1 <= self.LIGHTING_SIMULATION_MONTH <= 12 and abs(self.LIGHTING_LOCATION_LATITUDE_DEG) <= 90
                and max(self.LIGHTING_FALLBACK) <= 1 and
                self.LIGHTING_TWILIGHT_HIGH_ELEVATION_DEG > self.LIGHTING_TWILIGHT_LOW_ELEVATION_DEG
                and self.CALIBRATED_BASE_REFRIGERATOR_SHARE_RANGE[1] <= 1):
            raise ValueError("Invalid daylight or refrigerator configuration")
        for bounds in (self.TV_DAILY_SESSION_RANGE, self.PC_DAILY_SESSION_RANGE,
                       self.PC_SESSION_DURATION_HOURS, self.REFRIGERATOR_PERIOD_RANGE):
            if any(type(x) is not int or x < 1 for x in bounds):
                raise ValueError("Session lengths, counts and cycling periods must be positive integers")
        for hours in (*self.DEFAULT_ACTIVITY_ALLOWED_HOURS.values(), self.TV_DAYTIME_HOURS,
                      self.TV_EVENING_HOURS, self.DESKTOP_LAPTOP_DAYTIME_MULTI_DEVICE_HOURS):
            if not hours <= set(range(24)):
                raise ValueError("Invalid hour")
        for a, b, _ in self.SMALL_KITCHEN_DAYTIME_WINDOWS:
            if not a < b <= 24:
                raise ValueError("Invalid kitchen window")
        if not self.DAYTIME_MISC_START_HOUR < self.DAYTIME_MISC_END_HOUR <= 24:
            raise ValueError("Invalid daytime window")
        for _, _, low, high in (*self.CYCLE_APPLIANCES.values(), self.DISHWASHER_PROGRAM_MIX["express"],
                                self.DISHWASHER_PROGRAM_MIX["normal"]):
            if not 0 < low <= high:
                raise ValueError("Invalid cycle duration")
        for table in self.APARTMENT_BASE_LOAD_BY_MEMBERS_KW, self.HOUSE_BASE_LOAD_BY_MEMBERS_KW:
            for s in table.values():
                if not s["q1"] <= s["median"] <= s["q3"] or s["q1"] == s["q3"]:
                    raise ValueError("Invalid base-load triangular distribution")
        for programs in self.WET_APPLIANCE_PROGRAM_MIX.values():
            if programs and not math.isclose(sum(x["probability"] for x in programs), 1):
                raise ValueError("Program probabilities must sum to one")
            for x in programs:
                if any(x[k][0] > x[k][1] for k in ("duration", "energy")) or x["duration"][0] <= 0:
                    raise ValueError("Invalid wet program")
        for table in (self.DISHWASHER_EVENT_ENERGY_RANGE_KWH, self.CYCLE_EVENT_ENERGY_RANGE_KWH,
                      self.ELECTRIC_STOVE_EVENT_ENERGY_BY_MEMBERS_KWH, self.OVEN_EVENT_ENERGY_BOUNDS_KWH,
                      self.EVENT_DURATION_APPLIANCES, self.APPLIANCE_EFFECTIVE_POWER_RANGE_W,
                      self.SHORT_USE_APPLIANCE_POWER_RANGE_W):
            if any(lo > hi for lo, hi in table.values()):
                raise ValueError("Invalid range")
        for counts, weights in self.SMALL_KITCHEN_EVENT_COUNT_WEIGHTS_BY_MEMBERS.values():
            if (not counts or len(counts) != len(weights) or sum(weights) <= 0
                    or any(type(x) is not int or x < 1 for x in counts)):
                raise ValueError("Invalid kitchen weights")
        for seq in self.CYCLE_PHASE_PROFILES.values():
            if not seq or min(seq) <= 0:
                raise ValueError("Invalid cycle phase")
        if not self.COOKING_STOVE_OVEN_TIMING_MODES or not set(self.COOKING_STOVE_OVEN_TIMING_MODES) <= set(
                DEFAULTS["COOKING_STOVE_OVEN_TIMING_MODES"]):
            raise ValueError("Invalid cooking mode")

    @cached_property
    def lighting(self):
        # A bytes-backed array cannot have its writeable flag re-enabled.
        return np.frombuffer(np.asarray(self._lighting(), dtype=float).tobytes(), dtype=float)

    def _lighting(self):
        h = np.arange(96) / 4
        if not self.LIGHTING_USE_DAYLIGHT_PROXY:
            return np.asarray(self.LIGHTING_FALLBACK)[np.searchsorted([6, 8, 17, 23], h, side="right")]
        day = (15, 46, 74, 105, 135, 166, 196, 227, 258, 288, 319, 349)[self.LIGHTING_SIMULATION_MONTH - 1]
        lat = np.radians(self.LIGHTING_LOCATION_LATITUDE_DEG)
        dec = np.radians(23.44 * np.sin(2 * np.pi * (284 + day) / 365))
        elevation = np.degrees(np.arcsin(np.clip(np.sin(lat)*np.sin(dec) +
            np.cos(lat)*np.cos(dec)*np.cos(np.radians(15*(h-12))), -1, 1)))
        low = self.LIGHTING_TWILIGHT_LOW_ELEVATION_DEG
        daylight = np.clip((elevation-low)/(self.LIGHTING_TWILIGHT_HIGH_ELEVATION_DEG-low), 0, 1)
        return self.LIGHTING_DAYLIGHT_PROBABILITY + (1-daylight)*(
            self.LIGHTING_DARK_PROBABILITY-self.LIGHTING_DAYLIGHT_PROBABILITY)
