"""Run the standalone hourly rooftop PV model with local CSV inputs."""

import argparse
import csv
import json
import math
import os
import re
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from importlib.metadata import version
from pathlib import Path

from . import RoofPlane, prepare_weather, simulate_building


@dataclass(frozen=True)
class Building:
    egid: str
    active: bool
    installed_kwp: float | None = None
    coverage_fraction: float | None = None
    roof_egid: str | None = None
    activated_at: datetime | None = None


@contextmanager
def _rows(path, required):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        header = stream.readline()
        stream.seek(0)
        delimiter = ";" if header.count(";") > header.count(",") else ","
        reader = csv.DictReader(stream, delimiter=delimiter)
        missing = set(required) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{path}: missing CSV columns {', '.join(sorted(missing))}")
        yield reader


def _identifier(value):
    value = (value or "").strip()
    if not value:
        raise ValueError("missing building or roof identifier")
    if re.fullmatch(r"[0-9]+(?:\.0+)?", value):
        return str(int(value.split(".")[0]))
    return value


def _number(value):
    number = float((value or "").strip())
    if not math.isfinite(number):
        raise ValueError(f"expected a finite number, got {value!r}")
    return number


def _optional_number(row, key):
    return _number(row[key]) if (row.get(key) or "").strip() else None


def _check_fraction(value, label):
    if value is not None and not 0 < value <= 1:
        raise ValueError(f"{label} must be in (0, 1]")
    return value


def _boolean(value):
    value = (value or "").strip().lower()
    if value in {"true", "1"}:
        return True
    if value in {"false", "0"}:
        return False
    raise ValueError(f"expected true or false, got {value!r}")


def _activation(value):
    year = _number(value)
    if year == 0:
        return None
    if year < 2025 or year >= 2051 or not (year * 4).is_integer():
        raise ValueError(f"invalid REAL PV adoption quarter {value!r}")
    quarter = int((year % 1) * 4)
    return datetime(int(year), 1 + quarter * 3, 1)


def _system(row):
    roof_egid = row.get("roof_egid") or ""
    return {
        "installed_kwp": _optional_number(row, "installed_kwp"),
        "coverage_fraction": _check_fraction(
            _optional_number(row, "coverage_fraction"), "coverage_fraction"
        ),
        "roof_egid": _identifier(roof_egid) if roof_egid.strip() else None,
    }


def _buildings(args):
    selected = None
    if args.ids_file:
        with _rows(args.ids_file, ("egid",)) as rows:
            selected = {_identifier(row["egid"]) for row in rows}
        if not selected:
            raise ValueError(f"{args.ids_file}: provide at least one building ID")

    required = ("egid", "active") if args.stock else ("egid", "seed", "pv_adoptionYear")
    buildings = {}
    future_buildings = set()
    path = args.stock or args.real_snapshot
    with _rows(path, required) as rows:
        for row in rows:
            if args.real_snapshot and row["seed"].strip() != str(args.seed):
                continue
            egid = _identifier(row["egid"])
            if selected is not None and egid not in selected:
                continue
            if args.real_snapshot:
                synthetic = re.fullmatch(r"SYNB_(\d{4})_.*", egid)
                if synthetic and int(synthetic.group(1)) > args.year:
                    future_buildings.add(egid)
                    continue
            if egid in buildings:
                raise ValueError(f"{path}: duplicate building {egid}")
            try:
                if args.stock:
                    building = Building(egid, _boolean(row["active"]), **_system(row))
                else:
                    activation = _activation(row["pv_adoptionYear"])
                    active = activation is not None and activation.year <= args.year
                    building = Building(egid, active, activated_at=activation)
            except ValueError as exc:
                raise ValueError(f"{path}: building {egid}: {exc}") from exc
            buildings[egid] = building

    if selected is not None and (missing := selected - buildings.keys() - future_buildings):
        example = ", ".join(sorted(missing)[:5])
        raise ValueError(f"{path}: {len(missing)} selected buildings absent (e.g. {example})")
    if not buildings:
        raise ValueError(f"{path}: no buildings standing in the requested year match the selection")

    if args.system_overrides:
        seen = set()
        with _rows(args.system_overrides, ("egid",)) as rows:
            for row in rows:
                egid = _identifier(row["egid"])
                if egid not in buildings:
                    continue
                if egid in seen:
                    raise ValueError(f"{args.system_overrides}: duplicate building {egid}")
                seen.add(egid)
                try:
                    buildings[egid] = replace(buildings[egid], **_system(row))
                except ValueError as exc:
                    raise ValueError(f"{args.system_overrides}: building {egid}: {exc}") from exc
    return buildings.values()


def _roof_key(building):
    return building.roof_egid or building.egid


def _roof_planes(path, radiation_path, buildings):
    target_egids = {_roof_key(building) for building in buildings if building.active}
    roofs = defaultdict(list)
    if not target_egids:
        return roofs

    raw_planes = {}
    fields = ("GWR_EGID", "DF_UID", "FLAECHE", "KLASSE", "NEIGUNG", "AUSRICHTUNG")
    with _rows(path, fields) as rows:
        for row in rows:
            raw_egid = row["GWR_EGID"] or ""
            if not raw_egid.strip():
                continue
            egid = _identifier(raw_egid)
            if egid not in target_egids:
                continue
            roof_id = _identifier(row["DF_UID"])
            if roof_id in raw_planes:
                raise ValueError(f"{path}: duplicate roof plane {roof_id}")
            try:
                suitability = _number(row["KLASSE"])
                if not suitability.is_integer() or not 1 <= suitability <= 5:
                    raise ValueError("suitability class must be an integer from 1 to 5")
                if suitability < 3:
                    continue
                raw_planes[roof_id] = (
                    egid, _number(row["FLAECHE"]), _number(row["NEIGUNG"]),
                    _number(row["AUSRICHTUNG"]), int(suitability),
                )
            except ValueError as exc:
                raise ValueError(f"{path}: roof plane {roof_id}: {exc}") from exc

    months = defaultdict(dict)
    if radiation_path and raw_planes:
        with _rows(radiation_path, ("DF_UID", "MONAT", "MSTRAHLUNG_MONAT")) as rows:
            for row in rows:
                roof_id = _identifier(row["DF_UID"])
                if roof_id not in raw_planes:
                    continue
                month = _number(row["MONAT"])
                if not month.is_integer() or not 1 <= month <= 12:
                    raise ValueError(f"{radiation_path}: invalid month for roof {roof_id}")
                if month in months[roof_id]:
                    raise ValueError(f"{radiation_path}: duplicate month {int(month)} for roof {roof_id}")
                months[roof_id][int(month)] = _number(row["MSTRAHLUNG_MONAT"])

    for roof_id, (egid, area, tilt, azimuth, suitability) in raw_planes.items():
        radiation = None
        if radiation_path:
            if len(months[roof_id]) != 12:
                raise ValueError(f"{radiation_path}: roof {roof_id} needs 12 monthly radiation values")
            radiation = [months[roof_id][month] for month in range(1, 13)]
        roofs[egid].append(RoofPlane(area, tilt, azimuth, suitability, radiation))
    return roofs


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--epw", type=Path, required=True, help="local EPW weather file")
    parser.add_argument("--year", type=int, required=True, help="output calendar year")
    parser.add_argument("--roofs", type=Path, required=True, help="Sonnendach roof-plane CSV")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--stock", type=Path, help="CSV of buildings and their active PV systems")
    source.add_argument("--real-snapshot", type=Path, help="one REAL buildings_2050 scenario CSV")
    parser.add_argument("--seed", type=int, help="replication seed for the REAL snapshot")
    parser.add_argument("--ids-file", type=Path, help="optional CSV with an egid column selecting buildings")
    parser.add_argument("--system-overrides", type=Path,
                        help="REAL-only CSV with sizing or roof proxies keyed by egid")
    parser.add_argument("--monthly-radiation", type=Path,
                        help="Sonnendach monthly CSV to calibrate modeled plane irradiation")
    parser.add_argument("--coverage", type=float,
                        help="default usable roof-area fraction when installed kWp is unknown")
    parser.add_argument("--module-efficiency", type=float, default=0.20, help="DC efficiency fraction")
    parser.add_argument("--performance-ratio", type=float, default=0.80, help="AC/DC loss factor")
    parser.add_argument("--output-dir", type=Path, required=True, help="new directory for results and settings")
    return parser


def _settings(args):
    settings = vars(args).copy()
    settings.pop("output_dir")
    settings = {
        key: str(value.resolve()) if isinstance(value, Path) else value
        for key, value in settings.items()
    }
    settings.update(
        pvlib_version=version("pvlib"),
        irradiance_source="epw_and_sonnendach_monthly" if args.monthly_radiation else "epw",
        time_convention="hourly interval starts in the EPW station's fixed local standard time",
    )
    return settings


def _run(args):
    destination = args.output_dir
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"output directory already exists: {destination}")
    buildings = _buildings(args)
    roofs = _roof_planes(args.roofs, args.monthly_radiation, buildings)
    weather = prepare_weather(args.epw, args.year)

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pv-", dir=destination.parent) as temporary:
        staging = Path(temporary) / "output"
        staging.mkdir()
        (staging / "settings.json").write_text(
            json.dumps(_settings(args), indent=2, allow_nan=False) + "\n", encoding="utf-8",
        )
        with (
            (staging / "hourly.csv").open("w", encoding="utf-8", newline="") as hourly,
            (staging / "summary.csv").open("w", encoding="utf-8", newline="") as summary,
        ):
            hourly_writer = csv.writer(hourly)
            hourly_writer.writerow(("timestamp", "egid", "ac_kw", "ac_kwh"))
            summary_writer = csv.writer(summary)
            summary_writer.writerow((
                "egid", "year", "active", "activated_at", "roof_egid", "suitable_area_m2",
                "installed_kwp", "coverage_fraction", "capacity_source", "annual_ac_kwh",
            ))
            for building in buildings:
                roof_egid = _roof_key(building)
                coverage = building.coverage_fraction
                try:
                    hourly_pv = simulate_building(
                        weather, roofs.get(roof_egid, ()), active=building.active,
                        installed_kwp=building.installed_kwp,
                        coverage_fraction=args.coverage if coverage is None else coverage,
                        module_efficiency=args.module_efficiency,
                        performance_ratio=args.performance_ratio,
                        calibrate_monthly=bool(args.monthly_radiation),
                        activated_at=building.activated_at if building.active else None,
                    )
                except ValueError as exc:
                    raise ValueError(f"building {building.egid} (roof EGID {roof_egid}): {exc}") from exc
                hourly_writer.writerows(
                    (timestamp.isoformat(), building.egid, kw, kwh)
                    for timestamp, kw, kwh in hourly_pv.itertuples(name=None)
                )
                size = hourly_pv.attrs
                summary_writer.writerow((
                    building.egid, args.year, building.active, building.activated_at,
                    roof_egid if building.active else None, size["suitable_area_m2"],
                    size["installed_kwp"], size["coverage_fraction"], size["capacity_source"],
                    hourly_pv["ac_kwh"].sum(),
                ))
        os.rename(staging, destination)
    print(f"Wrote {len(buildings)} buildings to {destination}")


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if args.real_snapshot:
        if args.seed is None:
            parser.error("--real-snapshot requires --seed")
        if not 2025 <= args.year <= 2050:
            parser.error("--real-snapshot supports years 2025–2050")
    elif args.seed is not None or args.system_overrides:
        parser.error("--seed and --system-overrides require --real-snapshot")
    try:
        _check_fraction(args.coverage, "--coverage")
        _check_fraction(args.module_efficiency, "--module-efficiency")
        _check_fraction(args.performance_ratio, "--performance-ratio")
        _run(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
