"""Prepare, plan, run and verify the six non-frozen Lausanne 2050 scenarios."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory

from . import regional_480 as study
from .herus_sampler import load_herus_population, transfer_sample, validate_transferred_sample

S1 = "1pct_m1m2m3_routine"
S2 = "2pct_m1m2m3_wfh"
LEGACY_PAIR = (S1, S2)
SAMPLE = "herus_480_sample.csv"
BUNDLE = "dashboard_data.json"
MANIFEST = "scenario_manifest.json"
HERUS_ROOT = Path("HERUS_ABM_data")
TWINS = study.APPLIANCE_ROOT.with_name("appliance_wfh_twins")
FROZEN_HASHES = {
    S1: {SAMPLE: "65d65441a857609806124f75f8bdb4c30fa69e83d005c4c70a0006a9750f927e",
         BUNDLE: "081fb7b9b6ae3550ab474c3b190065769dfd06dc14b554b6530effd89dddc555"},
    S2: {SAMPLE: "6746d866929f2ae99ca08d31049aa9768b60bea767ba2028290582fa8ea26c83",
         BUNDLE: "a0309e3f5db2b23e3decb78c6266ac5557c3b07d8cd51a11a046fd6a58ef4cd2"},
}


@dataclass(frozen=True)
class ScenarioSpec:
    id: str
    growth: str
    technology: str
    occupancy: str
    directory: Path

    @property
    def stock_key(self):
        return f"{self.growth}_{self.technology}"

    def sample_path(self, root):
        if self.technology == "te":
            return root / "designs" / self.stock_key / SAMPLE
        return root / SCENARIO_SPECS[S1 if self.growth == "1pct" else S2].directory / SAMPLE

    def labels(self):
        bau = self.growth == "1pct"
        climate = "TMYx" if bau else "CH2025 GWL 2.5"
        tech = "TE" if self.technology == "te" else "M1+M2+M3"
        routine = self.occupancy == "routine"
        en = "Routine" if routine else "Expanded WFH"
        zh = "常规作息" if routine else "扩大居家办公"
        pct = "1%" if bau else "2%"
        return dict(growth=self.growth, technology=self.technology, occupancy=self.occupancy,
                    label_en=f"{pct} {'BAU' if bau else 'Worst-case'} · {climate} · {tech} · {en}",
                    label_zh=f"{pct} {'照常发展' if bau else '最坏情景'} · {climate} · {tech} · {zh}",
                    short_en=f"{pct} · {tech} · {en}", short_zh=f"{pct} · {tech} · {zh}")


def _registry():
    for growth in ("1pct", "2pct"):
        for tech in ("te", "m1m2m3"):
            for mode in ("routine", "wfh"):
                key = f"{growth}_{tech}_{mode}"
                directory = {S1: Path("."), S2: Path("scenario_2pct_wfh")}.get(key, Path("scenarios") / key)
                yield key, ScenarioSpec(key, growth, tech, mode, directory)


SCENARIO_SPECS = dict(_registry())
SCENARIO_ORDER = tuple(SCENARIO_SPECS)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_frozen(root):
    for key, files in FROZEN_HASHES.items():
        for name, expected in files.items():
            path = root / SCENARIO_SPECS[key].directory / name
            if sha256(path) != expected:
                raise ValueError(f"frozen SHA-256 mismatch: {path}")


def check_destination(root, path):
    """Do not follow a redirected output path into a frozen study or another run."""
    resolved = path.resolve()
    s2 = (root / SCENARIO_SPECS[S2].directory).resolve()
    if (resolved == root.resolve() or resolved.is_relative_to(s2)
            or resolved != root.resolve() / path.relative_to(root)):
        raise ValueError(f"refusing frozen or redirected destination: {path}")


def prepare_design(root, growth, *, verify=False):
    spec = SCENARIO_SPECS[f"{growth}_te_routine"]
    path = spec.sample_path(root)
    check_destination(root, path.parent)
    frozen_path = SCENARIO_SPECS[f"{growth}_m1m2m3_routine"].sample_path(root)
    frozen = study.csv_rows(frozen_path)
    reference = load_herus_population(growth=growth, scenario="M1M2M3")
    target = load_herus_population(growth=growth, scenario="TE")
    if len(target) != {"1pct": 32145, "2pct": 40704}[growth]:
        raise ValueError(f"unexpected {growth} HERUS population size")
    draw = transfer_sample(target, reference, frozen)
    if not verify:
        path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=None if verify else path.parent) as temp:
        staged = Path(temp) / SAMPLE
        with staged.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(draw[0]))
            writer.writeheader()
            writer.writerows(draw)
        report = validate_transferred_sample(target, reference, study.csv_rows(staged))
        report["design"] = dict(growth=growth, scenario="TE", herus_seed=20000, thermal_seed=0,
                                reference_sha256=sha256(frozen_path), sample_sha256=sha256(staged))
        validation = staged.with_name("sample_validation.json")
        validation.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        for source in (staged, validation):
            dest = path.parent / source.name
            check_destination(root, dest)
            if dest.is_file() and sha256(dest) == sha256(source):
                continue
            if verify:
                raise ValueError(f"missing or stale design: {dest}")
            source.replace(dest)
    print(f"{spec.stock_key}: {report['sample_n']} draws, HT buildings {report['totals']['buildings']['weighted']}")
    return report


def simulation_args(root, spec):
    """All paths are stable across staging, including the shared design path."""
    args = ["--sample-csv", str(spec.sample_path(root)), "--growth", spec.growth,
            "--scenario", spec.technology.upper(), "--herus-seed", "20000",
            "--herus-root", str(HERUS_ROOT), "--appliance-root", str(study.APPLIANCE_ROOT),
            "--allow-factorized-fallback"]
    if spec.growth == "2pct":
        source = root / SCENARIO_SPECS[S2].directory
        args += ["--epw", str(source / "lausanne_ch2025_puy_gwl2p5.epw"),
                 "--solar-csv", str(source / "lausanne_solar_ch2025_gwl2p5_8760h.csv"),
                 "--weather-label", "CH2025 Pully GWL2.5 (morphed Lausanne AP TMYx)",
                 "--weather-summary-json", str(source / "ch2025_puy_gwl2p5_morph_summary.json")]
    else:
        args += ["--epw", str(study.EPW), "--solar-csv", str(root / "lausanne_solar_8760h.csv")]
    if spec.occupancy == "wfh":
        args += ["--wfh-twins-dir", str(TWINS), "--wfh-target-share", "0.65"]
    return args


def _input_paths(spec, args):
    for flag in ("--sample-csv", "--epw", "--solar-csv", "--weather-summary-json"):
        if flag in args:
            yield Path(args[args.index(flag) + 1])
    yield from (study.SURVEY, study.RAW_SURVEY, study.CROSSWALK)
    yield (HERUS_ROOT / "Urban Twin HERUS ABM output" / f"growth_{spec.growth}"
           / f"buildings_2050_{spec.technology.upper()}.csv")
    for kind in ("buildings_final", "households_matched"):
        yield HERUS_ROOT / "UrbanTwin HERUS ABM input" / f"synthetic_{kind}_growth{spec.growth}.csv"
    for pool in ([study.APPLIANCE_ROOT, TWINS] if spec.occupancy == "wfh" else [study.APPLIANCE_ROOT]):
        for season in ("winter", "spring"):
            for repeat in range(10):
                for name in ("manifest.json", "baseline.npz", "cycles.csv", "household_metadata.json"):
                    yield pool / season / f"r{repeat:03d}" / name


def _settings(root, spec, digest):
    args = simulation_args(root, spec)
    return dict(scenario_id=spec.id, arguments=args, weekend_enabled=True, arms=list(study.ARMS),
                inputs={str(p): digest(p) for p in _input_paths(spec, args)},
                simulator_sha256=digest(Path(study.__file__)))


OUTPUT_FILES = (BUNDLE, BUNDLE + ".gz", "annual_baseline.csv", "weekly_kpis.csv",
                "weekly_timeseries_15min.csv", "spatial_grids.csv", "buildings_table.csv", "equity.csv")


def verified_run(destination, settings):
    try:
        manifest = json.loads((destination / MANIFEST).read_text())
        return (isinstance(manifest, dict) and manifest.get("status") == "complete"
                and manifest.get("settings") == settings
                and manifest.get("outputs") == {name: sha256(destination / name) for name in OUTPUT_FILES})
    except (OSError, ValueError):
        return False


def _command(settings, destination):
    return [sys.executable, "-m", "urban_energy.study.regional_480",
            *settings["arguments"], "--output-dir", str(destination)]


def _run(root, spec, settings):
    dest = root / spec.directory
    check_destination(root, dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f".{spec.id}-", dir=dest.parent) as temp:
        stage = Path(temp) / "run"
        subprocess.run(_command(settings, stage), check=True)
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        manifest = dict(status="complete", settings=settings, code_revision=revision,
                        outputs={name: sha256(stage / name) for name in OUTPUT_FILES})
        (stage / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        check_destination(root, dest)
        # A failed simulation leaves any prior run untouched. Retain stale runs for inspection.
        if dest.exists() and any(dest.iterdir()):
            backup = dest.with_name(f".{dest.name}.previous-{Path(temp).name}")
            dest.rename(backup)
            try:
                stage.rename(dest)
            except OSError:
                backup.rename(dest)
                raise
        else:
            stage.rename(dest)
    print(f"Completed {spec.id}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study-dir", type=Path, default=study.OUTPUT)
    mode = parser.add_mutually_exclusive_group()
    for flag in ("--dry-run", "--prepare-only", "--verify-only"):
        mode.add_argument(flag, action="store_true")
    parser.add_argument("--only", choices=SCENARIO_ORDER)
    parser.add_argument("--missing-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    root = args.study_dir
    verify_frozen(root)
    try:
        selected = [s for s in SCENARIO_SPECS.values() if args.only in (None, s.id)]
        if not args.dry_run:
            for growth in dict.fromkeys(s.growth for s in selected if s.technology == "te"):
                prepare_design(root, growth, verify=args.verify_only)
        if args.prepare_only:
            return
        planned = []
        digest = cache(sha256)
        for spec in selected:
            if spec.id in LEGACY_PAIR:
                continue
            dest = root / spec.directory
            check_destination(root, dest)
            if args.dry_run and not dest.exists():
                settings = {"arguments": simulation_args(root, spec)}
            else:
                settings = _settings(root, spec, digest)
            if args.verify_only or args.resume or args.missing_only:
                if verified_run(dest, settings):
                    print(f"Verified {spec.id}")
                    continue
                if args.verify_only:
                    raise ValueError(f"missing or stale scenario: {spec.id}")
            planned.append((spec, settings))
            if args.dry_run:
                print(f"{spec.id} -> {dest}\n  {shlex.join(_command(settings, dest))}")
        if args.dry_run or args.verify_only:
            return
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = [pool.submit(_run, root, spec, settings) for spec, settings in planned]
            for future in futures:
                future.result()
    finally:
        verify_frozen(root)


if __name__ == "__main__":
    main()
