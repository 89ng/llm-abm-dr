"""Build and seal the Gate 4 deployment. No downloads, remote transport or job submission."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

import numpy as np

from urban_energy.study.gate4 import (
    GOLD,
    GROUPS,
    KIMI,
    describe,
    sha,
    validate_suite,
    write_json,
)

ROOT = Path(__file__).resolve().parents[1]
REPAIR_SHA = "3bf14cf14d8ae96f7bc467e6964d8accd52aaad084f973e38ebe4e43f9d051e4"
PAYLOAD = Path("/home/zhang/flow_flex/rcp_access/shared_skills/epfl-rcp/scripts/payload.py")
# Run-only wheel. Keep local preparation, fitted model execution and data joins out of the image.
MODULES = {
    "": "__init__ config",
    "behavior": "__init__ episodes interventions",
    "behavior/adapters": "__init__ activity_map data_quality epw hvac15min safe_json timegrid trace",
    "behavior/llm": "__init__ client decision_only decision_schema live_budget persona policy provider",
    "nonhvac_fast": "__init__ _defaults behavior compiler events ledger params traces",
    "parameters": "__init__",
    "simulation": "__init__ action_resolver dr_session llm_mock resident_runtime runner sources weather",
    "study": "__init__ comfort_metrics gate4 gate4_metrics warmup",
    "thermal": "__init__ backend carriers gains rc solar_gains state ventilation",
}
DIRECTORIES = ("contracts", "controls", "comfort", "replay", "telemetry", "parameters/thermal")


def wheelhouse(folder: Path, repair: Path, *, study_modules: tuple[str, ...] = ()):
    if sha(repair) != REPAIR_SHA:
        raise ValueError("Expected the locked json_repair 0.64.0 pure wheel")
    folder.mkdir(exist_ok=True)
    shutil.copyfile(repair, folder / "json_repair-0.64.0-py3-none-any.whl")
    with tempfile.TemporaryDirectory() as temp:
        build = Path(temp)
        src = ROOT / "src/urban_energy"
        files = [
            src / package / f"{name}.py" for package, names in MODULES.items() for name in names.split()
        ]
        files.extend(f for directory in DIRECTORIES for f in (src / directory).rglob("*.py"))
        files.extend(src / "study" / f"{name}.py" for name in study_modules)
        for f in files:
            dest = build / "src/urban_energy" / f.relative_to(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            ast.parse(f.read_text(), feature_version=(3, 10))
            shutil.copyfile(f, dest)
        (build / "pyproject.toml").write_text("""[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"
[project]
name = "urban-energy"
version = "0.1.0"
description = "Offline Gate 4 simulation and decision replay runtime"
requires-python = ">=3.10"
dependencies = ["numpy", "pydantic>=2.10,<3", "PyYAML", "openai", "httpx", "json-repair==0.64.0"]
[tool.setuptools.packages.find]
where = ["src"]
""")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--quiet",
                "--no-index",
                "--no-deps",
                "--no-build-isolation",
                "--no-cache-dir",
                "--wheel-dir",
                str(folder),
                str(build),
            ],
            check=True,
            env=dict(os.environ, SOURCE_DATE_EPOCH="1736895600", PIP_DISABLE_PIP_VERSION_CHECK="1"),
        )


def check_content(name: str, data: bytes):
    # Recursively inspect wheel members and string arrays, not just archive names.
    if re.search(
        r"apikey|data_survey_for_llm|(?:^|/)\.env|(?:^|/)raw/|\.pem$|\.key$", name, re.IGNORECASE
    ):
        raise ValueError("Disallowed payload path")
    if name.endswith((".whl", ".npz")):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for member in z.namelist():
                check_content(member, z.read(member))
        return
    if name.endswith(".npy"):
        array = np.load(io.BytesIO(data), allow_pickle=False)
        data = (str(array.dtype) + (str(array.tolist()) if array.dtype.kind in "US" else "")).encode()
    if re.search(rb"\b(?:Home|Address)\b|data_survey_for_llm\.csv|(?i:apikey\.txt)|/home/zhang/", data):
        raise ValueError("PII field, raw source or local path in " + name)
    if name.endswith((".json", ".jsonl")) and re.search(
        rb'(?i)"(?:home|address|postal_code|latitude|longitude|gps|api_?key)"\s*:', data
    ):
        raise ValueError("Disallowed resident field in " + name)


def expected_files():
    result = {
        KIMI,
        GOLD,
        "cohort.json",
        "january.epw",
        "nonhvac_bundle/population.npz",
        "nonhvac_bundle/manifest.json",
        "traces/traces.npz",
        "traces/household_metadata.json",
        "scripts/run_caas_qwen4_closed_loop.py",
        "model-files.json",
        "wheelhouse/json_repair-0.64.0-py3-none-any.whl",
        "wheelhouse/urban_energy-0.1.0-py3-none-any.whl",
    }
    for group in GROUPS:
        result.update((f"{group}/warmup.json", f"{group}/physics.json"))
        for arm in ("B", "P1"):
            result.update(
                f"{group}/{arm}/{f}"
                for f in (
                    "canonical_outputs.jsonl",
                    "decision_batches.jsonl",
                    "episodes.jsonl",
                    "paths.npz",
                    "reference.json",
                )
            )
    return result


def stage(root: Path, repair: Path):
    script = Path("scripts/run_caas_qwen4_closed_loop.py")
    (root / "scripts").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / script, root / script)
    shutil.copyfile(ROOT / "outputs/qwen4_rcp_trial/model-files.json", root / "model-files.json")
    wheelhouse(root / "wheelhouse", repair)
    manifest = describe(root)
    if set(manifest["sha256"]) != expected_files():
        raise ValueError("Unexpected deployment inventory")
    for name in expected_files():
        check_content(name, (root / name).read_bytes())
    write_json(root / "suite.json", manifest)
    validate_suite(root / "suite.json")


def audit_archive(archive: Path, *, inventory=None):
    expected = (expected_files() if inventory is None else inventory) | {"suite.json"}
    with tarfile.open(archive, "r:gz") as tar:
        for item in tar:
            if not item.isfile() or item.name not in expected:
                raise ValueError("Unexpected archive member")
            expected.remove(item.name)
            stream = tar.extractfile(item)
            if stream is None:
                raise ValueError("Unreadable archive member")
            check_content(item.name, stream.read())
    if expected:
        raise ValueError("Missing payload members")


def release(root: Path, out: Path, tool: Path, *, name="gate4", validate=validate_suite, inventory=None):
    validate(root / "suite.json")
    out.mkdir(exist_ok=True, parents=True)
    manifest, archive = out / f"{name}.json", out / f"{name}.tar.gz"
    if manifest.exists() or archive.exists():
        raise FileExistsError("Use an empty release directory")
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        m, a = Path(tmp) / manifest.name, Path(tmp) / archive.name
        for mode, extra in (
            ("inventory", ["--root", str(root), "--include", "."]),
            ("pack", ["--archive", str(a)]),
            ("verify", ["--archive", str(a)]),
        ):
            subprocess.run(
                [sys.executable, "-B", str(tool), mode, "--manifest", str(m), *extra], check=True
            )
        audit_archive(a, inventory=inventory)
        data = json.loads(m.read_text())
        if data["omitted"] or data["archive_sha256"] != sha(a):
            raise ValueError("Incomplete payload")
        a.replace(archive)
        m.replace(manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT / "outputs/gate4_suite")
    parser.add_argument("--release", type=Path, default=ROOT / "outputs/gate4_release")
    parser.add_argument("--payload-tool", type=Path, default=PAYLOAD)
    parser.add_argument("--json-repair-wheel", type=Path)
    parser.add_argument("--stage-only", action="store_true")
    opts = parser.parse_args()
    if opts.json_repair_wheel:
        stage(opts.root.resolve(), opts.json_repair_wheel)
    if not opts.stage_only:
        release(opts.root.resolve(), opts.release.resolve(), opts.payload_tool)
