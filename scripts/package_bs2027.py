"""Build the offline runtime, audit the exact scientific inventory and seal bs2027.v1."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from urban_energy.study.bs2027 import describe, expected_files, validate_suite
from urban_energy.study.gate4_metrics import write_json

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import package_gate4 as pack

ROOT = Path(__file__).resolve().parents[1]


def stage(root: Path, repair: Path):
    script = Path("scripts/run_caas_qwen4_closed_loop.py")
    (root / "scripts").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / script, root / script)
    shutil.copyfile(ROOT / "outputs/qwen4_rcp_trial/model-files.json", root / "model-files.json")
    pack.wheelhouse(
        root / "wheelhouse", repair, study_modules=("bs2027", "bs2027_metrics", "bs2027_audit")
    )
    manifest = describe(root)
    if set(manifest["sha256"]) != expected_files():
        raise ValueError("Unexpected BS 2027 file inventory")
    for name in expected_files():
        pack.check_content(name, (root / name).read_bytes())
    write_json(root / "suite.json", manifest)
    validate_suite(root / "suite.json")


def audit_archive(path: Path):
    pack.audit_archive(path, inventory=expected_files())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT / "outputs/bs2027_suite")
    parser.add_argument("--release", type=Path, default=ROOT / "outputs/bs2027_release")
    parser.add_argument("--payload-tool", type=Path, default=pack.PAYLOAD)
    parser.add_argument(
        "--json-repair-wheel",
        type=Path,
        default=(ROOT / "outputs/gate4_suite/wheelhouse/json_repair-0.64.0-py3-none-any.whl"),
    )
    parser.add_argument("--stage-only", action="store_true")
    args = parser.parse_args()
    stage(args.root.resolve(), args.json_repair_wheel)
    if not args.stage_only:
        pack.release(
            args.root.resolve(),
            args.release.resolve(),
            args.payload_tool,
            name="bs2027",
            inventory=expected_files(),
            validate=validate_suite,
        )
