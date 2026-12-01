"""Run the Lausanne P0 baseline validation against the staged Swiss benchmarks."""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from copy import copy
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from ..thermal.solar_gains import FACADE_AZIMUTHS_DEG, facade_irradiance_W_m2
from . import regional_480 as a3
from .ablation_audit import STAGES, stage_rows
from .herus_sampler import assign_proxy_thermal_parameters, era_per_dwelling_medians, stratified_sample
from .weekend_scenario import apply_weekend_daytime_presence

ZURICH = ZoneInfo("Europe/Zurich")
UTC = timezone.utc
FIRST_DAY = date(2024, 1, 1)
END_DAY = date(2025, 1, 1)
WARMUP = 14 * a3.STEPS_DAY
HINDCAST_STEPS = (END_DAY - FIRST_DAY).days * a3.STEPS_DAY
CLOSURE_MWH = 1e-6
N_SAMPLE = 480
SEED = 2024
HERUS = Path("HERUS_ABM_data")
INVENTORY = HERUS / "UrbanTwin HERUS ABM input/synthetic_buildings_final_growth1pct.csv"
SNAPSHOT = HERUS / "Urban Twin HERUS ABM output/growth_1pct"
POPSYNTH = Path("PopSynth-main/PopSynth-main/validation/results")
RESEARCH = Path("outputs/thermal_parameter_audit_2026-10-17/swiss_research")
CARRIERS = dict(heat_pump="HeatPump", electric="DirectElectric", district_heating="DistrictHeating",
                gas_boiler="Gas", oil_boiler="Oil", wood="Wood")
CLASSES = {
    "C": "Construction / accounting closure",
    "S": "Shared-source / model-to-model diagnostic",
    "I": "Independent measurement on matched boundary",
    "P": "Plausibility envelope / scenario counterfactual / transfer diagnostic",
}
SEASONS = {"winter_djf": (12, 1, 2), "summer_jja": (6, 7, 8), "annual_all": tuple(range(1, 13))}
PROTOCOLS = {"fig9_1h_cut_2h_rest": (1, 2), "fig10_2h_cut_4h_rest": (2, 4)}
# Undynamized VDEW H0 base shapes, from demandlib's selp_series.csv:
# weekday profile and equal Saturday/Sunday mix, using interval starts.
H0_SHAPES = {
    "winter_djf": {"weekday": (25.436805, 1.773855), "weekend": (24.955222, 1.677422)},
    "summer_jja": {"weekday": (21.193557, 1.455295), "weekend": (20.661961, 1.608683)},
}
VINTAGES = dict(zip(
    ("Avant 1919", "1919–1945", "1946–1960", "1961–1970", "1971–1980", "1981–1990",
     "1991–2000", "2001–2005", "2006–2010", "2011–2024", "2025–2050"),
    (1918, 1945, 1960, 1970, 1980, 1990, 2000, 2005, 2010, 2024, 2050), strict=True,
))


def evidence(cls, status="diagnostic", **values):
    """Class and status apply to every field in this metric record unless overridden."""
    return {"class": cls, "status": status, **values}


def compare(cls, modeled, observed, *, pct=None, absolute=None, score=True):
    error = None if modeled is None or observed is None else modeled - observed
    signed_pct = 100 * error / observed if error is not None and observed else None
    status = "diagnostic"
    if error is None:
        status = "inconclusive"
    elif score and (pct is not None or absolute is not None):
        within = abs(error) <= absolute if absolute is not None else (
            signed_pct is not None and abs(signed_pct) <= pct
        )
        status = "pass" if within else "investigate"
    tolerance = {"relative_pct": pct} if pct is not None else (
        {"absolute": absolute} if absolute is not None else None
    )
    return evidence(cls, status, modeled=modeled, observed=observed,
                    signed_error=error, signed_error_pct=signed_pct, tolerance=tolerance)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def number(value):
    return float(value) if value not in (None, "") else None


def commissioning_date(value):
    if value in (None, "", "No PV"):
        return None
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"expected YYYY-MM-DD commissioning date, got {value!r}")
    return parsed


def exposure_fraction(commissioned):
    if commissioned is None:
        return 0.0
    return max(0, (END_DAY - max(commissioned, FIRST_DAY)).days) / (END_DAY - FIRST_DAY).days


def load_2024_stock(path):
    """Read the non-synthetic HERUS frame and apply the production ERA and mass priors."""
    rows = []
    for original in a3.csv_rows(path):
        if original["is_synthetic"].strip().lower() != "false":
            continue
        dwellings = int(original["n_dwellings"])
        dwelling_class = ("SFH" if dwellings == 1 else "MFH_small" if dwellings <= 6
                          else "MFH_medium" if dwellings <= 15 else "MFH_large")
        carrier = CARRIERS[original["heating_device"]]
        renovated = "NotRenovated"
        for column, grade in (("REN_LD_AN", "HR"), ("REN_LE_AN", "LR")):
            year = number(original[column])
            if year is not None and math.isfinite(year) and year < 2025:
                renovated = grade
                break
        commissioned = commissioning_date(original["beginning_of_pv_installation"])
        exposure = exposure_fraction(commissioned)
        installed = number(original["installed_capacity_kW"]) or 0.0
        roof = number(original["area_roof_solar_m2"])
        pv_kwp = (installed if installed > 0 else 0.10 * max(0.0, roof or 0.0)) if exposure else 0.0
        update = original["system_heating1_update"]
        x, y = (float(original[key]) for key in ("x", "y"))
        rows.append(dict(
            egid=original["egid"], x=x, y=y, grid_x=math.floor(x / 250), grid_y=math.floor(y / 250),
            id_city=original["id_city"], **{"class": original["class"], "period": original["period"]},
            is_new_build=False, dwelling_class=dwelling_class, dwelling_count=dwellings,
            construction_year=int(original["construction_year"]) if original["construction_year"] else None,
            raw_heating_system=carrier, heatingSystem=carrier, carrier_2024=carrier,
            carrier_2012=CARRIERS.get(original["heating_device_2012"]),
            post_2024_update=bool(update and update[:10] > "2024-12-31"),
            renovationState=renovated, area_era_m2_observed=number(original["area_era_m2"]),
            area_roof_solar_m2_observed=roof, installed_capacity_kW_observed=installed,
            num_floors=number(original["num_floors"]), area_footprint_m2=number(original["area_footprint_m2"]),
            energy_heating_kWh_y=number(original["energy_heating_kWh_y"]) or 0.0,
            energy_hotwater_kWh_y=number(original["energy_hotwater_kWh_y"]) or 0.0,
            solar_potential_kWh=number(original["solar_potential_kWh"]) or 0.0,
            pvAdopted=bool(exposure), pv_commissioned=commissioned, pv_exposure=exposure, pv_kwp=pv_kwp,
            pv_capacity_source=("observed" if installed > 0 else "roof_fallback") if exposure else None,
        ))
    medians = era_per_dwelling_medians(rows)
    return [dict(assign_proxy_thermal_parameters(row, era_per_dw_medians=medians),
                 cooling_capacity_W=0.0, cooling_enabled=False) for row in rows]


def sample_2024(population, n=N_SAMPLE, seed=SEED):
    # The existing sampler uses heatingSystem in its stratum key. The full
    # six-way carrier key is retained through the draw and collapsed for A3.
    sample = stratified_sample(population, n=n, seed=seed, hp_oversampling=1, min_per_stratum=2)
    return [dict(row, heatingSystem=row["carrier_2024"] if row["carrier_2024"] in a3.CARRIERS
                 else "Other") for row in sample]


def ht_total(rows, values):
    groups = defaultdict(list)
    for row, value in zip(rows, values, strict=True):
        key = (row["is_new_build"], row["dwelling_class"],
               row.get("carrier_2024", row["heatingSystem"]), row["pvAdopted"])
        groups[key].append((row, value))
    estimate, variance = 0.0, 0.0
    for group in groups.values():
        size, draws = group[0][0]["N_h"], len(group)
        v = np.array([v for _, v in group])
        estimate += size * v.mean()
        if draws == size:
            continue
        if draws < 2:
            variance = math.nan
        else:
            variance += size**2 * (1 - draws / size) * v.var(ddof=1) / draws
    se = math.sqrt(variance)
    return dict(estimate=estimate, standard_error=se, rse_pct=100 * se / abs(estimate) if estimate else None)


@dataclass(frozen=True)
class Calendar:
    stamps: tuple[datetime, ...]
    month: np.ndarray
    day: np.ndarray
    weekday: np.ndarray
    slot: np.ndarray

    @classmethod
    def from_stamps(cls, stamps):
        return cls(tuple(stamps), np.array([t.month for t in stamps]),
                   np.array([t.date().toordinal() for t in stamps]),
                   np.array([t.weekday() for t in stamps]),
                   np.array([4 * t.hour + t.minute // 15 for t in stamps]))

    def __getitem__(self, key):
        return Calendar(self.stamps[key], self.month[key], self.day[key], self.weekday[key], self.slot[key])


def solar_driver(hours, ghi):
    """Erbs decomposition and beam / isotropic-sky / reflected transposition.

    The NOAA fractional-year approximation evaluates solar position at the
    midpoint of each hourly irradiance average. Low sun is handled as diffuse.
    """
    latitude = np.deg2rad(46.5197)
    longitude = 6.6323
    mid_hour = np.array([t.hour + 0.5 for t in hours])
    doy = np.array([t.timetuple().tm_yday for t in hours])
    gamma = 2 * np.pi / 365.25 * (doy - 1 + (mid_hour - 12) / 24)
    eqtime = 229.18 * (0.000075 + 0.001868 * np.cos(gamma) - 0.032077 * np.sin(gamma)
                       - 0.014615 * np.cos(2 * gamma) - 0.040849 * np.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * np.cos(gamma) + 0.070257 * np.sin(gamma)
            - 0.006758 * np.cos(2 * gamma) + 0.000907 * np.sin(2 * gamma)
            - 0.002697 * np.cos(3 * gamma) + 0.00148 * np.sin(3 * gamma))
    angle = np.deg2rad(15 * (mid_hour - 12) + longitude + eqtime / 4)
    cosine = np.sin(latitude) * np.sin(decl) + np.cos(latitude) * np.cos(decl) * np.cos(angle)
    zenith = np.arccos(np.clip(cosine, -1, 1))
    azimuth = np.arctan2(np.sin(angle), np.cos(angle) * np.sin(latitude) - np.tan(decl) * np.cos(latitude)) + np.pi
    ghi = np.where(cosine > 0, np.maximum(ghi, 0.0), 0.0)
    extraterrestrial = 1367 * (1 + 0.033 * np.cos(2 * np.pi * doy / 365.25))
    kt = np.clip(ghi / (extraterrestrial * np.maximum(cosine, 0.065)), 0, 1)
    diffuse = np.where(kt <= 0.22, 1 - 0.09 * kt,
                       np.where(kt <= 0.8, 0.9511 - 0.1604 * kt + 4.388 * kt**2
                                - 16.638 * kt**3 + 12.336 * kt**4, 0.165))
    dhi = np.where(cosine > 0.065, ghi * diffuse, ghi)
    dni = (ghi - dhi) / np.maximum(cosine, 0.065)
    facade = facade_irradiance_W_m2(
        ghi[:, None], dni[:, None], dhi[:, None], np.rad2deg(zenith)[:, None],
        np.rad2deg(azimuth)[:, None], list(FACADE_AZIMUTHS_DEG.values()),
    ).mean(axis=1)

    def plane(tilt_degrees, azimuth_degrees):
        tilt = np.deg2rad(tilt_degrees)
        projection = cosine * np.cos(tilt) + np.sin(zenith) * np.sin(tilt) * np.cos(
            azimuth - np.deg2rad(azimuth_degrees))
        return (dni * np.maximum(0, projection) + dhi * (1 + np.cos(tilt)) / 2
                + 0.2 * ghi * (1 - np.cos(tilt)) / 2) * 0.80 / 1000

    return facade, np.column_stack((plane(30, 180), plane(30, 225),
                                    (plane(15, 90) + plane(15, 270)) / 2))


def load_historical_weather(path, *, include_warmup=True):
    """Keep a regular UTC grid and evaluate the 2024 Swiss civil year."""
    first = datetime(2024, 1, 1, tzinfo=ZURICH).astimezone(UTC)
    end = datetime(2025, 1, 1, tzinfo=ZURICH).astimezone(UTC)
    start = first - timedelta(hours=14 * 24 + 48) if include_warmup else first
    values = {}
    utc_2024 = 0
    for row in a3.csv_rows(path):
        stamp = datetime.fromisoformat(row["timestamp_utc"]).astimezone(UTC)
        utc_2024 += stamp.year == 2024
        interval_start = stamp - timedelta(hours=1)
        if start <= interval_start < end:
            if interval_start in values:
                raise ValueError(f"duplicate MeteoSwiss timestamp {stamp}")
            values[interval_start] = (float(row["t_out_C"]), float(row["ghi_W_m2"]))
    if utc_2024 != 8784:
        raise ValueError(f"expected 8,784 UTC hours for 2024, got {utc_2024}")
    hours = tuple(start + timedelta(hours=i) for i in range(int((end - start).total_seconds() / 3600)))
    outdoor, ghi = np.array([values[t] for t in hours]).T
    if not np.isfinite(outdoor).all() or not np.isfinite(ghi).all():
        raise ValueError(f"missing or invalid MeteoSwiss data in {path}")
    facade, pv = solar_driver(hours, ghi)
    starts = tuple(hour + timedelta(minutes=15 * q) for hour in hours for q in range(4))
    weather = a3.Weather(starts, np.repeat(outdoor, 4), np.repeat(facade, 4), np.repeat(pv, 4, axis=0), {})
    return weather, Calendar.from_stamps(tuple(t.astimezone(ZURICH) for t in starts))


def civil_replay(weather, calendar, pools, dwellings, weekend_enabled):
    spring = (calendar.month >= 4) & (calendar.month <= 10)
    profile_steps = np.zeros(len(weather), dtype=int)
    occupied = {}
    for name, pool in pools.items():
        idx = np.flatnonzero(spring if name == "spring" else ~spring)
        steps = (calendar.day[idx] - pool.start.date().toordinal()) % 21 * 96 + calendar.slot[idx]
        profile_steps[idx] = steps
        home = pool.occupancy[:, steps].copy()
        if weekend_enabled:
            target = np.flatnonzero((calendar.weekday[idx] >= 5) & (calendar.slot[idx] >= 36)
                                    & (calendar.slot[idx] < 68))
            stamps = [calendar.stamps[i] for i in idx[target]]
            for i, (repeat, hid) in enumerate(pool.keys):
                home[i, target] = apply_weekend_daytime_presence(
                    stamps, home[i, target], pool.sleeping[i, steps[target]], f"r{repeat:03d}:{hid}", 42,
                ).occupancy_bool
        occupied[name] = np.zeros((len(pool.keys), len(weather)), dtype=bool)
        occupied[name][:, idx] = home
    return a3.Replay(weather, pools, dwellings, profile_steps, spring, occupied)


def outside_meter_pool(root, pools):
    outside = {}
    for season, pool in pools.items():
        traces = []
        for repeat in sorted({key[0] for key in pool.keys}):
            with np.load(root / season / f"r{repeat:03d}" / "baseline.npz", allow_pickle=False) as archive:
                channel = archive["channels"].tolist().index("outside_meter_w")
                traces.extend(archive["values"][:, :, channel])
        outside[season] = np.array(traces)
    return outside


def outside_power(replay, outside, start, stop):
    profiles = replay.dwellings.profiles
    power = np.zeros((stop - start, profiles.size))
    for name, waves in outside.items():
        mask = replay.spring[start:stop] == (name == "spring")
        power[mask] = waves[np.ix_(profiles, replay.profile_steps[start:stop][mask])].T
    return replay.dwellings.sum(power)


def cut_protocol(slots, cut_hours, rest_hours):
    return np.asarray(slots) % (4 * (cut_hours + rest_hours)) < 4 * cut_hours


def pv_power(specific_kw_per_kwp, installed_kwp, *, day=None, commissioned_day=None):
    power = specific_kw_per_kwp * installed_kwp * 1000
    if commissioned_day is not None:
        power *= day[:, None] >= commissioned_day
    return power


def weighted_sum(values, weights):
    return np.einsum("...i,i->...", values, weights)


def energy_by_building(power, mask):
    return power[mask].sum(axis=0) * a3.WH_KWH


def exposure_metrics(physics, inputs, mask, weights):
    occupied = inputs.occupied[mask]
    air = physics.air[mask]
    result = {"occupied_dwelling_h": float(weighted_sum(occupied.sum(axis=0), weights) * a3.DT_H)}
    for threshold in (26, 28):
        excess = np.maximum(air - threshold, 0.0)
        result[f"above_{threshold}_occupied_dwelling_h"] = float(
            weighted_sum((occupied * (excess > 0)).sum(axis=0), weights) * a3.DT_H)
        result[f"above_{threshold}_occupied_dwelling_K_h"] = float(
            weighted_sum((occupied * excess).sum(axis=0), weights) * a3.DT_H)
    return result


def choose_sion_day(weather, calendar):
    days, inv = np.unique(calendar.day, return_inverse=True)
    avg = np.bincount(inv, weights=weather.outdoor) / np.bincount(inv)
    candidates = np.flatnonzero((np.bincount(inv) == 96) & np.array([
        date.fromordinal(int(d)).year == 2024 and date.fromordinal(int(d)).month == 3 for d in days
    ]))
    best = candidates[np.argmin(abs(avg[candidates] - 6))]
    return int(np.flatnonzero(inv == best)[0]), avg[best]


@dataclass
class AnnualRun:
    stock: a3.Stock
    calendar: Calendar
    outdoor: np.ndarray
    energy: dict
    monthly: dict
    series: dict
    cold_peak: np.ndarray
    winter_heat: np.ndarray
    winter_hp: np.ndarray
    winter_hp_cop1: np.ndarray
    summer: dict
    winter_cooling: np.ndarray
    pv_kwp: np.ndarray
    pv_exposure: np.ndarray
    cut_snapshot: object


def run_annual(stock, replay, calendar, *, outside=None, historical=False, cut_at=None,
               passive=False, legacy_stock=None):
    """Stream A3 in weekly chunks and retain building and hourly boundary metrics."""
    weather = replay.weather
    n = len(stock.rows)
    first = len(weather) - HINDCAST_STEPS if historical else 0
    initial = a3.ThermalState(np.full(n, 20.0), np.full(n, 20.0), np.zeros(n, dtype=bool))
    if historical:
        state = a3.simulate(stock, weather, replay.inputs(first - WARMUP, first), first - WARMUP, initial,
                            civil_slots=calendar.slot[first - WARMUP:first]).final
    else:
        state = a3.warm_state(stock, replay)
    if passive:
        no_cooling_stock = copy(stock)
        no_cooling_stock.cool_capacity = np.zeros(n)
        no_cooling_state = state
        free_stock = copy(no_cooling_stock)
        free_stock.heat_capacity = np.zeros(n)
        free_stock.max_mc = np.zeros(n)
        passive_state = None
    legacy_state = a3.warm_state(legacy_stock, replay) if legacy_stock is not None else None
    names = ("heat", "hp", "resistance", "cool", "private", "outside", "pv", "self_consumed")
    energy = {name: np.zeros(n) for name in names}
    monthly = {m: dict.fromkeys(names + tuple(CARRIERS.values()), 0.0) for m in range(1, 13)}
    series = {name: np.zeros(len(weather) - first) for name in ("private_sfh", "private_mfh", "hp_sfh", "hp_mfh", "pv")}
    sfh = np.array([r["dwelling_class"] == "SFH" for r in stock.rows])
    carriers = {name: np.array([r["raw_heating_system"] == name for r in stock.rows])
                for name in CARRIERS.values()}
    winter_heat, winter_hp, winter_hp_cop1, winter_cooling, cold_peak = (np.zeros(n) for _ in range(5))
    summer = {name: defaultdict(float) for name in ("active", "passive", "no_cooling", "legacy")}
    legacy_cool = np.zeros(n)
    legacy_winter = np.zeros(n)
    pv_kwp = (np.array([row["pv_kwp"] for row in stock.rows]) if historical else stock.roof_kwp * 0.5)
    exposure = np.array([row["pv_exposure"] for row in stock.rows]) if historical else (pv_kwp > 0).astype(float)
    commissioning = np.array([(row["pv_commissioned"] or END_DAY).toordinal()
                              for row in stock.rows]) if historical else None
    _, daily_temp, day_index = daily_averages(weather.outdoor, calendar)
    cold_days = daily_temp[day_index] < 2.0
    boundaries = {first, len(weather), *range(first, len(weather), a3.WEEK)}
    boundaries.update(np.flatnonzero(np.diff(calendar.month[first:])) + first + 1)
    if cut_at is not None:
        boundaries.add(cut_at)
    edges = sorted(boundaries)
    cut_snapshot = None
    for start, stop in zip(edges, edges[1:]):
        if start == cut_at:
            cut_snapshot = state
        inputs = replay.inputs(start, stop)
        clock = calendar[start:stop]
        kwargs = {"civil_slots": clock.slot} if historical else {}
        physics = a3.simulate(stock, weather, inputs, start, state, **kwargs)
        state = physics.final
        winter = np.isin(clock.month, SEASONS["winter_djf"])
        jja = np.isin(clock.month, SEASONS["summer_jja"])
        cold = cold_days[start:stop]
        np.maximum(cold_peak, physics.heat[cold].max(axis=0, initial=0.0), out=cold_peak)
        winter_heat += energy_by_building(physics.heat, winter)
        winter_hp += energy_by_building(physics.hp, winter)
        supply = np.clip(a3.PRIORS.wcc_supply_ref_C + a3.PRIORS.wcc_slope * (
            a3.PRIORS.wcc_outdoor_ref_C - weather.outdoor[start:stop][winter]),
            a3.PRIORS.wcc_supply_min_C, a3.PRIORS.wcc_supply_max_C)
        cop = np.array([a3.COP.cop_at(outdoor, hot) for outdoor, hot in
                        zip(weather.outdoor[start:stop][winter], supply, strict=True)])
        winter_hp_cop1 += (physics.heat[winter] / cop[:, None]).sum(axis=0) * a3.WH_KWH
        winter_cooling += energy_by_building(physics.cool, winter)
        resistance = physics.heat * carriers["DirectElectric"]
        pv = pv_power(weather.pv_specific[start:stop, stock.orientation], pv_kwp,
                      day=clock.day, commissioned_day=commissioning)
        shared = outside_power(replay, outside, start, stop) if outside is not None else np.zeros_like(pv)
        load = inputs.meter + resistance + physics.hp + physics.cool
        self_consumed = np.minimum(load, pv)
        power = (physics.heat, physics.hp, resistance, physics.cool, inputs.meter, shared, pv, self_consumed)
        month = monthly[int(clock.month[0])]
        totals = {name: values.sum(axis=0) * a3.WH_KWH for name, values in zip(names, power, strict=True)}
        for name, values in totals.items():
            energy[name] += values
            month[name] += weighted_sum(values, stock.weight) / 1000
        for name, mask in carriers.items():
            month[name] += weighted_sum(totals["heat"], stock.weight * mask) / 1000
        region = slice(start - first, stop - first)
        for label, mask in (("sfh", sfh), ("mfh", ~sfh)):
            series["private_" + label][region] = weighted_sum(inputs.meter, stock.weight * mask) / 1000
            series["hp_" + label][region] = weighted_sum(physics.hp, stock.weight * mask) / 1000
        series["pv"][region] = weighted_sum(pv, stock.weight) / 1000

        branches = {"active": physics}
        if passive:
            if jja.any() and passive_state is None:
                passive_state = no_cooling_state
            no_cooling = a3.simulate(no_cooling_stock, weather, inputs, start, no_cooling_state, **kwargs)
            no_cooling_state = no_cooling.final
            if jja.any():
                free = a3.simulate(free_stock, weather, inputs, start, passive_state, **kwargs)
                passive_state = free.final
                branches.update(passive=free, no_cooling=no_cooling)
        if legacy_stock is not None:
            legacy = a3.simulate(legacy_stock, weather, inputs, start, legacy_state)
            legacy_state = legacy.final
            legacy_cool += legacy.cool.sum(axis=0) * a3.WH_KWH
            legacy_winter += energy_by_building(legacy.cool, winter)
            branches["legacy"] = legacy
        if jja.any():
            for name, branch in branches.items():
                for metric, value in exposure_metrics(branch, inputs, jja, stock.weight).items():
                    summer[name][metric] += value
                summer[name]["jja_cooling_GWh_e"] += weighted_sum(
                    energy_by_building(branch.cool, jja), stock.weight) / 1e6
                summer[name]["jja_heating_GWh_th"] += weighted_sum(
                    energy_by_building(branch.heat, jja), stock.weight) / 1e6
    energy.update(legacy_cool=legacy_cool, legacy_winter_cool=legacy_winter)
    return AnnualRun(stock, calendar[first:], weather.outdoor[first:], energy, monthly, series, cold_peak,
                     winter_heat, winter_hp, winter_hp_cop1, summer, winter_cooling, pv_kwp, exposure, cut_snapshot)


def check(check_id, title, classes, status, summary, metrics):
    return dict(check=check_id, title=title, classes=classes, status=status, summary=summary, metrics=metrics)


def closure_errors(monthly, annual, carrier_names):
    months = {name: math.fsum(month[name] for month in monthly.values()) for name in annual}
    errors = {name: months[name] - total for name, total in annual.items()}
    errors["carrier_sum"] = math.fsum(annual[name] for name in carrier_names) - annual["heat"]
    errors["largest_monthly_carrier"] = max(
        abs(math.fsum(month[name] for name in carrier_names) - month["heat"]) for month in monthly.values())
    return errors


def closure_metrics(run):
    weights = run.stock.weight
    annual = {name: weighted_sum(run.energy[name], weights) / 1000 for name in next(iter(run.monthly.values()))
              if name in run.energy}
    annual.update({name: weighted_sum(run.energy["heat"], weights * np.array([
        r["raw_heating_system"] == name for r in run.stock.rows
    ])) / 1000 for name in CARRIERS.values()})
    errors = closure_errors(run.monthly, annual, CARRIERS.values())
    errors["resistance_COP_1"] = annual["resistance"] - annual["DirectElectric"]
    maximum = max(map(abs, errors.values()))
    return evidence("C", "pass" if maximum < CLOSURE_MWH else "investigate", annual_MWh=annual,
                    monthly_MWh=run.monthly, signed_closure_error_MWh=errors,
                    max_error_MWh=maximum, tolerance_MWh=CLOSURE_MWH)


def carrier_update_sensitivity(run):
    rows = run.stock.rows
    current = np.array([r["carrier_2024"] for r in rows])
    prior = np.array([r["carrier_2012"] for r in rows], dtype=object)
    uncertain = np.array([r["post_2024_update"] for r in rows])
    known = uncertain & np.array([carrier is not None for carrier in prior])
    unknown = uncertain & ~known
    backcast = np.where(known, prior, current)

    def ledger(carriers):
        electric = (run.winter_heat * (carriers == "DirectElectric")
                    + run.winter_hp_cop1 * (carriers == "HeatPump"))
        gas = run.winter_heat * (carriers == "Gas")
        return dict(electricity_GWh=weighted_sum(electric, run.stock.weight) / 1e6,
                    gas_useful_GWh=weighted_sum(gas, run.stock.weight) / 1e6,
                    purchased_gas_at_088_GWh=weighted_sum(gas, run.stock.weight) / 0.88e6)

    alternatives = {
        "recorded_device": ledger(current), "2012_if_available": ledger(backcast),
        "2012_known_unknown_all_resistance": ledger(np.where(unknown, "DirectElectric", backcast)),
        "2012_known_unknown_all_gas": ledger(np.where(unknown, "Gas", backcast)),
    }
    return evidence(
        "P", affected_sample_buildings=int(uncertain.sum()), old_carrier_known_sample=int(known.sum()),
        old_carrier_unknown_sample=int(unknown.sum()), scenarios=alternatives,
        low_high={key: [min(r[key] for r in alternatives.values()), max(r[key] for r in alternatives.values())]
                  for key in alternatives["recorded_device"]},
        boundary="DJF space heat with the same A3 delivered heat and WCC. 2012 device is a proxy for the earlier carrier. "
                 "The two endpoints assign unresolved devices entirely to resistance or gas. Gas fuel uses efficiency 0.88.",
    )


def check_stock(population, hindcast, weather, audit):
    rows = hindcast.stock.rows
    coverage = audit["A_coverage"]
    counts = Counter(r["carrier_2024"] for r in population)
    sample_counts = Counter(r["carrier_2024"] for r in rows)
    imputed_status = sum(v for k, v in audit["A_status_counts"].items() if k != "existant")
    post_updates = sum(r["post_2024_update"] for r in population)
    frame_label = (f"Non-synthetic HERUS 2024 stock frame ({len(population):,} buildings; "
                   f"includes {imputed_status:,} PopSynth imputed-status records and "
                   f"{post_updates:,} post-2024 heating updates)")
    auxiliary = {}
    for field in ("dwelling_count", "area_m2", "energy_heating_kWh_y", "pv_kwp"):
        estimate = ht_total(rows, [r[field] for r in rows])
        actual = math.fsum(r[field] for r in population)
        auxiliary[field] = evidence("C", **estimate, frame_total=actual,
                                    signed_error=estimate["estimate"] - actual,
                                    signed_error_pct=100 * (estimate["estimate"] / actual - 1) if actual else None)
    closure = closure_metrics(hindcast)
    steps = len(hindcast.calendar.stamps)
    valid = steps == HINDCAST_STEPS and len(rows) == N_SAMPLE and set(sample_counts) == set(CARRIERS.values())
    valid = valid and closure["status"] == "pass" and closure["annual_MWh"]["cool"] == 0
    yields = weather.pv_specific[-steps:].sum(axis=0) * a3.DT_H
    return check(1, "Hindcast setup, stock coverage and energy closure", ["C", "P"],
                 "pass" if valid else "investigate",
                 f"{frame_label}. {steps:,} steps, maximum closure {closure['max_error_MWh']:.2g} MWh.",
                 dict(
                     coverage=evidence("C", buildings=len(population), frame_dwellings=sum(
                         r["dwelling_count"] for r in population),
                         audited_non_existing_buildings=imputed_status,
                         registry_status_counts=audit["A_status_counts"], **coverage,
                         existing_gkat1020_share=coverage["existing_dwellings_GKAT1020"] /
                         coverage["existing_dwellings_all_residential"],
                         label=frame_label, boundary="Frame defined by is_synthetic == False."),
                     heating=evidence("C", frame_counts=dict(counts), sample_counts=dict(sample_counts),
                                      direct_electric_COP=1.0, post_2024_updates=post_updates),
                     post_update_winter_sensitivity=carrier_update_sensitivity(hindcast),
                     era=evidence("C", frame_repaired=sum("repaired" in r["area_source"] for r in population),
                                  sample_repaired=sum("repaired" in r["area_source"] for r in rows),
                                  frame_area_sources=dict(Counter(r["area_source"] for r in population)),
                                  renovation_states=dict(Counter(r["renovationState"] for r in population))),
                     pv=evidence("C", capacity_sources={key: sum(r["pv_capacity_source"] == key for r in population)
                                                       for key in ("observed", "roof_fallback")},
                         post_2024_commissioning_excluded=sum(
                             r["pv_commissioned"] is not None and r["pv_commissioned"] >= END_DAY
                             for r in population),
                         commissioned_in_2024=sum(r["pv_commissioned"] is not None
                                                  and FIRST_DAY <= r["pv_commissioned"] < END_DAY for r in population),
                         frame_year_end_kwp=math.fsum(r["pv_kwp"] for r in population),
                         frame_exposed_kwp=math.fsum(r["pv_kwp"] * r["pv_exposure"] for r in population),
                         sampled_adopter_exposure=[dict(egid=r["egid"], commissioned=r["pv_commissioned"].isoformat(),
                                                         fraction=r["pv_exposure"], kwp=r["pv_kwp"])
                                                    for r in rows if r["pvAdopted"]]),
                     sampling=evidence("C", n=len(rows), seed=SEED, design="dwelling class × carrier × PV, "
                                       "stratified SRS without replacement with a two-draw floor when possible",
                                       estimators=auxiliary),
                     weather=evidence("C", leap_utc_input_hours=8784, civil_year_steps=steps,
                                      last_2023_physical_warmup_steps=WARMUP, extra_latch_history_steps=192,
                                      timezone="Europe/Zurich", first_utc=weather.starts[-steps].isoformat(),
                                      last_utc=weather.starts[-1].isoformat(),
                                      first_civil=hindcast.calendar.stamps[0].isoformat(),
                                      last_civil=hindcast.calendar.stamps[-1].isoformat(),
                                      timestamp_convention="MeteoSwiss end-of-hour observations aligned to interval starts. "
                                                           "Year is Jan 1 to Jan 1 in Europe/Zurich.",
                                      radiation_method="NOAA position, Erbs decomposition, isotropic sky, "
                                      "albedo 0.20, PR 0.80, south/SW 30° and E/W 15°",
                                      source="https://opendatadocs.meteoswiss.ch/general/download"),
                     orientation_yield=evidence("P", kWh_per_kWp=dict(zip(a3.ORIENTATIONS, yields, strict=True)),
                                                cloudy_year_screen_kWh_per_kWp=[850, 1050], tmy_south_context=1147),
                     A3_physics=evidence("C", engine="ISO 13790 split-loss 2R2C", alpha=a3.ALPHA,
                                         heating_limit_average_hours=48, indoor_heating_guard_C=19.3,
                                         full_occupied_evening_airing_ACH=a3.EVENING_VENTILATION_ACH,
                                         heat_pump_COP="A3 variable Carnot with weather-compensated supply",
                                         tariff_clock="Civil clock labels are available; baseline dispatch is tariff-independent.",
                                         reversible_cooling=False),
                     closure=closure,
                 ))


def distribution(values, weight, area_weight=None):
    values = np.asarray(values)
    weight = np.asarray(weight)
    keys = {"p05": 0.05, "q25": 0.25, "median": 0.5, "q75": 0.75, "p95": 0.95}
    selected = np.isfinite(values) & (weight > 0)
    if not selected.any():
        return dict.fromkeys((*keys, "mean", "area_weighted_mean")) | {"n_sample": 0}
    values, weight = values[selected], weight[selected]
    results = {key: a3.weighted_quantile(values, weight, pct) for key, pct in keys.items()}
    results.update(n_sample=int(selected.sum()), mean=np.average(values, weights=weight))
    if area_weight is not None:
        results["area_weighted_mean"] = np.average(values, weights=np.asarray(area_weight)[selected])
    return results


def vintage(row):
    year = row["construction_year"]
    if not year:
        return "Unknown"
    return next((name for name, end in VINTAGES.items() if int(year) <= end), "Unknown")


def paired_regener_mask(rows):
    return np.array([not row["is_new_build"] and (number(row["energy_heating_kWh_y"]) or 0) > 0
                     for row in rows])


def heating_distributions(run, year):
    stock = run.stock
    rows = stock.rows
    weights = stock.weight
    area = stock.area
    heat = run.energy["heat"]
    regen = np.array([number(r["energy_heating_kWh_y"]) or 0.0 for r in rows])
    paired_stock = paired_regener_mask(rows)
    h_spec = np.array([float(r["h_spec_W_m2K"]) for r in rows])
    raw_h_spec = np.array([float(r["ua_W_K_unrenovated"]) for r in rows]) / area
    renovated = np.array([r["renovationState"] in {"LR", "HR"} for r in rows])
    groupings = {
        "all": {"all": np.ones(len(rows), dtype=bool)},
        "dwelling_type": {kind: np.array([(r["dwelling_class"] == "SFH") == (kind == "SFH")
                                         for r in rows]) for kind in ("SFH", "MFH")},
        "vintage": {name: np.array([vintage(r) == name for r in rows])
                    for name in (*VINTAGES, "Unknown")},
        "renovation": {name: np.array([r["renovationState"] == name for r in rows])
                       for name in ("NotRenovated", "LR", "HR")},
    }
    attributes = (
        ("useful_heat_kWh_th_m2_yr", heat / area, "S"),
        ("cold_peak_W_th_m2", run.cold_peak / area, "P"),
        ("nameplate_W_th_m2", stock.heat_capacity / area, "C"),
    )
    results = []
    for axis, groups in groupings.items():
        for group, mask in groups.items():
            for name, values, cls in attributes:
                results.append(evidence(cls, "diagnostic" if mask.any() else "inconclusive",
                                        year=year, grouping=axis, group=group, metric=name,
                                        **distribution(values[mask], weights[mask], (weights * area)[mask])))
            matched = mask & paired_stock
            paired = compare("S", weighted_sum(heat, weights * matched) / 1e6 if matched.any() else None,
                             weighted_sum(regen, weights * matched) / 1e6 if matched.any() else None, pct=20)
            attribution = None
            if axis == "vintage" and paired["status"] == "investigate":
                if group == "2001–2005":
                    attribution = ("A3 retains the 1.52 W/m²K envelope prior used for 1991–2000. A smooth "
                                   "improvement within these vintages could lower simulated useful heat.")
                elif group in ("2006–2010", "2011–2024"):
                    attribution = ("A3 drops from 1.52 to 0.83 W/m²K in 2006 and retains this loss floor "
                                   "afterwards. This cuts weather-driven heat demand and lowers the heating limit.")
                else:
                    attribution = ("The vintage shares a high as-built envelope loss signature. "
                                   "Renovation reduces only its excess above 0.83 W/m²K, so stock with "
                                   "little recorded renovation retains a high balance heat loss.")
                attribution += " The paired error also reflects weather, gains, RegEner imputation and cohort composition."
            results.append(dict(paired, year=year, grouping=axis, group=group, metric="paired_regener_GWh_th",
                                n_sample=int(matched.sum()), attribution=attribution,
                                paired_era_m2=weighted_sum(area, weights * matched) if matched.any() else None,
                                weighted_renovated_share=np.average(renovated[mask], weights=weights[mask])
                                if mask.any() else None,
                                median_h_spec_W_m2K=distribution(h_spec[mask], weights[mask])["median"],
                                median_raw_h_spec_W_m2K=distribution(raw_h_spec[mask], weights[mask])["median"]))
    return results


def real_heat_target(snapshot):
    trajectory = [row for row in a3.csv_rows(snapshot / "trajectory_M1M2M3.csv") if row["seed"] == "20000"]
    final = max(trajectory, key=lambda row: int(row["iteration"]))
    with (snapshot / "buildings_2050_M1M2M3.csv").open(encoding="utf-8-sig", newline="") as stream:
        buildings = sum(row["seed"] == final["seed"] and row["iteration"] == final["iteration"]
                        and row["replication_id"] == final["replication_id"] and row["sample_id"] == final["sample_id"]
                        for row in csv.DictReader(stream))
    mean = float(final["Building_usefulSpaceHeatingDemand_kWh_y_mean"])
    return mean * buildings / 1e6, dict(seed=20000, iteration=int(final["iteration"]), buildings=buildings,
                                       useful_kWh_per_building=mean)


def pongelli_quartiles(research):
    worksheets = read_json(research / "Pongelli_tables_extracted.json")
    refs = []
    for workbook, sheets in worksheets.items():
        for sheet in sheets.values():
            row = next(r for r in sheet if any(
                key.startswith("A") and "final energy heating" in value.lower() for key, value in r.items()))
            cell = next(key[1:] for key in row if key.startswith("A"))
            refs.append(evidence(
                "S", building_type="SFH" if workbook.startswith("Single") else "MFH", vintage=sheet[0]["A1"],
                n=int(row["B" + cell]), q25=float(row["C" + cell]), median=float(row["D" + cell]),
                q75=float(row["E" + cell]), metric="final_space_heat_energy_kWh_m2",
                boundary="GEAK workbook final heating energy. A3 reports useful delivered space heat.",
                source="https://www.mdpi.com/2075-5309/13/1/40",
            ))
    return refs


def check_heating(hindcast, production, research, snapshot):
    distributions = heating_distributions(hindcast, 2024) + heating_distributions(production, 2050)
    target, provenance = real_heat_target(snapshot)
    total = weighted_sum(production.energy["heat"], production.stock.weight) / 1e6
    overall = dict(compare("S", total, target, pct=20), **provenance)
    q_refs = []
    for year in (2024, 2050):
        for metric, observed in (("useful_heat_kWh_th_m2_yr", 95.0), ("cold_peak_W_th_m2", 42.8)):
            modeled = next(record["median"] for record in distributions if record["year"] == year
                           and record["grouping"] == "all" and record["metric"] == metric)
            q_refs.append(dict(compare("S", modeled, observed, score=False), year=year, metric=metric,
                               boundary="Matched QBuildings pilot reference medians, not paired to the 480 EGIDs."))
    sizing = []
    geak = pongelli_quartiles(research)
    for year, run in ((2024, hindcast), (2050, production)):
        w = run.stock.weight
        nameplate = run.stock.heat_capacity / run.stock.area
        sizing.append(evidence("P", year=year, band_W_m2=[25, 70],
                               boundary="Indicative heating-size band for SIA 384/2 context. "
                                        "SIA design loads are calculated per building.",
                               source="https://shop.sia.ch/86ba4243-5cf8-4a6d-9de7-50057c120f15/F/DownloadAnhang",
                               share_inside=np.average((nameplate >= 25) & (nameplate <= 70), weights=w)))
        for ref in geak:
            low, high = (0, 1918) if ref["vintage"] == "Before_1919" else tuple(
                map(int, ref["vintage"].split("-")))
            selected = np.array([
                low <= int(r["construction_year"] or -1) <= high
                and ((r["dwelling_class"] == "SFH") == (ref["building_type"] == "SFH"))
                for r in run.stock.rows
            ])
            heat_eui = run.energy["heat"] / run.stock.area
            stats = distribution(heat_eui, w * selected)
            ref[str(year)] = evidence("S", modeled_useful_heat_distribution=stats,
                                      median_vs_GEAK_final_heat=compare("S", stats["median"], ref["median"],
                                                                         score=False))
    flags = sum(row["grouping"] == "vintage" and row["status"] == "investigate" for row in distributions)
    return check(2, "Heating intensity, renovation and peak loads", ["S", "C", "P"],
                 "investigate" if flags or overall["status"] == "investigate" else "diagnostic",
                 f"{flags} year–vintage cohorts outside ±20% of paired RegEner. "
                 f"2050 simulation (ours) versus REAL {overall['signed_error_pct']:+.1f}%.",
                 dict(distributions=distributions, real_2050=overall, matched_qbuildings=q_refs,
                      pongelli_geak=geak, sizing=sizing,
                      cold_peak_definition=evidence("P", boundary="Maximum delivered quarter-hour load "
                                                    "on days with mean outdoor temperature below 2°C."),
                      cozza=evidence("P", median_actual_vs_theoretical_pct=-11,
                                     boundary="GEAK labelled Swiss space heat and DHW context",
                                     source="https://www.sciencedirect.com/science/article/pii/S030142151930672X")))


def interval_band(low, central, high):
    if not low <= central <= high:
        raise ValueError("scenario band must enclose its central estimate")
    return dict(low=low, central=central, high=high)


def electricity_bridge(private, laundry, resistance, hp, pv_self, common, dhw, mixed):
    gross = private + laundry + resistance + hp
    net = gross - pv_self
    return dict(private_non_hvac=private, shared_laundry=laundry, direct_resistance=resistance,
                hp_space_heat=hp, gross=gross, pv_self_consumption=-pv_self, gkat1020_net_grid_import=net,
                common_areas_increment=common, electric_dhw=dhw, gkat1030_1040=mixed,
                bridged_total=net + common + dhw + mixed)


def gas_bridge(space, dhw, efficiency, mixed):
    if not 0 < efficiency <= 1:
        raise ValueError("gas boiler efficiency outside (0, 1]")
    fuel = (space + dhw) / efficiency
    return dict(gkat1020_space_heat_GWh_th=space, gkat1020_dhw_GWh_th=dhw, gas_boiler_efficiency=efficiency,
                gkat1020_purchased_GWh_fuel=fuel, gkat1030_1040_GWh_fuel=mixed,
                bridged_total_GWh_fuel=fuel + mixed)


def vaud_deliveries(path, year, names):
    sums = defaultdict(float)
    for row in a3.csv_rows(path):
        if int(row["Année"]) == year and row["Commune"] in names:
            sums[row["Secteur"]] += float(row["Consommation [MWh]"]) / 1000
    return dict(menages_GWh=round(sums["Ménages"], 6), indefini_GWh=round(sums["Indéfini"], 6),
                hors_menages_GWh=round(sums["Hors-ménages"], 6))


def matched_domain(run, population, counts, names):
    registry = [row for row in counts if row["name"] in names]
    if len(registry) != len(names):
        raise ValueError(f"municipalities missing in PopSynth: {set(names) - {r['name'] for r in registry}}")
    ids = {row["id_city"] for row in registry}
    frame = [r for r in population if r["id_city"] in ids]
    actual = Counter()
    for row in frame:
        actual[row["dwelling_class"] == "SFH"] += row["dwelling_count"]
    rows = run.stock.rows
    domain = np.array([r["id_city"] in ids for r in rows])
    sfh = np.array([r["dwelling_class"] == "SFH" for r in rows])
    dw = run.stock.dwellings.count
    weights = run.stock.weight * domain
    sampled = {}
    for is_sfh in (True, False):
        mask = sfh == is_sfh
        estimated = weighted_sum(dw, weights * mask)
        sampled["SFH" if is_sfh else "MFH"] = estimated
        if actual[is_sfh]:
            if not estimated:
                raise ValueError("no sampled dwellings for a matched Vaud domain type")
            weights[mask] *= actual[is_sfh] / estimated
    gkat = sum(int(row["reg_dwellings_1020_existing"]) for row in registry)
    allres = sum(int(row["reg_dwellings_allres_existing"]) for row in registry)
    info = evidence("C", communes=sorted(names), n_communes=len(names), n_sample=int(domain.sum()),
                    registry_gkat1020_dwellings=gkat, registry_all_res_dwellings=allres,
                    registry_mixed_use_dwellings=allres - gkat,
                    frame_sfh_dwellings=actual[True], frame_mfh_dwellings=actual[False],
                    uncalibrated_HT_dwellings=sampled,
                    expansion="Domain HT weights calibrated to inventory SFH and MFH dwelling totals "
                              "inside the exact municipality set. Registry counts supply mixed-use coverage.")
    return weights, sfh, info


def electric_domain(run, weights, sfh, info, common):
    energy = run.energy
    rows = run.stock.rows
    dhw = np.array([r["energy_hotwater_kWh_y"] for r in rows])
    device = np.array([r["carrier_2024"] for r in rows])
    dw_total = weighted_sum(run.stock.dwellings.count, weights)
    direct_dhw = weighted_sum(dhw * (device == "DirectElectric"), weights) / 1e6
    hp_dhw = weighted_sum(dhw * (device == "HeatPump"), weights) / 1e6
    non_elec = np.isin(device, ["DistrictHeating", "Oil", "Wood"])
    other_dhw = weighted_sum(dhw * non_elec, weights) / 1e6
    non_elec_dw = weighted_sum(run.stock.dwellings.count * non_elec, weights)
    direct_dw = weighted_sum(run.stock.dwellings.count * (device == "DirectElectric"), weights)

    def electric_dhw(stock_share, cop):
        standalone_share = np.clip((stock_share * dw_total - direct_dw) / non_elec_dw, 0, 1) if non_elec_dw else 0
        return direct_dhw + hp_dhw / cop + other_dhw * standalone_share

    dhw_band = interval_band(electric_dhw(0.20, 3.0), electric_dhw(0.259, 2.5), electric_dhw(0.30, 2.0))
    private, laundry, resistance, hp, pv_self = (
        weighted_sum(energy[name], weights) / 1e6 for name in ("private", "outside", "resistance", "hp", "self_consumed"))
    mfh_dw = info["frame_mfh_dwellings"]
    mfh_laundry = weighted_sum(energy["outside"], weights * ~sfh) / 1e6
    common_band = dict(zip(("low", "central", "high"),
                           [max(0.0, common[f"kwh_per_dw_yr_{q}"] * mfh_dw / 1e6 - mfh_laundry)
                            for q in ("q25", "median", "q75")], strict=True))
    net = energy["private"] + energy["outside"] + energy["resistance"] + energy["hp"] - energy["self_consumed"]
    mfh_mix = distribution(net / run.stock.dwellings.count, weights * run.stock.dwellings.count * ~sfh)
    mixed_coverage = info["registry_mixed_use_dwellings"] / 1e6
    mixed_band = interval_band(*(mfh_mix[key] * mixed_coverage for key in ("q25", "median", "q75")))
    estimates = {stage: electricity_bridge(private, laundry, resistance, hp, pv_self, common_band[stage],
                                           dhw_band[stage], mixed_band[stage]) for stage in dhw_band}
    return evidence(
        "P", estimates_GWh_e=estimates,
        private_ledger=evidence("C", **{k: v for k, v in estimates["central"].items() if k not in {
            "common_areas_increment", "electric_dhw", "gkat1030_1040", "bridged_total"}}),
        laundry_kWh_dw=laundry * 1e6 / dw_total, colleague_context_kWh_dw=25,
        common_areas_increment_GWh_e=common_band, common_EKZ_169_buildings=common,
        common_boundary="MFH common-meter IQR less simulated MFH outside-meter laundry to avoid overlap.",
        electric_DHW_GWh_e=dhw_band, electric_DHW_stock_kWh_dw={k: v * 1e6 / dw_total for k, v in dhw_band.items()},
        electric_DHW_context_kWh_dw=[400, 650],
        DHW_scope="RegEner useful heat. Direct electric DHW COP 1. HP DHW COP 2.0–3.0 (central 2.5). "
                  "Swiss 2018 strombasiert 37.0% less 11.1% HP supplies the central 25.9% resistance share "
                  "(population proxy for dwellings), net of resistance-heated dwellings. Residual allocation "
                  "uses oil, wood and district-heated buildings. Gas DHW is reserved for the gas bridge. "
                  "Incremental PV coincidence with external bridge terms is unknown.",
        DHW_reference="https://pubdb.bfe.admin.ch/de/publication/download/9853",
        DHW_resistance_share_low_central_high=[0.20, 0.259, 0.30],
        DHW_useful_GWh_th=dict(direct=direct_dhw, hp=hp_dhw, standalone_eligible=other_dhw),
        mixed_use_GWh_e=mixed_band,
        mixed_use_basis="Matched domain modeled MFH dwelling-net-import IQR and median × missing registry dwellings. "
                        "Includes no additional mixed-use common areas or DHW uplift.",
        MFH_net_kWh_per_dw=evidence("P", **mfh_mix),
    )


def gas_domain(run, weights, sfh, info, population, commune_ids):
    rows = run.stock.rows
    gas = np.array([r["carrier_2024"] == "Gas" for r in rows])
    dhw = np.array([r["energy_hotwater_kWh_y"] for r in rows])
    heat = run.energy["heat"]
    space = weighted_sum(heat * gas, weights) / 1e6
    hot = weighted_sum(dhw * gas, weights) / 1e6
    dw = run.stock.dwellings.count
    values = (heat + dhw) / dw
    demand = distribution(values, weights * dw * ~sfh * gas)
    mfh = [r for r in population if r["id_city"] in commune_ids and r["dwelling_class"] != "SFH"]
    gas_share = sum(r["dwelling_count"] for r in mfh if r["carrier_2024"] == "Gas") / sum(
        r["dwelling_count"] for r in mfh)
    stock_dw = info["registry_mixed_use_dwellings"]
    estimates = {}
    for stage, quantile, efficiency in (("low", "q25", 0.92), ("central", "median", 0.88), ("high", "q75", 0.85)):
        mixed = demand[quantile] * gas_share * stock_dw / efficiency / 1e6
        estimates[stage] = gas_bridge(space, hot, efficiency, mixed)
    return evidence("P", estimates=estimates, mfh_gas_dwelling_share=gas_share,
                    mfh_gas_useful_kWh_dw=evidence("P", **demand),
                    boundary="Uses gas heated MFH SH + RegEner DHW quantiles, frame gas dwelling share "
                             "and registry mixed-use dwellings in the 26 matched communes. "
                             "Useful heat is converted to purchased fuel using 0.85–0.92 annual efficiency.")


def check_vaud(run, population, counts, cache, summary, common):
    electricity, gas, table = [], [], []
    all_names = [row["name"] for row in counts]
    for year in (2024, 2022):
        official = summary["electricity_distribution"][str(year)]
        for scope, names in (("clean", official["clean_communes"]), ("all", all_names)):
            weights, sfh, info = matched_domain(run, population, counts, names)
            meters = vaud_deliveries(cache / "vaud_27communes_elec_distribution.csv", year, names)
            bridge = electric_domain(run, weights, sfh, info, common)
            total = bridge["estimates_GWh_e"]["central"]["bridged_total"]
            dw = info["registry_all_res_dwellings"]
            observed = meters["menages_GWh"]
            water = compare("P", total, observed, score=False)
            intensive = compare("P", total * 1e6 / dw, observed * 1e6 / dw, score=False)
            record = evidence("P", year=year, scope=scope, modeled_year=2024, domain=info,
                              deliveries=evidence("I", **meters),
                          bridge=bridge, absolute_GWh=water, intensive_kWh_all_res_dw=intensive,
                          required_share_of_indefini=evidence("P", value=(
                              water["signed_error"] / meters["indefini_GWh"] if meters["indefini_GWh"] else None)),
                          boundary=("Clean GRD meter classification. 2022 is historical context for the matched "
                                    "domain and 2024 stock and weather." if scope == "clean" else
                                    "All-27 Ménages subtotal with the unallocated Indéfini pool shown separately. "
                                    "Household allocation of the pool is unidentified."))
            electricity.append(record)
            table.append(evidence("I", metric="GRD electricity meters", year=year, scope=scope, **meters))
            for stage, values in bridge["estimates_GWh_e"].items():
                scenario = compare("P", values["bridged_total"], observed, score=False)
                table.append(dict(scenario, metric="2024-model electricity bridge", year=year, scope=scope,
                                  scenario=stage, central_kWh_per_dw=intensive["modeled"], **values,
                                  scenario_signed_error_GWh=scenario["signed_error"]))
    for year in (2024, 2022):
        names = summary["gas_distribution"][str(year)]["clean_communes"]
        weights, sfh, info = matched_domain(run, population, counts, names)
        ids = {row["id_city"] for row in counts if row["name"] in names}
        bridge = gas_domain(run, weights, sfh, info, population, ids)
        meters = vaud_deliveries(cache / "vaud_27communes_gas_distribution.csv", year, names)
        all_meters = vaud_deliveries(cache / "vaud_27communes_gas_distribution.csv", year, all_names)
        total = bridge["estimates"]["central"]["bridged_total_GWh_fuel"]
        test = compare("P", total, meters["menages_GWh"], pct=15, score=year == 2024)
        efficiency = bridge["estimates"]["central"]["gas_boiler_efficiency"]
        regener = math.fsum(r["energy_heating_kWh_y"] + r["energy_hotwater_kWh_y"]
                            for r in population if r["id_city"] in ids and r["carrier_2024"] == "Gas")
        stock_reference = evidence(
            "S", GWh_fuel=regener / efficiency / 1e6, gas_boiler_efficiency=efficiency,
            boundary="RegEner space heat and DHW inputs, including imputed values, for gas-heated "
                     "GKAT 1020 buildings in the non-synthetic stock frame of the matched communes.")
        gas.append(evidence("P", year=year, modeled_year=2024, domain=info, bridge=bridge,
                            deliveries_26=evidence("I", **meters), deliveries_27=evidence("I", **all_meters),
                            regener_gkat1020=stock_reference, comparison=test))
        table.append(evidence("I", metric="GRD gas meters", scope="clean", year=year, **meters))
        for stage, values in bridge["estimates"].items():
            scenario = compare("P", values["bridged_total_GWh_fuel"], meters["menages_GWh"],
                               pct=15, score=year == 2024)
            table.append(dict(scenario, metric="2024-model gas bridge", scope="clean", year=year,
                              scenario=stage, bridged_total=values["bridged_total_GWh_fuel"], **values,
                              scenario_signed_error_GWh=scenario["signed_error"]))
    gas_test = gas[0]["comparison"]
    clean_electric = electricity[0]["intensive_kWh_all_res_dw"]
    return check(3, "Vaud electricity and natural gas meter bridges", ["I", "P", "C"], gas_test["status"],
                 f"2024 gas {gas_test['signed_error_pct']:+.1f}% versus the 26-commune meter total. "
                 f"Clean electricity bridge {clean_electric['signed_error_pct']:+.1f}% across 16 communes.",
                 dict(electricity=electricity, gas=gas, table=table, source=summary["source"],
                      gas_sector_boundary=evidence(
                          "P", boundary="Under Vaud's principal-customer meter reporting rule, apartment "
                                        "gas boilers billed through a property manager may be classified "
                                        "as non-household. The published totals cannot verify the share.",
                          source="https://www.vd.ch/fileadmin/user_upload/themes/environnement/energie/"
                                 "fichiers_pdf/Directive_Transmission_Donn%C3%A9es_Consommation_Production.pdf#page=11")))


def diurnal(values, slots):
    return np.bincount(slots, weights=values, minlength=96) / np.bincount(slots, minlength=96)


def normalized(values):
    return values / values.mean() if values.mean() > 0 else np.zeros_like(values)


def correlation(left, right):
    return np.corrcoef(left, right)[0, 1] if len(left) > 1 and left.std() > 0 and right.std() > 0 else None


def profile_metrics(modeled, reference, *, score):
    modeled, reference = map(np.asarray, (modeled, reference))
    norm_model, norm_ref = map(normalized, (modeled, reference))
    evening_sim, evening_ref = (100 * p[68:84].sum() / p.sum() for p in (modeled, reference))
    return evidence(
        "I", "diagnostic", modeled_kW_dw_96=modeled, reference_kW_dw_96=reference,
        modeled_P_over_mean_96=norm_model, reference_P_over_mean_96=norm_ref,
        RMSE_kW_dw=np.sqrt(np.mean((modeled - reference)**2)), RMSE_P_over_mean=np.sqrt(np.mean((norm_model - norm_ref)**2)),
        correlation_r=correlation(modeled, reference), evening_17_21_pct=compare("I", evening_sim, evening_ref,
                                                                               absolute=3, score=score),
        peak_mean=compare("I", norm_model.max(), norm_ref.max(), score=False))


def p99_mean(values):
    return np.quantile(values, 0.99) / values.mean()


def weekly_peak(values, calendar, mask):
    week_starts = calendar.day - calendar.weekday
    scores = []
    for first in np.unique(week_starts[mask]):
        window = values[mask & (week_starts == first)]
        if window.size in (668, 672, 676) and window.mean() > 0:
            scores.append(window.max() / window.mean())
    return np.median(scores) if scores else None


def residual_lag(values, calendar, lag_days, *, select=None):
    cold = (calendar.month <= 3) | (calendar.month >= 11)
    key = 96 * (2 * cold.astype(int) + (calendar.weekday >= 5)) + calendar.slot
    # Compare equal civil (day, slot) coordinates; average repeated autumn slots.
    idx = (calendar.day - calendar.day[0]) * 96 + calendar.slot
    if select is not None:
        values, key, idx = values[select], key[select], idx[select]
    group_counts = np.bincount(key)
    means = np.divide(np.bincount(key, weights=values), group_counts,
                      out=np.zeros(group_counts.size), where=group_counts > 0)
    residual = values - means[key]
    counts = np.bincount(idx)
    r = np.divide(np.bincount(idx, weights=residual), counts,
                  out=np.full(counts.size, np.nan), where=counts > 0)
    lag = lag_days * 96
    before, after = r[:-lag], r[lag:]
    valid = np.isfinite(before) & np.isfinite(after)
    return correlation(before[valid], after[valid])


def donor_diagnostic(run, replay, *, first=0):
    """Reshuffle three existing same-weekday donor weeks by building."""
    stock = run.stock
    profiles = replay.dwellings.profiles
    building = replay.dwellings.building
    sfh = np.array([r["dwelling_class"] == "SFH" for r in stock.rows])
    clock = run.calendar
    rng = np.random.default_rng(SEED)
    n_days = (clock.day - clock.day[0]) // 21
    phases = rng.integers(0, 3, size=(int(n_days[-1]) + 1, len(stock.rows)))
    mfh_weight = (stock.weight * ~sfh)[building]
    denominator = (stock.dw_weight * ~sfh).sum()
    randomized = np.zeros(len(clock.stamps))
    for start in range(0, len(clock.stamps), a3.WEEK):
        end = min(start + a3.WEEK, len(clock.stamps))
        region = slice(start, end)
        ix = slice(start + first, end + first)
        for name, pool in replay.pools.items():
            chosen = replay.spring[ix] == (name == "spring")
            weeks = phases[n_days[region][chosen]][:, building]
            steps = (replay.profile_steps[ix][chosen, None] + 672 * weeks) % (21 * 96)
            power = pool.meter[profiles, steps]
            randomized[np.flatnonzero(chosen) + start] = weighted_sum(power, mfh_weight) / denominator / 1000
    native = {}
    for season, pool in replay.pools.items():
        trace = weighted_sum(pool.meter[profiles].T, mfh_weight) / denominator / 1000
        native_cal = Calendar.from_stamps(tuple(pool.start + timedelta(minutes=15 * i) for i in range(len(trace))))
        mask = np.ones(len(trace), dtype=bool)
        native[season] = evidence("S", source_days=len(trace) / 96,
                                  weekly_peak_mean=weekly_peak(trace, native_cal, mask),
                                  lag7d_residual=native_lag(trace, native_cal, 7),
                                  lag21d_residual=native_lag(trace, native_cal, 21),
                                  lag21d_overlap_days=len(trace) / 96 - 21)
    return randomized, native


def native_lag(trace, clock, days):
    key = (clock.weekday >= 5) * 96 + clock.slot
    base = np.bincount(key, weights=trace, minlength=192) / np.bincount(key, minlength=192)
    residual = trace - base[key]
    lag = days * 96
    return correlation(residual[:-lag], residual[lag:])


def annual_private_kWh_by_dwelling(replay, first):
    """Accumulate the selected annual meter intervals before building aggregation."""
    profiles = replay.dwellings.profiles
    steps = replay.profile_steps[first:]
    spring = replay.spring[first:]
    annual = np.zeros(profiles.size)
    for name, pool in replay.pools.items():
        intervals = np.bincount(steps[spring == (name == "spring")], minlength=pool.meter.shape[1])
        annual += (pool.meter @ intervals)[profiles] * a3.WH_KWH
    return annual


def check_appliances(runs, replays, benchmark):
    groups, chart, wrappers = [], [], []
    for year, run in runs.items():
        stock = run.stock
        clock = run.calendar
        sfh = np.array([r["dwelling_class"] == "SFH" for r in stock.rows])
        replay = replays[year]
        first = len(replay.weather) - len(run.outdoor)
        randomized, native = donor_diagnostic(run, replay, first=first)
        private_by_dwelling = annual_private_kWh_by_dwelling(replay, first)
        building = stock.dwellings.building
        for kind, mask, label in (("sfh", sfh, "sfh_private"), ("mfh", ~sfh, "apartment_private")):
            ref = benchmark[label]
            boundary = ("EKZ SFH filters use registered devices. Unregistered electric heating, DHW or other "
                        "loads may remain; absolute SFH meter results are exploratory." if kind == "sfh" else
                        "Active EKZ apartment private meters. Model excludes shared laundry, common areas and DHW.")
            values = run.series["private_" + kind] / stock.dw_weight[mask].sum()
            building_means = distribution(run.energy["private"] / stock.dwellings.count, stock.dw_weight * mask)
            modeled = distribution(private_by_dwelling, (stock.weight * mask)[building])
            observed = ref["annual_kwh_per_dw_active"]
            annual = evidence("I", modeled_kWh_dw=modeled, observed_kWh_dw=observed,
                              building_mean_quantiles=building_means,
                              modeled_boundary="Annual kWh of individual simulated dwellings, each "
                                               "weighted by its building's Horvitz–Thompson weight.",
                              mean=compare("I", modeled["mean"], observed["mean"], score=False),
                              median=compare("I", modeled["median"], observed["median"], score=False),
                              n_EKZ_active=ref["n_active_ge200kwh"], n_EKZ_valid95=ref["n_total_valid95"])
            monthly = [dict(compare("I", values[clock.month == month].sum() * a3.DT_H /
                                    np.unique(clock.day[clock.month == month]).size,
                                    ref["monthly_kwh_per_dw_day"][str(month)], score=False), month=month)
                       for month in range(1, 13)]
            seasonal = {}
            for season, months in SEASONS.items():
                season_mask = np.isin(clock.month, months)
                rows = seasonal[season] = dict(
                    weekly_peak_mean=compare("I", weekly_peak(values, clock, season_mask),
                                             ref[season]["weekly_peak_to_mean_median"], pct=15, score=kind == "mfh"),
                    p99_mean=compare("I", p99_mean(values[season_mask]), ref[season]["p99_to_mean"], score=False))
                for day_type, select_day in (("weekday", clock.weekday < 5), ("weekend", clock.weekday >= 5),
                                              ("all", np.ones(clock.weekday.size, dtype=bool))):
                    mask_time = season_mask & select_day
                    wave = diurnal(values[mask_time], clock.slot[mask_time])
                    profile = profile_metrics(wave, ref[season][day_type]["kw_per_dw_96"], score=kind == "mfh")
                    rows[day_type] = profile
                    for slot in range(96):
                        chart.append(evidence(
                            "I", year=year, dwelling_type=kind.upper(), season=season, day_type=day_type,
                            slot=slot, civil_hour=slot / 4, model_kW_dw=wave[slot],
                            EKZ_kW_dw=profile["reference_kW_dw_96"][slot],
                            model_P_over_mean=profile["modeled_P_over_mean_96"][slot],
                            EKZ_P_over_mean=profile["reference_P_over_mean_96"][slot],
                        ))
                    if season in H0_SHAPES and day_type in H0_SHAPES[season]:
                        h0_share, h0_peak = H0_SHAPES[season][day_type]
                        profile["H0"] = evidence(
                            "P", evening_17_21_pct=compare("P", profile["evening_17_21_pct"]["modeled"],
                                                          h0_share, score=False),
                            diurnal_peak_mean=compare("P", profile["peak_mean"]["modeled"], h0_peak, score=False))
            lag7, lag21 = (residual_lag(values, clock, days) for days in (7, 21))
            groups.append(evidence("I", year=year, dwelling_type=kind.upper(), boundary=boundary, annual=annual,
                                   monthly_kWh_dw_day=monthly, profiles=seasonal,
                                   lag7d=compare("I", lag7, ref["resid_autocorr_lag7d"], score=False),
                                   lag21d=compare("I", lag21, ref["resid_autocorr_lag21d"], score=False)))
            if kind == "mfh":
                winter = np.isin(clock.month, (12, 1, 2))
                original_peak = weekly_peak(values, clock, winter)
                phased_peak = weekly_peak(randomized, clock, winter)
                original_lag, phased_lag = lag21, residual_lag(randomized, clock, 21)
                external_peak = ref["winter_djf"]["weekly_peak_to_mean_median"]
                wrappers.append(evidence(
                    "S", year=year, donor_households=len({hid for _, hid in replays[year].pools["winter"].keys}),
                    donor_trajectories=len(replays[year].pools["winter"].keys), replay_days=21,
                    winter_weekly_peak_mean=original_peak, EKZ_winter_weekly_peak_mean=external_peak,
                    phased_winter_weekly_peak_mean=phased_peak, phased_minus_original_peak_mean=phased_peak - original_peak,
                    original_minus_EKZ_peak_mean=original_peak - external_peak,
                    initial_gap_removed_pct=100 * (original_peak - phased_peak) / (original_peak - external_peak)
                    if original_peak != external_peak else None,
                    lag21d=original_lag, phased_lag21d=phased_lag, delta_lag21d=phased_lag - original_lag,
                    lag21d_DJF_pairs=residual_lag(values, clock, 21, select=winter),
                    phased_lag21d_DJF_pairs=residual_lag(randomized, clock, 21, select=winter),
                    native_pool=native, boundary="A3 picks from 16 distinct households and ten realizations. "
                    "The sensitivity redraws a 0/7/14-day offset by building every 21 days within the same donor; "
                    "weekday and slot remain fixed. Native runs span 24 days, leaving only three matched days "
                    "for lag 21. They cannot identify an annual source-package autocorrelation. Residuals remove "
                    "season regime × weekday/weekend × civil-slot mean, so cross-source lag is descriptive.",
                ))
    screen = [group["profiles"]["winter_djf"]["weekly_peak_mean"] for group in groups if group["dwelling_type"] == "MFH"]
    evening = [profile[day]["evening_17_21_pct"] for group in groups if group["dwelling_type"] == "MFH"
               for name, profile in group["profiles"].items() if name != "annual_all" for day in ("weekday", "weekend")]
    status = "investigate" if any(r["status"] == "investigate" for r in screen + evening) else "pass"
    return check(4, "Private non-HVAC profile and demand", ["I", "P", "S"], status,
                 f"MFH winter weekly peak/mean {screen[0]['modeled']:.2f} vs {screen[0]['observed']:.2f}. "
                 f"2024 lag 21 days {wrappers[0]['lag21d']:.3f}, phased {wrappers[0]['phased_lag21d']:.3f}.",
                 dict(groups=groups, replay_diagnostic=wrappers, diurnal_96=chart,
                      h0=evidence("P",
                                  source="https://www.bdew.de/energie/standardlastprofile-strom/",
                                  data_mirror="https://raw.githubusercontent.com/oemof/demandlib/master/src/"
                                              "demandlib/bdew/bdew_data/selp_series.csv",
                                  boundary="1999 German VDEW H0 base shape without annual seasonality scaling. "
                                           "Weekend averages Saturday and Sunday before scoring. "
                                           "H0 supplies an aggregate shape envelope.")))


def daily_averages(values, clock):
    day, inv = np.unique(clock.day, return_inverse=True)
    count = np.bincount(inv)
    return day, np.bincount(inv, weights=values) / count, inv


def hp_scop(run, year):
    hp = run.stock.hp
    heat, electricity = (run.energy[k][hp] for k in ("heat", "hp"))
    weight = run.stock.weight[hp]
    running = electricity > 0
    total = weighted_sum(heat, weight) / weighted_sum(electricity, weight)
    sfh = np.array([row["dwelling_class"] == "SFH" for row in run.stock.rows])[hp]
    split = {}
    for kind, mask in (("SFH", sfh), ("MFH", ~sfh)):
        selected = running & mask
        split[kind] = evidence("P", fleet_SCOP=weighted_sum(heat[mask], weight[mask]) /
                               weighted_sum(electricity[mask], weight[mask]),
                               building_SCOP=distribution(heat[selected] / electricity[selected], weight[selected]))
    return evidence("P", "pass" if 2.9 <= total <= 3.7 else "investigate", year=year, fleet_SCOP=total,
                    building_SCOP=distribution(heat[running] / electricity[running], weight[running]),
                    by_dwelling_type=split,
                    tolerance={"low": 2.9, "high": 3.7},
                    boundary="WPZ/OST space-heating context. Model numerator is delivered space heat; "
                             "denominator is A3 compressor electricity, excluding DHW and auxiliary pumps.",
                    source="https://www.ost.ch/de/forschung-und-dienstleistungen/technik/systemtechnik/ies/wpz/waermepumpen-feldmessung")


def check_hp(hindcast, production, klo_weather, klo_clock, benchmark):
    run = hindcast
    stock = run.stock
    sfh = np.array([r["dwelling_class"] == "SFH" for r in stock.rows])
    days, temp, inv = daily_averages(run.outdoor, run.calendar)
    _, klo_temp, _ = daily_averages(klo_weather.outdoor, klo_clock)
    winter = np.array([date.fromordinal(int(d)).month in (12, 1, 2) for d in days])
    results, table = [], []
    for kind, dwelling in (("sfh", sfh), ("mfh", ~sfh)):
        ref = benchmark["dedicated_hp_by_type"][kind]
        mask = stock.hp & dwelling
        series = run.series["hp_" + kind] / stock.dw_weight[mask].sum()
        days_kWh = np.bincount(inv, weights=series) * a3.DT_H
        bin_rows = []
        for b in ref["temp_bins"]:
            lo, hi = b["t_lo_C"], b["t_hi_C"]
            selected = (temp >= lo) & (temp < hi)
            klo = (klo_temp >= lo) & (klo_temp < hi)
            row = dict(compare("I", days_kWh[selected].mean() if selected.any() else None,
                               b["sh_est_kwh_dw_day"], score=False),
                       dwelling_type=kind.upper(), low_C=lo, high_C=hi, Pully_days=int(selected.sum()),
                       Pully_mean_C=temp[selected].mean() if selected.any() else None,
                       Kloten_days_from_intervals=int(klo.sum()), EKZ_staged_days=b["n_days"],
                       EKZ_staged_mean_C=b["t_mean_C"],
                       Kloten_mean_C_from_intervals=klo_temp[klo].mean() if klo.any() else None,
                       metric="daily_space_heat_kWh_e_dw")
            table.append(row)
            bin_rows.append(row)
        annual = distribution(run.energy["hp"] / stock.dwellings.count, stock.dw_weight * mask)
        sh_ref = ref["annual_space_heat_est_kwh_dw_dwelling_weighted"]
        mean = compare("I", annual["mean"], sh_ref, score=False)
        temperature_mask = temp[inv] < 2
        cold_p95 = np.quantile(series[temperature_mask], 0.95)
        peak = compare("I", cold_p95, ref["cold_lt2C_sh_est_p95_kw_dw"], pct=20)
        winter_slots = np.isin(run.calendar.month, (12, 1, 2))
        profile = profile_metrics(diurnal(series[winter_slots], run.calendar.slot[winter_slots]),
                                  ref["winter_djf_sh_est_kw_dw_96"], score=False)
        results.append(evidence(
            "I", dwelling_type=kind.upper(), boundary="Dedicated-meter summer-base subtraction estimates space heat. "
            "Pully model vs Kloten measurements. Cold P95 uses pooled 15-minute power (sum kW / sum dwellings) "
            "on days averaging <2°C in each location.",
            weighting_note=ref["weighting_note"],
            annual=evidence("I", modeled=annual, mean=mean, n_EKZ_meters=ref["n_meters"],
                            n_EKZ_dwellings=ref["n_dwellings_total"],
                            observed_total_before_subtraction=ref["annual_total_kwh_dw_dwelling_weighted"],
                            observed_meter_equal=ref["annual_space_heat_est_kwh_dw"],
                            observed_total_before_subtraction_meter_equal=ref["annual_total_kwh_dw"]),
            cold_p95_kW_e_dw=peak,
            cold_p95_kW_e_dw_meter_equal=evidence("P", observed=ref["cold_lt2C_sh_est_p95_kw_dw_meter_equal"],
                                                  boundary="Reference only, using equal weight per meter."),
            winter_slope_kWh_e_dw_day_K=compare("I", np.polyfit(temp[winter], days_kWh[winter], 1)[0],
                                                ref["winter_sh_slope_kwh_dw_day_K"], score=False),
            cold_C_hours_p95_kW_e_dw=evidence("P", value=np.quantile(series[run.outdoor < 2], 0.95)),
            ramp=evidence("P", max_positive_15min_kW_e_dw=np.diff(series).max(),
                          max_absolute_15min_kW_e_dw=np.max(np.abs(np.diff(series))),
                          EKZ_all_types_gross_kW_dw=benchmark["dedicated_hp"]["max_15min_ramp_kw_per_dw"],
                          boundary="Staged EKZ ramp combines types and retains DHW. A type-matched ramp is unavailable."),
            djf_96=profile, temperature_bins=bin_rows,
        ))
    scops = [hp_scop(hindcast, 2024), hp_scop(production, 2050)]
    cold = [g["cold_p95_kW_e_dw"] for g in results]
    status = "investigate" if any(g["status"] == "investigate" for g in cold + scops) else "pass"
    return check(5, "Heat pump operation, cold peak and seasonal efficiency", ["I", "P"], status,
                 f"Dwelling-weighted cold P95 signed error SFH {cold[0]['signed_error_pct']:+.1f}%, "
                 f"MFH {cold[1]['signed_error_pct']:+.1f}%. Space-heat SCOP {scops[0]['fleet_SCOP']:.2f} (2024).",
                 dict(groups=results, scop=scops, temperature_bins=table))


def cut_metrics(reference, test, cut, rest):
    event = slice(72, 72 + cut * 4)
    recovery_start = event.stop
    recovery = slice(recovery_start, recovery_start + rest * 4)
    first_recovery_hour = slice(recovery_start, min(recovery_start + 4, recovery.stop))
    peak = recovery_start + int(np.argmax(test[first_recovery_hour]))
    mask = cut_protocol(np.arange(96), cut, rest)
    withdrawn = (reference[mask] - test[mask]).sum() * a3.DT_H
    recovered = (test[~mask] - reference[~mask]).sum() * a3.DT_H
    return dict(
        evening_shed_over_ref_day_mean=(reference[event] - test[event]).mean() / reference.mean(),
        evening_shed_fraction_of_event_reference=1 - test[event].sum() / reference[event].sum(),
        evening_recovery_peak_vs_reference_18_20=test[peak] / reference[72:80].mean(),
        evening_recovery_peak_slot=peak, recovery_peak_minutes_after_cut=(peak - recovery_start) * 15,
        daily_energy_ratio=test.sum() / reference.sum(),
        daily_energy_payback_fraction=recovered / withdrawn if withdrawn > 0 else None,
        daily_energy_avoided_kWh_dw=withdrawn, daily_extra_recovery_kWh_dw=recovered,
        evening_event_recovery_peak_vs_reference_daily_peak=test[72:recovery.stop].max() / reference.max(),
        daily_peak_vs_reference_daily_peak=test.max() / reference.max(),
    )


def free_cooldown(stock, research):
    capacity = np.array([float(r["c_J_K"]) for r in stock.rows])
    ua = stock.heat_capacity / 24.3
    zeros = np.zeros(len(capacity))
    air, mass = zeros + 20.0, zeros + 20.0
    for _ in range(8):
        air, mass = stock.base_rc.step(air, mass, 5.0, zeros, zeros)
    tau = capacity / ua / 3600
    equivalent_tau = -2 / np.log((air - 5) / 15)
    schilt = a3.csv_rows(research / "Schilt_2026_tables3_4.csv")
    schilt_capacity = [float(row["Ci_Wh_m2living_K"]) for row in schilt]
    schilt_H = [float(row["H_building_W_K"]) for row in schilt]
    return evidence(
        "P", indoor_start_C=20, outdoor_C=5, internal_and_solar_gain_W=0, cooling_h=2,
        drop_K=distribution(20 - air, stock.weight), nominal_C_over_UA_h=distribution(tau, stock.weight),
        effective_2h_air_tau_h=distribution(equivalent_tau, stock.weight),
        capacity_Wh_per_m2_ERA_K=distribution(capacity / stock.area / 3600, stock.weight),
        meister=evidence("P", n_monitored_homes=15, approx_fig5_median_capacity_range_MJ_m2_ERA_K=[0.06, 0.54],
                         approx_fig5_median_capacity_range_Wh_m2_ERA_K=[0.06e6 / 3600, 0.54e6 / 3600],
                         most_Liestal_simulated_tau_above_h=50,
                         boundary="Visual range of monitored home median C/ERA. The >50 h context comes "
                                  "from Liestal simulations. Monitored two-hour drops are unavailable.",
                         source=str(research / "Meister_2026_bottomup.pdf")),
        schilt=evidence("P", n_homes=len({r["pilot"] for r in schilt}), n_home_seasons=len(schilt),
                        interior_Wh_m2_living_K_low_high=[min(schilt_capacity), max(schilt_capacity)],
                        heat_loss_W_K_low_high=[min(schilt_H), max(schilt_H)],
                        observed_exact_tau_h=None,
                        boundary="Living area is binned and differs from ERA. Table identification uses natural "
                                 "cool-downs, while simulation uses a fixed 15 K drive and zero gains.",
                        source="https://doi.org/10.1016/j.rset.2026.100160"),
    )


def check_sion(run, replay, calendar, cut_at, temp, staged, research):
    stock = run.stock
    stop = cut_at + 96
    inputs = replay.inputs(cut_at, stop)
    slots = calendar.slot[cut_at:stop]
    warm_start = cut_at - WARMUP
    n = len(stock.rows)
    initial = a3.ThermalState(np.full(n, 20.0), np.full(n, 20.0), np.zeros(n, dtype=bool))
    ideal_snapshot = a3.simulate(
        stock, replay.weather, replay.inputs(warm_start, cut_at), warm_start, initial,
        alpha=1.0, civil_slots=calendar.slot[warm_start:cut_at],
    ).final
    snapshots = {a3.ALPHA: run.cut_snapshot, 1.0: ideal_snapshot}
    den = stock.dw_weight[stock.hp].sum()
    references = {
        alpha: a3.simulate(stock, replay.weather, inputs, cut_at, snapshot, alpha=alpha, civil_slots=slots)
        for alpha, snapshot in snapshots.items()
    }

    def model_result(alpha, mask, cut, rest, observed):
        untreated = references[alpha]
        treated = a3.simulate(stock, replay.weather, inputs, cut_at, snapshots[alpha],
                              alpha=alpha, civil_slots=slots, hp_cut=mask)
        reference = weighted_sum(untreated.hp, stock.weight) / den / 1000
        test = weighted_sum(treated.hp, stock.weight) / den / 1000
        scores = {key: compare(
            "P", value, observed[key],
            pct=20 if key == "evening_recovery_peak_vs_reference_18_20" else None,
            absolute=1 if key == "evening_recovery_peak_slot" else None,
        ) for key, value in cut_metrics(reference, test, cut, rest).items()}
        hp = stock.hp
        drop = np.maximum((untreated.air[:, hp] - treated.air[:, hp]).max(axis=0), 0)
        thermal = evidence("P", **distribution(drop, stock.dw_weight[hp]),
                           p90=a3.weighted_quantile(drop, stock.dw_weight[hp], 0.90), max=drop.max(),
                           boundary="Maximum 24h indoor air drop vs paired reference per HP building, "
                                    "weighted by represented HP dwellings.")
        curve = dict(model_reference_kW_dw=reference, model_cut_kW_dw=test,
                     model_reference_normalized=reference / reference.mean(),
                     model_cut_normalized=test / reference.mean())
        return scores, thermal, curve

    results, chart = [], []
    for protocol, (cut, rest) in PROTOCOLS.items():
        field = staged[protocol]
        mask = cut_protocol(slots, cut, rest)
        ref_field = np.asarray(field["reference_kw_per_hh"])
        test_field = np.asarray(field["test_kw_per_hh"])
        observed = cut_metrics(ref_field, test_field, cut, rest)
        observed["evening_recovery_peak_vs_reference_18_20"] = field["evening_rebound_ratio_vs_ref_18_20"]
        scores, thermal, model_curve = model_result(a3.ALPHA, mask, cut, rest, observed)
        ideal_scores, ideal_thermal, ideal_curve = model_result(1.0, mask, cut, rest, observed)
        curve = dict(**model_curve, sion_reference_kW_dw=ref_field, sion_cut_kW_dw=test_field,
                     sion_reference_normalized=ref_field / ref_field.mean(),
                     sion_cut_normalized=test_field / ref_field.mean())
        csv_curve = {**curve, **{f"alpha_1_0_{key}": values for key, values in ideal_curve.items()}}
        curve_rows = [evidence("P", protocol=protocol, slot=int(slot), hour=slot / 4,
                               cut_active=bool(mask[slot]), **{k: v[slot] for k, v in csv_curve.items()}) for slot in slots]
        chart.extend(curve_rows)
        results.append(evidence("P", protocol=protocol, cut_hours=cut, rest_hours=rest,
                                n_sion_households=73, weather_mean_C=temp,
                                modeled_date=calendar.stamps[cut_at].date().isoformat(),
                                first_recovery_peak_search_minutes=60,
                                scores=scores, thermal_drop=thermal, curve_96=evidence("P", **curve, cut_active=mask),
                                alpha_1_0=evidence("P", scores=ideal_scores, thermal_drop=ideal_thermal,
                                                   curve_96=evidence("P", **ideal_curve),
                                                   warmup_days=WARMUP // a3.STEPS_DAY),
                                field_source_image=field["source_image"]))
    screen = [r["scores"][key]["status"] for r in results
              for key in ("evening_recovery_peak_vs_reference_18_20", "evening_recovery_peak_slot")]
    ratios = [r["scores"]["evening_recovery_peak_vs_reference_18_20"] for r in results]
    ideal_ratios = [r["alpha_1_0"]["scores"]["evening_recovery_peak_vs_reference_18_20"] for r in results]
    timing_difference = max(abs(scores["recovery_peak_minutes_after_cut"]["signed_error"])
                            for r in results for scores in (r["scores"], r["alpha_1_0"]["scores"]))
    return check(6, "Sion controlled interruption, rebound and free cool-down", ["P"],
                 "investigate" if "investigate" in screen else "pass",
                 "Transfer diagnostic. Rebound (α=0.25 / α=1.0 / Sion): "
                 + "; ".join(f"{cut}h cut {base['modeled']:.3f}× / {ideal['modeled']:.3f}× / {base['observed']:.3f}×"
                             for cut, base, ideal in zip((1, 2), ratios, ideal_ratios))
                 + f". Peak timing within {timing_difference:g} min.",
                 dict(protocols=results, sion_cut_rebound_96=chart, cooldown=free_cooldown(stock, research),
                      transfer=evidence("P", boundary="The 73-home Sion study used a different, similar reference "
                                        "day and the field curves include on/off heat pumps and domestic hot-water "
                                        "tanks. The model measures space-heating compressor loads with a mechanical "
                                        "TRV (α=0.25) and an ideal thermostat (α=1.0). Each cut and its paired reference "
                                        "share weather, appliance profiles and starting states. The ideal thermostat "
                                        "is warmed up for 14 days before the trial. Field curves are digitized at "
                                        "quarter-hour resolution.",
                                        source="https://pmc.ncbi.nlm.nih.gov/articles/PMC7592190/")))


def pv_inventory(path):
    return {r["egid"]: number(r["solar_potential_kWh"]) or 0.0 for r in a3.csv_rows(path)}


def pv_metrics(run, year, potentials):
    weights = run.stock.weight
    pv = run.energy["pv"]
    generation = weighted_sum(pv, weights)
    self_use = weighted_sum(run.energy["self_consumed"], weights)
    installed = weighted_sum(run.pv_kwp, weights)
    exposed = weighted_sum(run.pv_kwp * run.pv_exposure, weights)
    monthly = {m: row["pv"] / 1000 for m, row in run.monthly.items()}
    clock = run.calendar
    profile = diurnal(run.series["pv"] / 1000, clock.slot)
    solar_potential = np.array([potentials.get(r["egid"], 0.0) for r in run.stock.rows])
    paired = (solar_potential > 0) & (run.pv_kwp > 0)
    paired_actual = weighted_sum(pv, weights * paired) / 1e6
    paired_half = weighted_sum(solar_potential / 2 * run.pv_exposure, weights * paired) / 1e6
    peak_slot = int(profile.argmax())
    winter = sum(monthly[m] for m in (12, 1, 2))
    winter_half = sum(monthly[m] for m in (10, 11, 12, 1, 2, 3))
    paired_comparison = compare("S", paired_actual, paired_half, score=False)
    paired_comparison.update(
        n_paired_sample=int(paired.sum()), paired_generation_coverage_pct=100 * paired_actual / (generation / 1e6),
        boundary="Half the inventory Sonnendach annual kWh potential, on simulated adopters with "
                 "positive source potential. Historical potential is prorated by calendar operating exposure; "
                 "historical simulated output uses each interval after commissioning.",
    )
    return evidence(
        "P", year=year, weighted_adopters=weighted_sum(run.pv_kwp > 0, weights),
        year_end_nameplate_MWp=installed / 1000, equivalent_exposed_nameplate_MWp=exposed / 1000,
        generation_GWh_e=generation / 1e6, behind_meter_self_consumed_GWh_e=self_use / 1e6,
        self_consumption_pct=100 * self_use / generation,
        yield_year_end_kWh_kWp=generation / installed, yield_exposure_kWh_kWp=generation / exposed,
        monthly_generation_GWh_e=monthly, winter_DJF_share_pct=100 * winter / (generation / 1e6),
        winter_Oct_Mar_share_pct=100 * winter_half / (generation / 1e6),
        annual_mean_MW_96=profile, profile_peak_hour=peak_slot / 4,
        clock="Europe/Zurich civil time" if year == 2024 else "TMYx local standard time",
        half_sonnendach=paired_comparison,
    )


def vaud_solar(path):
    rows = a3.csv_rows(path)
    out = {}
    for year in (2022, 2023, 2024):
        year_rows = [row for row in rows if int(row["Année"]) == year and row["Catégorie"] == "Solaire"]
        production = math.fsum(float(row["Production [MWh]"]) for row in year_rows)
        consumption = math.fsum(float(row["Autoconsommation [MWh]"]) for row in year_rows)
        end = math.fsum(float(row["Puissance électrique installée [MW]"]) for row in year_rows)
        average = (end + out[year - 1]["year_end_MWp"]) / 2 if year - 1 in out else None
        out[year] = evidence("I", communes=len({r["Commune"] for r in year_rows}),
                             year_end_MWp=end, approximate_midyear_MWp=evidence("P", value=average),
                             production_GWh_e=production / 1000, self_consumed_GWh_e=consumption / 1000,
                             self_consumption_pct=100 * consumption / production,
                             yield_year_end_kWh_kWp=production / end,
                             yield_approx_midyear_kWh_kWp=evidence("P", value=production / average if average else None),
                             boundary="Official all-sector GRD meter aggregation across the 27 communes.")
    return out


def check_pv(hindcast, production, cache, inventory):
    potentials = pv_inventory(inventory)
    early = pv_metrics(hindcast, 2024, potentials)
    future = pv_metrics(production, 2050, potentials)
    official = vaud_solar(cache / "vaud_27communes_solar_production.csv")
    observed = official[2024]
    realized = observed["yield_approx_midyear_kWh_kWp"]["value"]
    early_yield = early["yield_exposure_kWh_kWp"]
    differences = dict(
        Vaud_2024_compare_yield=compare("P", early_yield, realized, score=False),
        Vaud_2024_compare_self_consumption=compare("P", early["self_consumption_pct"], observed["self_consumption_pct"],
                                                  score=False),
        SFOE_2024_compare_yield=dict(compare("P", early_yield, 820, score=False),
                                     source="https://pubdb.bfe.admin.ch/de/publication/download/12222"),
        future_TMY_south_context=compare("S", future["yield_exposure_kWh_kWp"], 1147, score=False),
    )
    return check(7, "PV yield, self-consumption and intraday timing", ["S", "I", "P"], "diagnostic",
                 f"2024 residential exposure-adjusted yield {early_yield:,.0f} vs "
                 f"{realized:,.0f} kWh/kWp across all Vaud sectors. Self-consumption {early['self_consumption_pct']:.1f}%.",
                 dict(hindcast=early, production_PV50=future, vaud_all_sectors=official, comparisons=differences,
                      boundaries=evidence("P", historical="PopSynth assigns summed PV capacity to the earliest "
                                          "installation date per EGID, so later additions can enter the hindcast early. "
                                          "Vaud uses an average of two year-end balances as the midyear proxy.",
                                          self_consumption="Building coincidence uses private non-HVAC, "
                                          "modeled electric heating and any modeled cooling. Shared laundry, "
                                          "common areas and DHW remain outside the PV meter boundary."),
                      walch=evidence("P", Aargau_16_roofs_annual_bias_pct=16,
                                     interpretation="Higher errors in winter for 15° flat-roof placements. "
                                     "Swiss winter-half context of ~27% is Oct–Mar; DJF is reported separately.",
                                     winter_half_context_pct=27,
                                     source="https://graphsearch.epfl.ch/en/publication/394751fc-9a22-41c4-9df6-4daf20b975ec",
                                     winter_context_source="https://www.admin.ch/de/nsb?id=84108")))


def cooling_ledger(run, annual, winter):
    scaled = annual * run.stock.weight
    largest = int(scaled.argmax())
    return dict(cooling_GWh_e=scaled.sum() / 1e6, winter_cooling_MWh_e=weighted_sum(winter, run.stock.weight) / 1000,
                top_building_egid=run.stock.rows[largest]["egid"],
                top_building_share_pct=100 * scaled[largest] / scaled.sum() if scaled.sum() else None)


def check_cooling(production, ablation):
    run = production
    active = cooling_ledger(run, run.energy["cool"], run.winter_cooling)
    legacy = cooling_ledger(run, run.energy["legacy_cool"], run.energy["legacy_winter_cool"])
    staged = {row["stage"]: row for row in ablation["stages"]}
    before, repair, after = [staged[name] for name in (
        "A0_legacy_baseline", "A1_era_repair", "A3_heating_season_prod")]
    return check(
        8, "Passive summer overheating and reversible-HP cooling", ["P"], "diagnostic",
        f"Free-running (no cooling or summer heating): "
        f"{run.summer['passive']['above_28_occupied_dwelling_K_h']:,.0f} occupied dwelling-K-h "
        f"above 28°C. Full reversible-HP cooling {active['cooling_GWh_e']:.3f} GWh.",
        dict(
            passive=evidence("P", **run.summer["passive"], annual_cooling_GWh_e=0.0,
                             label="Free-running (no cooling or summer heating)",
                             boundary="June through August with space heating and cooling disabled, "
                                      "initialized from the June 1 annual state with cooling already off."),
            full_reversible_HP=evidence("P", **run.summer["active"], **active,
                                        sample_reversible_HP_buildings=int(run.stock.hp.sum())),
            partial_expected_50pct=evidence(
                "P", **{key: 0.5 * (value + run.summer["no_cooling"][key])
                        for key, value in run.summer["active"].items()},
                cooling_GWh_e=0.5 * active["cooling_GWh_e"],
                winter_cooling_MWh_e=0.5 * active["winter_cooling_MWh_e"],
                boundary="Expected exposure for an independent 50% reversible share among HP buildings. "
                         "A3 buildings are thermally independent. The paired endpoints retain space heating "
                         "and vary only the availability of cooling."),
            legacy_A0=evidence("P", **run.summer["legacy"], **legacy),
            ablation_reference=evidence("P", A0_cooling_GWh_e=before["hp_cool_gwh_e"],
                                        A0_winter_cooling_MWh_e=before["win_cool_mwh_e"],
                                        A1_repair_only_cooling_GWh_e=repair["hp_cool_gwh_e"],
                                        A1_repair_only_winter_cooling_MWh_e=repair["win_cool_mwh_e"],
                                        A3_cooling_GWh_e=after["hp_cool_gwh_e"],
                                        A3_winter_cooling_MWh_e=after["win_cool_mwh_e"],
                                        boundary="A0→A1 isolates the ERA correction. A1→A3 adds renovation-coupled "
                                                 "UA and heating-season damping. Both A0 and A3 are replayed for shares."),
            external=evidence("P", occupied_air_temperature_thresholds_C=[26, 28],
                              boundary="Same 2050 stock, occupancy, blinds, airing and Lausanne TMYx in each run. "
                                       "Overheating uses modeled zone air temperature. SIA 180 compliance also "
                                       "depends on operative temperature and comfort category. ResCool and Silva "
                                       "provide passive cooling context and have different weather and stock assumptions.",
                              resCool="https://www.aramis.admin.ch/Texte/?ProjectID=44741",
                              silva="https://www.sciencedirect.com/science/article/pii/S0360132321009665"),
        ),
    )


def json_value(value):
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, np.ndarray):
        return json_value(value.tolist())
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if isinstance(value, np.generic):
        return json_value(value.item())
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def write_results(report, output):
    output.mkdir(parents=True, exist_ok=True)
    report = json_value(report)
    tables = output / "validation_tables"
    tables.mkdir(exist_ok=True)
    checks = {record["check"]: record["metrics"] for record in report["checks"]}
    sources = {
        "scorecard": report["scorecard"],
        "vintage_heating": checks[2]["distributions"],
        "vaud_meter_bridge": checks[3]["table"],
        "ekz_diurnal_96": checks[4]["diurnal_96"],
        "ekz_hp_temp_bins": checks[5]["temperature_bins"],
        "sion_cut_rebound_96": checks[6]["sion_cut_rebound_96"],
    }
    for filename, rows in sources.items():
        a3.write_csv(tables / f"{filename}.csv", rows)
    (output / "validation_report.json").write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def run_suite(args):
    cache = args.cache_dir
    swiss = read_json(cache / "swiss_open_benchmarks.json")
    vaud = read_json(cache / "vaud_27communes_summary.json")
    audit = read_json(args.popsynth_dir / "summary_base_year.json")
    communes = [dict(row, id_city=row.get("id_city") or row[""])
                for row in a3.csv_rows(args.popsynth_dir / "A_D_counts_by_municipality.csv")]
    population = load_2024_stock(args.inventory)
    sample = sample_2024(population)
    sample_2050 = a3.load_sample(args.sample_csv, None)
    if len(sample_2050) != N_SAMPLE:
        raise ValueError(f"A3 production reference requires {N_SAMPLE} sampled buildings")
    weather, clock = load_historical_weather(cache / "meteoswiss_puy_2023_2024_hourly.csv")
    klo_weather, klo_clock = load_historical_weather(cache / "meteoswiss_klo_2023_2024_hourly.csv", include_warmup=False)
    tmy = a3.load_weather(args.epw, args.solar_csv)
    tmy_clock = Calendar.from_stamps(tmy.starts)
    pools = {season: a3.load_profiles(args.appliance_root, season) for season in ("winter", "spring")}
    survey, housing, apertures, _ = a3.load_survey(args.survey_csv, args.raw_survey_csv, args.crosswalk_csv)
    outside = outside_meter_pool(args.appliance_root, pools)
    d24 = a3.assign_dwellings(sample, pools, survey, housing)
    d50 = a3.assign_dwellings(sample_2050, pools, survey, housing)
    stock = a3.Stock(sample, d24, apertures)
    stock_2050 = a3.Stock(sample_2050, d50, apertures)
    legacy = a3.Stock(stage_rows(sample_2050, STAGES[0]), d50, apertures, damped_heating_season=False)
    replay = civil_replay(weather, clock, pools, d24, args.weekend_enabled)
    replay_2050 = a3.Replay.build(tmy, pools, d50, args.weekend_enabled)
    cut_at, cut_temp = choose_sion_day(weather, clock)

    print(f"Running 2024 Hindcast Lite with {len(sample)} buildings and 35,136 quarter-hours", flush=True)
    hindcast = run_annual(stock, replay, clock, outside=outside, historical=True, cut_at=cut_at)
    print("Running 2050 A3 production, passive and legacy ERA ablation on the staged 480-building sample", flush=True)
    production = run_annual(stock_2050, replay_2050, tmy_clock, passive=True, legacy_stock=legacy)
    dashboard = read_json(args.study_dir / "dashboard_data.json")
    ablation = read_json(args.study_dir / "baseline_ablation.json")
    expected = dashboard["annual_baseline"]["total"]
    actual = closure_metrics(production)["annual_MWh"]
    parity = {
        "useful_heat_MWh_th": compare("C", actual["heat"], expected["useful_heat_mwh_th"], absolute=0.01),
        "hp_heating_MWh_e": compare("C", actual["hp"], expected["hp_heating_mwh_e"], absolute=0.01),
        "hp_cooling_MWh_e": compare("C", actual["cool"], expected["hp_cooling_mwh_e"], absolute=0.01),
        "pv50_generation_MWh_e": compare("C", actual["pv"], expected["pv_50"]["generation_mwh"], absolute=0.01),
    }
    ekz = swiss["ekz_2024"]
    print("Scoring the eight checks against the staged measurements", flush=True)
    checks = [
        check_stock(population, hindcast, weather, audit),
        check_heating(hindcast, production, args.research_dir, args.snapshot_dir),
        check_vaud(hindcast, population, communes, cache, vaud, ekz["common_areas_mfh"]),
        check_appliances({2024: hindcast, 2050: production}, {2024: replay, 2050: replay_2050}, ekz),
        check_hp(hindcast, production, klo_weather, klo_clock, ekz),
        check_sion(hindcast, replay, clock, cut_at, cut_temp, swiss["sidqi_2020"], args.research_dir),
        check_pv(hindcast, production, cache, args.inventory),
        check_cooling(production, ablation),
    ]
    score = [{key: row[key] for key in ("check", "title", "classes", "status", "summary")} for row in checks]
    return dict(
        schema_version=1, study="Lausanne 480 P0 baseline validation", classes=CLASSES,
        semantics="Every classified record applies its class and status to its fields unless a nested record "
                  "declares its own class. Signed errors are model minus reference. Scenario ranges are "
                  "sensitivity bounds. HT standard errors are design-based and exclude model uncertainty.",
        provenance=dict(inventory=str(args.inventory), study_dir=str(args.study_dir), cache_dir=str(cache),
                        popsynth_dir=str(args.popsynth_dir), research_dir=str(args.research_dir),
                        sample_2050=str(args.sample_csv), appliances=str(args.appliance_root),
                        survey=str(args.survey_csv), tmy=str(args.epw), tmy_solar=str(args.solar_csv),
                        ekz=ekz["source"], sidqi=swiss["sidqi_2020"]["source"], vaud=vaud["source"],
                        meteoswiss_metadata=swiss["meteoswiss"]),
        production_parity=parity,
        scorecard=score, status_counts=dict(Counter(row["status"] for row in score)), checks=checks,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study-dir", type=Path, default=a3.OUTPUT)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--inventory", type=Path, default=INVENTORY)
    parser.add_argument("--snapshot-dir", type=Path, default=SNAPSHOT)
    parser.add_argument("--popsynth-dir", type=Path, default=POPSYNTH)
    parser.add_argument("--research-dir", type=Path, default=RESEARCH)
    parser.add_argument("--sample-csv", type=Path)
    parser.add_argument("--epw", type=Path, default=a3.EPW)
    parser.add_argument("--solar-csv", type=Path)
    parser.add_argument("--appliance-root", type=Path, default=a3.APPLIANCE_ROOT)
    parser.add_argument("--survey-csv", type=Path, default=a3.SURVEY)
    parser.add_argument("--raw-survey-csv", type=Path, default=a3.RAW_SURVEY)
    parser.add_argument("--crosswalk-csv", type=Path, default=a3.CROSSWALK)
    parser.add_argument("--weekend-enabled", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args(argv)
    args.output_dir = args.output_dir or args.study_dir
    args.cache_dir = args.cache_dir or args.study_dir / "validation_cache"
    args.sample_csv = args.sample_csv or args.study_dir / "herus_480_sample.csv"
    args.solar_csv = args.solar_csv or args.study_dir / "lausanne_solar_8760h.csv"
    report = run_suite(args)
    write_results(report, args.output_dir)
    print("\nP0 Validation Scorecard")
    for row in report["scorecard"]:
        classes = "/".join(row["classes"])
        print(f"{row['check']}. [{classes}] {row['status'].upper():12s} {row['title']}")
        print(f"   {row['summary']}")
    print(f"\nReport and CSVs written under {args.output_dir}")


if __name__ == "__main__":
    main()
