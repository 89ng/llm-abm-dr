"""Compile a fitted population, simulate it, or reproduce the Lausanne benchmark."""
import csv
from pathlib import Path
from collections import Counter

from .compiler import ROOT


def extract_sample(destination):
    sample = ROOT / "outputs/lausanne_480_study_2026-11-29/herus_480_sample.csv"
    census = ROOT / "HERUS_ABM_data/UrbanTwin HERUS ABM input/synthetic_households_matched_growth1pct.csv"
    with sample.open(encoding="utf-8-sig") as f:
        buildings = {row["egid"]: row for row in csv.DictReader(f)}
    with census.open(encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r["BuildingEGID"] in buildings
                and r["is_matched_to_dwelling"].lower() == "true" and int(r["ActivationYear"]) <= 2050]
    counts = Counter(r["BuildingEGID"] for r in rows)
    if (len(buildings) != 480 or len(rows) != 1837 or len({r["DwellingID"] for r in rows}) != 1837
            or counts != {k: int(v["matched_household_count"]) for k, v in buildings.items()}):
        raise ValueError(f"Unexpected HERUS sample: {len(rows)} rows, {len(counts)} buildings")
    for row in rows:
        source = buildings[row["BuildingEGID"]]
        row["w_h"] = source["w_h"]
        row["dwelling_class"] = source["dwelling_class"]
    with Path(destination).open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _memory(pid):
    """Sample proportional and resident memory of the whole process tree (Linux)."""
    root = Path(f"/proc/{pid}")
    try:
        stats = {line.split(":")[0]: int(line.split()[1]) for line in (root/"smaps_rollup").read_text().splitlines()
                 if line.startswith(("Rss:", "Pss:"))}
        children = set()
        for child_file in (root/"task").glob("*/children"):
            children.update(child_file.read_text().split())
    except (OSError, ProcessLookupError):
        return 0, 0
    pss, rss = stats.get("Pss", 0), stats.get("Rss", 0)
    for child in children:
        cp, cr = _memory(child)
        pss += cp
        rss += cr
    return pss, rss


def benchmark(output, workers):
    import json
    import os
    import subprocess
    import sys
    import time
    from .compiler import PYTHON, THREADS

    output.mkdir(parents=True, exist_ok=True)
    roster = output / "sample.csv"
    extract_sample(roster)
    bundle = output / "bundle"
    env = dict(os.environ, **THREADS, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ROOT/"src"),
               MPLCONFIGDIR=str(output/"mpl"))
    def measure(python, *args):
        proc = subprocess.Popen([str(python), "-B", "-m", "urban_energy.nonhvac_fast.cli",
                                 *map(str, args)], env=env)
        peak = [0, 0]
        while proc.poll() is None:
            peak = list(map(max, peak, _memory(proc.pid)))
            time.sleep(.1)
        if proc.returncode:
            raise RuntimeError(f"Benchmark subprocess exited {proc.returncode}")
        return dict(peak_pss_mib=peak[0]/1024, peak_rss_mib=peak[1]/1024)
    start = time.perf_counter()
    compile_stats = measure(PYTHON, "compile", roster, bundle)
    compile_stats["wall_seconds"] = time.perf_counter()-start
    compile_stats["in_process_seconds"] = json.loads((bundle/"timing.json").read_text())["seconds"]
    result = dict(households=1837, days=365, household_days=1837*365, buildings=480, start_date="2050-01-01",
                  seed=42, mode="summary", chunk_size=8, weekday_cluster_override=None,
                  weekend_daytime_correction=False, base_sensible_fraction=.90, wet_sensible_fraction=.50,
                  winter_week="Jan 15-21, HT-weighted private meter, 15-minute slots",
                  apartment_definition="HERUS prepared housing_type. MFH uses sampled building dwelling_class.",
                  baseline_ms_per_household_day={"frozen": 788., "cached": 59.4},
                  memory="Process tree MiB sampled every 100 ms. RSS counts shared pages in each process.",
                  compile=compile_stats, manifest=json.loads((bundle/"manifest.json").read_text()), runs=[])
    for count in (1, workers):
        directory = output / f"workers-{count}"
        stats = measure(sys.executable, "simulate", bundle, directory, "--workers", count, "--mode", "summary")
        elapsed = json.loads((directory/"timing.json").read_text())["seconds"]
        rate = elapsed*1000/result["household_days"]
        stats.update(workers=count, seconds=elapsed, ms_per_household_day=rate,
                     speedup_vs_frozen=788/rate, speedup_vs_cached=59.4/rate)
        result["runs"].append(stats)
        physical = json.loads((directory/"summary.json").read_text())
        if result.get("physical", physical) != physical:
            raise RuntimeError("Worker count changed results")
        result["physical"] = physical
        print(stats, flush=True)
    one, multi = [r["seconds"]*151293/1837 for r in result["runs"]]
    result["census_151293x365_seconds"] = dict(single=one, local_multi=multi, ideal_64=one/64,
        extrapolated_64_at_local_efficiency=multi*workers/64,
        assumption="Simulation only. Linear in dwelling count. RCP estimates assume equal per-core speed.")
    (output/"benchmark_summary.json").write_text(json.dumps(result, indent=2)+"\n")


def main():
    import argparse
    import json
    from time import perf_counter
    from . import ApplianceParameters, compile_population, simulate
    from .compiler import SIMULATOR

    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    c = actions.add_parser("compile")
    c.add_argument("roster", type=Path)
    c.add_argument("--survey", type=Path)
    c.add_argument("--buildings", type=Path)
    s = actions.add_parser("simulate")
    s.add_argument("bundle", type=Path)
    s.add_argument("--mode", choices=("full", "summary", "shards", "buildings"), default="summary")
    s.add_argument("--params", type=Path)
    s.add_argument("--chunk-size", type=int, default=8)
    s.add_argument("--start-date", default="2050-01-01")
    s.add_argument("--days", type=int, default=365)
    s.add_argument("--weekday-cluster-override", type=int, choices=[0])
    s.add_argument("--weekend-daytime-correction", action="store_true")
    b = actions.add_parser("benchmark")
    b.add_argument("--output", type=Path, default=ROOT/"outputs/fast_nonhvac_benchmark")
    sync = actions.add_parser("sync")
    sync.add_argument("--simulator-root", type=Path, default=SIMULATOR)
    for cmd in c, s, sync:
        cmd.add_argument("output", type=Path)
    for cmd in c, s:
        cmd.add_argument("--seed", type=int, default=42)
    for cmd, default in ((b, 12), (s, 1)):
        cmd.add_argument("--workers", type=int, default=default)
    a = parser.parse_args()
    if a.action == "benchmark":
        return benchmark(a.output, a.workers)
    if a.action == "sync":
        return ApplianceParameters.from_simulator_package(a.simulator_root).to_json(a.output)
    start = perf_counter()
    if a.action == "compile":
        compile_population(a.roster, a.output, survey=a.survey, buildings=a.buildings, seed=a.seed)
    else:
        params = ApplianceParameters.from_json(a.params) if a.params else None
        simulate(a.bundle, params, mode=a.mode, output=a.output, start_date=a.start_date, n_days=a.days,
                 workers=a.workers, chunk_size=a.chunk_size, seed=a.seed,
                 weekday_cluster_override=a.weekday_cluster_override,
                 weekend_daytime_correction=a.weekend_daytime_correction)
    (a.output/"timing.json").write_text(json.dumps(dict(seconds=perf_counter()-start))+"\n")


if __name__ == "__main__":
    main()
