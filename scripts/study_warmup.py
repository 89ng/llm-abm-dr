"""Independent warmup convergence checks on the existing shared runner.

Local WSL Bash (from the study worktree):
PYTHONPATH=src /home/zhang/llm_abm/.venv/bin/python scripts/study_warmup.py \
  --data-root /home/zhang/llm_abm/data/local --output-dir /path/to/warmup_review
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import hashlib
import json
import shutil
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import yaml

from urban_energy.contracts import ScenarioConfig
from urban_energy.simulation.runner import run_closed_loop
from urban_energy.study.cohort import audit_cohort,build_run_config,MODES
from urban_energy.study.normalization import load_inputs,freeze_profile


def save_json(path,value):
    Path(path).write_text(json.dumps(value,indent=2,sort_keys=True,allow_nan=False),encoding="utf-8")


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,allow_nan=False).encode()).hexdigest()


def run_case(task):
    out=Path(task["output_dir"]);out.mkdir(parents=True,exist_ok=True)
    fingerprint=digest(task["config"])
    if (out/"warmup_result.json").exists():
        old=json.loads((out/"warmup_result.json").read_text())
        if old.get("config_sha256")!=fingerprint:
            raise ValueError(f"warmup case changed:{out}")
        if old.get("status")=="completed":return old
        raise RuntimeError(f"previous case incomplete; preserve it and use another output:{out}")
    started=time.perf_counter()
    cfg=task["config"]
    (out/"config.yaml").write_text(yaml.safe_dump(cfg,sort_keys=False),encoding="utf-8")
    result={"task_id":task["task_id"],"mode":cfg["scenario"]["equipment_mode"],
        "warmup_days":task["warmup_days"],"initial_temperature_C":task["initial_temperature_C"],
        "status":"running","config_sha256":fingerprint}
    save_json(out/"warmup_result.json",result)
    try:
        status=asyncio.run(run_closed_loop(scenario=ScenarioConfig.model_validate(cfg["scenario"]),
            wiring=cfg["closed_loop"],run_dir=out,
            config_dir=out,repo_root=Path(task["repo_root"])))
        if status["status"]!="completed" or status["energy_balance_violations"]:
            raise RuntimeError(f"shared runner warmup failed:{status}")
        cp=json.loads((out/"checkpoint.json").read_text())
        ps=cp["resident_policy"]
        persons={p["household_id"]:p["person_id"] for p in cfg["scenario"]["persons"]}
        households={h["household_id"]:h for h in cfg["scenario"]["households"]}
        rows=[]
        for hid,state in cp["thermal_backend"]["state"]["households"].items():
            person=ps["persons"][persons[hid]]
            rows.append({"household_id":hid,"person_id":persons[hid],"t_air_C":state["t_air_C"],
                "target_C":state["room_target_C"],"latch_open":state["latch_open"],
                "C_J_K":households[hid]["C_J_K"],"UA_W_K":households[hid]["UA_W_K"],
                "storage_above_20C_kWh":households[hid]["C_J_K"]*(state["t_air_C"]-20)/3.6e6,
                "cumulative_thermal_kWh":state["cumulative_thermal_delivered_kWh"],
                "cumulative_non_hvac_kWh":state["cumulative_non_hvac_kWh"],
                "policy_decision_seq":person["decision_seq"],
                "policy_hazard_H":person["hazard_H"],
                "policy_hazard_threshold_E":person["hazard_threshold_E"],
                "policy_state_sha256":digest(person),
                "policy_rng_sha256":digest(ps["rng"]),
                "last_outcome_reason":person["last_outcome_reason"],
                "occupied_degree_hours":person["occupied_degree_hours"]})
        result.update(status="completed",steps=status["steps"],energy_balance_violations=0,
            elapsed_wall_s=time.perf_counter()-started,households=rows)
        save_json(out/"warmup_result.json",result)
        # This script owns these paths. Keep checkpoint + endpoint summary for
        # every case and lossless traces for one representative case.
        trace_manifest=[]
        for path in sorted((out/"trace").glob("*.jsonl")):
            if not path.resolve().is_relative_to(out.resolve()):
                raise ValueError("trace path escaped owned warmup output")
            original=path.read_bytes()
            record={"file":path.name,"bytes":len(original),
                "sha256":hashlib.sha256(original).hexdigest()}
            if task["retain_full"]:
                with path.open("rb") as source,gzip.open(str(path)+".gz","wb",compresslevel=5) as target:
                    shutil.copyfileobj(source,target)
            path.unlink()
            trace_manifest.append(record)
        result["raw_trace_bytes"]=sum(r["bytes"] for r in trace_manifest)
        result["retained_bytes"]=sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
        save_json(out/"trace_retention.json",{"policy":"lossless_gzip" if task["retain_full"] else "endpoint_checkpoint_and_warmup_summary",
            "original_files":trace_manifest})
        save_json(out/"warmup_result.json",result)
    except Exception:
        result.update(status="failed",error=traceback.format_exc(),elapsed_wall_s=time.perf_counter()-started)
        save_json(out/"warmup_result.json",result)
    return result


def compare(results,threshold=.1):
    by={}
    for result in results:
        if result["status"]!="completed":continue
        for row in result["households"]:
            by[(result["mode"],result["warmup_days"],result["initial_temperature_C"],row["household_id"])]=row
    comparisons=[]
    ids=sorted({key[3] for key in by},key=int)
    for mode in MODES:
        for hid in ids:
            for days in (7,14):
                comparisons.append(_comparison(by,mode,hid,"initial_temperature",(days,17.),(days,23.),threshold))
            for initial in (17.,23.):
                comparisons.append(_comparison(by,mode,hid,"warmup_duration",(7,initial),(14,initial),threshold))
    return [c for c in comparisons if c is not None]


def _comparison(by,mode,hid,kind,left,right,threshold):
    a=by.get((mode,*left,hid));b=by.get((mode,*right,hid))
    if a is None or b is None:return None
    delta=b["t_air_C"]-a["t_air_C"]
    return {"mode":mode,"household_id":hid,"comparison":kind,
        "left_warmup_days":left[0],"right_warmup_days":right[0],
        "left_initial_C":left[1],"right_initial_C":right[1],
        "left_temperature_C":a["t_air_C"],"right_temperature_C":b["t_air_C"],
        "delta_temperature_K":delta,"abs_delta_temperature_K":abs(delta),
        "temperature_converged":abs(delta)<=threshold,"threshold_K":threshold,
        "left_target_C":a["target_C"],"right_target_C":b["target_C"],
        "target_matches":a["target_C"]==b["target_C"],
        "latch_matches":a["latch_open"]==b["latch_open"],
        "delta_storage_kWh":a["C_J_K"]*delta/3.6e6,
        "left_policy_decisions":a["policy_decision_seq"],"right_policy_decisions":b["policy_decision_seq"],
        "policy_rng_matches":a["policy_rng_sha256"]==b["policy_rng_sha256"],
        "left_policy_last_outcome":a["last_outcome_reason"],"right_policy_last_outcome":b["last_outcome_reason"]}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root",type=Path,required=True)
    parser.add_argument("--output-dir",type=Path,required=True)
    parser.add_argument("--workers",type=int,default=2)
    parser.add_argument("--cohort-audit",type=Path)
    args=parser.parse_args()
    repo=Path(__file__).resolve().parents[1]
    out=args.output_dir;out.mkdir(parents=True,exist_ok=True)
    audit=json.loads(args.cohort_audit.read_text()) if args.cohort_audit else audit_cohort(args.data_root)
    eligible=sorted((r for r in audit["records"] if r["included"]),key=lambda r:(r["thermal"]["tau_h"],int(r["household_id"])))
    picked=[eligible[0],eligible[len(eligible)//2],eligible[-1]]
    ids=[r["household_id"] for r in picked]
    inputs=load_inputs(args.data_root)
    frozen=[freeze_profile(inputs.predicted[hid],"r000") for hid in ids]
    save_json(out/"frozen_profiles.json",[f.to_dict() for f in frozen])
    save_json(out/"selection.json",[{"household_id":r["household_id"],"tau_h":r["thermal"]["tau_h"],
        "carrier":r["thermal"]["carriers"][0]["carrier"],"heating_capacity_W":r["thermal"]["heating_capacity_W"]} for r in picked])
    tasks=[]
    for mode in MODES:
        for days in (7,14):
            for initial in (17.,23.):
                case=f"{mode}-d{days:02d}-T{int(initial)}"
                cfg=build_run_config(ids,frozen,mode,"r000",out,data_root=args.data_root,
                    dr_enabled=False,warmup_days=days,initial_temperature_offset_K=initial-20,
                    run_id=f"warmup-{mode}-r000")
                cfg["scenario"]["horizon_s"]=days*86400
                tasks.append({"task_id":case,"config":cfg,"warmup_days":days,
                    "initial_temperature_C":initial,"output_dir":str(out/case),"repo_root":str(repo),
                    "retain_full":mode=="wcc_proportional_terminal" and days==7 and initial==17.})
    save_json(out/"manifest.json",{"household_ids":ids,"cases":len(tasks),"replicate_id":"r000",
        "end_calendar":"2025-01-15T00:00:00+01:00","threshold_K":.1,
        "source_hashes":audit["summary"]["source_hashes"],"tasks":tasks,
        "interpretation":"Different initial states and exposure histories can produce different endogenous policy decisions; report targets/RNG as well as temperature. These checks are conditional on one frozen profile draw."})
    started=time.perf_counter();results=[]
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures=[pool.submit(run_case,task) for task in tasks]
        for future in as_completed(futures):
            result=future.result();results.append(result)
            print(json.dumps({k:result.get(k) for k in ("task_id","status","elapsed_wall_s")}),flush=True)
    rows=compare(results)
    with (out/"convergence_comparisons.csv").open("w",newline="",encoding="utf-8") as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    summary={"status":"completed" if all(r["status"]=="completed" for r in results) else "has_failures",
        "cases":len(results),"households":len(ids),"comparisons":len(rows),
        "temperature_nonconverged":sum(not r["temperature_converged"] for r in rows),
        "max_abs_delta_temperature_K":max(r["abs_delta_temperature_K"] for r in rows),
        "temperature_and_target_matches":sum(r["temperature_converged"] and r["target_matches"] for r in rows),
        "elapsed_wall_s":time.perf_counter()-started,"cases_result":results}
    save_json(out/"summary.json",summary)
    failed=[r for r in rows if not r["temperature_converged"] or not r["target_matches"]]
    lines=["# Warmup convergence checks","",
        f"The shared-runner check completed {len(results)} cases for {len(ids)} households across four equipment structures. Of {len(rows)} endpoint comparisons, {summary['temperature_nonconverged']} exceed the declared 0.1 K temperature tolerance. The largest difference is {summary['max_abs_delta_temperature_K']:.4f} K.","",
        "The three households span eligible-cohort minimum, median and maximum C/UA. Every case uses the same frozen predicted profile and behavior seed. Seven-day cases start January 8; fourteen-day cases January 1. All end January 15 at 00:00 local standard time, with the Lausanne TMY EPW sequence and the same tiled supplied simulated activity/occupancy day. Initial temperatures are 17°C and 23°C. Daily comfort feedback remains active; no DR is offered during warmup.","",
        "Initial-state comparisons use the same weather span; duration comparisons change the prior seven days of weather, policy exposure and random-stream progression. Differences therefore measure operational initialization sensitivity of the coupled behavior/thermal system. Target and RNG differences identify persistent behavior-history effects. C×ΔT/3.6e6 gives residual storage difference in kWh_th. Warmup energy is excluded from research outcomes.","",
        "| Device | Household | Contrast | Days L/R | Initial °C L/R | Final °C L/R | ΔT K | Targets °C L/R | Δstorage kWh_th |",
        "|---|---:|---|---|---|---|---:|---|---:|"]
    for r in failed:
        lines.append(f"| {r['mode']} | {r['household_id']} | {r['comparison']} | {r['left_warmup_days']}/{r['right_warmup_days']} | {r['left_initial_C']}/{r['right_initial_C']} | {r['left_temperature_C']:.3f}/{r['right_temperature_C']:.3f} | {r['delta_temperature_K']:.3f} | {r['left_target_C']}/{r['right_target_C']} | {r['delta_storage_kWh']:.3f} |")
    lines.extend(["","All checkpoints, frozen configurations, endpoint summaries, source hashes and a representative lossless trace are retained. Other full traces were compacted only inside these owned warmup directories after endpoint extraction. See convergence_comparisons.csv for every favorable and unfavorable comparison."])
    (out/"warmup_report.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    print(json.dumps({k:v for k,v in summary.items() if k!="cases_result"},indent=2),flush=True)


if __name__=="__main__":main()
