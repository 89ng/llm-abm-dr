"""Independent comparison of two completed study matrices and shared warmup states.

Run with the project's WSL Python. This script does not import study simulation
code, invoke the runner, or modify frozen matrices or their outputs.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import yaml


METRICS = (
    "thermal_kWh", "hvac_final_kWh", "hvac_electricity_kWh", "hvac_gas_kWh",
    "hvac_oil_kWh", "hvac_district_kWh", "hvac_biomass_kWh", "hvac_other_kWh",
    "hvac_unknown_kWh", "non_hvac_kWh", "occupied_cold_degree_hours",
    "occupied_hot_degree_hours", "occupied_degree_hours", "uncomfortable_occupied_s",
    "ordinary_requests", "ordinary_applied", "capacity_limited_h", "mean_temperature_C",
)
PROTOCOL = ("dr_accepted", "dr_declined", "dr_withdrawn", "dr_apply_executed",
            "dr_apply_rejected", "restore_executed", "restore_rejected")
MODE_ORDER = ("ideal_room_tracking", "wcc_fixed_terminal",
              "wcc_proportional_terminal", "wcc_hysteresis_terminal")
MODE_NAMES = {"ideal_room_tracking": "理想室温跟踪", "wcc_fixed_terminal": "固定末端 WCC",
              "wcc_proportional_terminal": "比例末端 WCC", "wcc_hysteresis_terminal": "迟滞末端 WCC"}


def sha256(path):
    digest=hashlib.sha256()
    with open(path,"rb") as stream:
        for block in iter(lambda:stream.read(1024*1024),b""):
            digest.update(block)
    return digest.hexdigest()


def read_csv(path):
    with open(path,newline="",encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def stats(values):
    values=np.asarray(values,dtype=float)
    if not len(values):
        return {"n":0}
    if not np.all(np.isfinite(values)):
        raise ValueError("nonfinite comparison values")
    return {"n":int(len(values)),"mean":float(values.mean()),"sum":float(values.sum()),
        "min":float(values.min()),"q05":float(np.quantile(values,.05)),
        "q25":float(np.quantile(values,.25)),"median":float(np.median(values)),
        "q75":float(np.quantile(values,.75)),"q95":float(np.quantile(values,.95)),
        "max":float(values.max()),"max_abs":float(np.max(np.abs(values)))}


def _number(row,key):
    value=float(row[key])
    if not np.isfinite(value):
        raise ValueError(f"nonfinite metric {key}")
    return value


def load_matrix(path):
    path=Path(path).resolve()
    matrix=json.loads(path.read_text())
    tasks,results,paired={}, {}, {}
    for task in matrix["tasks"]:
        identity=(task["mode"],task["replicate_id"])
        if identity in tasks:
            raise ValueError(f"duplicate mode/replicate in {path}: {identity}")
        fingerprint=hashlib.sha256(json.dumps({k:v for k,v in task.items() if k!="task_sha256"},sort_keys=True).encode()).hexdigest()
        if fingerprint!=task["task_sha256"]:
            raise ValueError(f"task fingerprint changed: {identity}")
        result=json.loads((Path(task["output_dir"])/"pair_result.json").read_text())
        if result.get("status")!="completed" or result.get("task_sha256")!=task["task_sha256"]:
            raise ValueError(f"task is incomplete or does not match frozen input: {identity}")
        checkpoint=Path(result["attempt_dir"])/"warmup/checkpoint.json"
        if sha256(checkpoint)!=result["shared_checkpoint_sha256"]:
            raise ValueError(f"recorded warmup checkpoint changed: {identity}")
        expected={(str(h),w) for h in task["household_ids"] for w in task["windows"]}
        actual=set()
        for row in read_csv(result["pair_metrics"]):
            key=(*identity,row["household_id"],row["window"])
            if key in paired:
                raise ValueError(f"duplicate metrics row {key}")
            if row["mode"]!=identity[0] or row["replicate_id"]!=identity[1] or row["task_id"]!=task["task_id"]:
                raise ValueError("metrics identity mismatch")
            for metric in METRICS:
                no,dr,delta=(_number(row,f"{a}_{metric}") for a in ("no_dr","dr","delta"))
                if abs((dr-no)-delta)>1e-7*max(1.,abs(dr),abs(no)):
                    raise ValueError(f"recorded paired difference inconsistent: {key}/{metric}")
            actual.add((row["household_id"],row["window"]))
            paired[key]=row
        if actual!=expected:
            raise ValueError(f"household/window coverage changed: {identity}")
        tasks[identity],results[identity]=task,result
    return matrix,tasks,results,paired


def check_alignment(coarse,fine):
    cm,ct,cr,cp=coarse
    fm,ft,fr,fp=fine
    if set(ct)!=set(ft) or set(cp)!=set(fp):
        raise ValueError("matrix keys differ; complete matched mode/replicate/household/window coverage is required")
    for key in ("selected_ids","windows","warmup_days","evaluation_days","profile_version","base_seed","assumptions"):
        if cm.get(key)!=fm.get(key):
            raise ValueError(f"matrix scientific setting differs: {key}")
    scientific={p:h for p,h in cm["source_hashes"].items() if not p.startswith("src/urban_energy/study/")}
    if scientific!={p:h for p,h in fm["source_hashes"].items() if not p.startswith("src/urban_energy/study/")}:
        raise ValueError("scientific execution source hashes differ")
    bindings=[]
    for identity in sorted(ct):
        old,new=ct[identity],ft[identity]
        if cr[identity]["shared_checkpoint_sha256"]!=fr[identity]["shared_checkpoint_sha256"]:
            raise ValueError(f"full shared initial state differs: {identity}")
        for arm in ("no_dr","with_dr"):
            for task in (old,new):
                if sha256(task[f"{arm}_config"])!=task[f"{arm}_sha256"]:
                    raise ValueError("frozen arm config changed")
            oc=yaml.safe_load(Path(old[f"{arm}_config"]).read_text())
            nc=yaml.safe_load(Path(new[f"{arm}_config"]).read_text())
            if oc["scenario"]["decision_check_s"]!=cm["decision_check_s"] or nc["scenario"]["decision_check_s"]!=fm["decision_check_s"]:
                raise ValueError("configuration grid disagrees with matrix")
            oc["scenario"]["decision_check_s"]=nc["scenario"]["decision_check_s"]
            oc["outputs_dir"]=nc["outputs_dir"]
            if oc!=nc:
                raise ValueError(f"paired grid configs differ beyond evaluation grid and output path: {identity}/{arm}")
        bindings.append({"mode":identity[0],"replicate_id":identity[1],
            "shared_warmup_sha256":cr[identity]["shared_checkpoint_sha256"],
            "coarse_attempt":cr[identity]["attempt_dir"],"fine_attempt":fr[identity]["attempt_dir"]})
    return bindings


def compare_rows(coarse,fine):
    output=[]
    for key in sorted(coarse,key=lambda k:(MODE_ORDER.index(k[0]),k[1],int(k[2]),k[3])):
        old,new=coarse[key],fine[key]
        row=dict(mode=key[0],replicate_id=key[1],household_id=key[2],window=key[3])
        for metric in METRICS:
            for label,source in (("coarse",old),("fine",new)):
                for arm in ("no_dr","dr","delta"):
                    row[f"{label}_{arm}_{metric}"]=_number(source,f"{arm}_{metric}")
            row[f"effect_change_{metric}"]=row[f"fine_delta_{metric}"]-row[f"coarse_delta_{metric}"]
            for arm in ("no_dr","dr"):
                row[f"absolute_{arm}_change_{metric}"]=row[f"fine_{arm}_{metric}"]-row[f"coarse_{arm}_{metric}"]
        for metric in PROTOCOL:
            row[f"coarse_{metric}"]=_number(old,metric)
            row[f"fine_{metric}"]=_number(new,metric)
        output.append(row)
    return output


def restore_summary(tasks,results,mode):
    counts=Counter()
    accepted=0
    records=[]
    for identity,task in tasks.items():
        if identity[0]!=mode:
            continue
        checkpoint=json.loads((Path(results[identity]["attempt_dir"])/"with_dr/checkpoint.json").read_text())
        for part in checkpoint["dr_sessions"]["parts"].values():
            state=part.get("restore_state")
            counts["none" if state is None else state]+=1
            accepted+= "accept_dr" in part.get("settled",{})
            records.append({"replicate_id":identity[1],"household_id":part["household_id"],
                            "event_id":part["event_id"],"restore_state":state,
                            "control_state":part.get("control_state")})
    denominator=sum(value for key,value in counts.items() if key!="none")
    return {"final_restore_states":dict(counts),"accepted_person_events":int(accepted),
        "nonnull_restore_states":denominator,
        "superseded_fraction_of_nonnull_restore_states":counts["superseded"]/denominator if denominator else None,
        "superseded_fraction_of_acceptances":counts["superseded"]/accepted if accepted else None,
        "records":records}


def summarize(rows,coarse,fine,bindings):
    cm,ct,cr,_=coarse
    fm,ft,fr,_=fine
    modes={}
    focus=("thermal_kWh","hvac_final_kWh","hvac_electricity_kWh","occupied_degree_hours",
           "occupied_cold_degree_hours","occupied_hot_degree_hours","uncomfortable_occupied_s",
           "ordinary_requests","ordinary_applied")
    for mode in MODE_ORDER:
        matched=[r for r in rows if r["mode"]==mode]
        if not matched:
            continue
        data={"windows":{}}
        for window in ("pre_event","event","recovery","evaluation"):
            subset=[r for r in matched if r["window"]==window]
            metrics={}
            for metric in focus:
                entry={f"{grid}_{arm}":stats([r[f"{grid}_{arm}_{metric}"] for r in subset])
                       for grid in ("coarse","fine") for arm in ("no_dr","dr","delta")}
                entry["effect_change"]=stats([r[f"effect_change_{metric}"] for r in subset])
                entry["absolute_no_dr_change"]=stats([r[f"absolute_no_dr_change_{metric}"] for r in subset])
                entry["absolute_dr_change"]=stats([r[f"absolute_dr_change_{metric}"] for r in subset])
                repeat_means=[]
                for rid in sorted({r["replicate_id"] for r in subset}):
                    repeated=[r for r in subset if r["replicate_id"]==rid]
                    repeat_means.append({"replicate_id":rid,**{key:float(np.mean([r[f"{key}_{metric}"] for r in repeated]))
                        for key in ("coarse_no_dr","coarse_dr","coarse_delta","fine_no_dr","fine_dr","fine_delta","effect_change")}})
                entry["replicate_mean_effect_change"]=stats([r["effect_change"] for r in repeat_means])
                entry["replicate_means"]=repeat_means
                metrics[metric]=entry
            data["windows"][window]=metrics
        data["restore"]={"coarse":restore_summary(ct,cr,mode),"fine":restore_summary(ft,fr,mode)}
        evaluation=[r for r in matched if r["window"]=="evaluation"]
        data["protocol_counts"]={grid:{metric:int(sum(r[f"{grid}_{metric}"] for r in evaluation))
                                       for metric in PROTOCOL} for grid in ("coarse","fine")}
        data["household_max_sensitivity"]=[]
        for hid in sorted({r["household_id"] for r in evaluation},key=int):
            hrows=[r for r in evaluation if r["household_id"]==hid]
            entry={"household_id":hid}
            for metric in ("thermal_kWh","hvac_final_kWh","hvac_electricity_kWh","occupied_degree_hours"):
                worst=max(hrows,key=lambda r:abs(r[f"effect_change_{metric}"]))
                entry[metric]={"max_abs_effect_change":abs(worst[f"effect_change_{metric}"]),
                    "signed_effect_change_at_max":worst[f"effect_change_{metric}"],
                    "replicate_id_at_max":worst["replicate_id"],
                    "coarse_delta_at_max":worst[f"coarse_delta_{metric}"],
                    "fine_delta_at_max":worst[f"fine_delta_{metric}"],
                    "mean_effect_change":float(np.mean([r[f"effect_change_{metric}"] for r in hrows]))}
            data["household_max_sensitivity"].append(entry)
        modes[mode]=data
    return {"version":"independent_paired_grid_comparison_v1","households":len(cm["selected_ids"]),
        "replicates":len({r["replicate_id"] for r in rows}),"modes":modes,
        "matched_pair_windows":len(rows),"matched_full_checkpoint_bindings":bindings,
        "settings":{"preference":cm["assumptions"]["preference"],"warmup_days":cm["warmup_days"],
            "warmup_decision_check_s":fm["warmup_decision_check_s"],"evaluation_days":cm["evaluation_days"],
            "coarse_evaluation_s":cm["decision_check_s"],"fine_evaluation_s":fm["decision_check_s"],
            "physics_substep_s":cm["physics_substep_s"]},
        "interpretation":{"paired_effect":"DR minus no DR at each grid",
            "effect_change":"(fine DR - fine no DR) - (coarse DR - coarse no DR)",
            "grid_scope":"Changing the evaluation check grid changes policy observation, action timing and device controls together; legitimate behavior/ownership branches may change. This difference is not attributed solely to physical integration error.",
            "repeat_scope":"Replicate distributions condition on the same supplied tiled simulated activity trajectory and household sample; no population confidence intervals.",
            "carriers":"Delivered heat, final HVAC energy and electricity remain separate; unknown/other carrier accounting is retained in paired_grid.csv.",
            "restore_denominator":"nonnull_restore_states includes applied, superseded, pending and failed restore states; declined/zero-control records with null state are excluded. Superseded means later resident control ownership preserved."}}


def brief(summary):
    settings=summary["settings"]
    worst=max((r["thermal_kWh"]["max_abs_effect_change"],mode,r["household_id"],r["thermal_kWh"]["replicate_id_at_max"])
        for mode,data in summary["modes"].items() for r in data["household_max_sensitivity"])
    lines=["# 评价检查网格敏感性", "",
        f"同一份完整预热状态上，将评价检查间隔从 {settings['coarse_evaluation_s']} 秒细化到 {settings['fine_evaluation_s']} 秒后，"
        f"单户单次重复的最大 72 小时 DR 配对供热效应变化为 {worst[0]:.3f} kWh_th（{MODE_NAMES[worst[1]]}，家庭 {worst[2]}，{worst[3]}）。"
        "下表保留两种网格的绝对能量及 DR 配对变化，便于判断效应量对检查频率的依赖。", "",
        f"样本为 {summary['households']} 户、{summary['replicates']} 次条件随机重复、四种设备结构；采用 {settings['warmup_days']} 天、"
        f"{settings['warmup_decision_check_s']} 秒检查的共同预热，随后评价 {settings['evaluation_days']*24} 小时。"
        f"偏好温度 {settings['preference']['mean_C']:g}°C、舒适带 {settings['preference']['mean_C']-settings['preference']['low_offset_K']:g}–"
        f"{settings['preference']['mean_C']+settings['preference']['high_offset_K']:g}°C；热物理内部子步维持 {settings['physics_substep_s']} 秒。"
        f"已逐项验证 {len(summary['matched_full_checkpoint_bindings'])} 对完整预热检查点 hash 一致，科学执行源码一致，"
        "两种评价配置只改变检查间隔和输出目录。活动输入为同事提供的一天参数化随机模拟轨迹并重复铺展；天气为洛桑典型气象年。", "",
        "## 72 小时绝对供热与配对效应", "",
        "单位均为每户每次重复平均 kWh_th；配对效应 = DR − 无 DR；效应变化 = 300 秒配对效应 − 900 秒配对效应。", "",
        "| 设备 | 900s 无DR | 900s DR | 900s 配对 | 300s 无DR | 300s DR | 300s 配对 | 效应变化 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for mode,data in summary["modes"].items():
        x=data["windows"]["evaluation"]["thermal_kWh"]
        values=[x[k]["mean"] for k in ("coarse_no_dr","coarse_dr","coarse_delta","fine_no_dr","fine_dr","fine_delta","effect_change")]
        lines.append("| "+MODE_NAMES[mode]+" | "+" | ".join(f"{v:.3f}" for v in values)+" |")
    lines += ["", "## 事件、恢复及行为分支", "",
        "下表为细网格相对粗网格的配对效应变化。负能量变化表示细网格下 DR 的净能量差更低；正舒适变化表示额外有人冷热暴露增加。", "",
        "| 设备 | 事件供热变化 kWh_th/hh | 恢复供热变化 kWh_th/hh | 72h 电力变化 kWh/hh | 72h 舒适变化 K·h/hh | 900s DR普通请求/户 | 300s DR普通请求/户 | 900s superseded | 300s superseded |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for mode,data in summary["modes"].items():
        x=data["windows"]
        values=[x["event"]["thermal_kWh"]["effect_change"]["mean"],
            x["recovery"]["thermal_kWh"]["effect_change"]["mean"],
            x["evaluation"]["hvac_electricity_kWh"]["effect_change"]["mean"],
            x["evaluation"]["occupied_degree_hours"]["effect_change"]["mean"],
            x["evaluation"]["ordinary_requests"]["coarse_dr"]["mean"],
            x["evaluation"]["ordinary_requests"]["fine_dr"]["mean"]]
        rates=[data["restore"][g]["superseded_fraction_of_nonnull_restore_states"] for g in ("coarse","fine")]
        lines.append("| "+MODE_NAMES[mode]+" | "+" | ".join(f"{v:.4f}" for v in values)+" | "+
            " | ".join("无恢复状态" if v is None else f"{v:.1%}" for v in rates)+" |")
    lines += ["", "superseded 比例的分母为有非空恢复状态的 person-event；它表示后续居民动作已取得控制权，共享层保留该选择。",
        "检查频率会同时改变舒适反馈观察、动作时机和设备控制，合法的行为与控制权分支可能随之变化。本比较据此报告闭环网格敏感性；"
        "物理积分误差需要在固定动作条件下另行检验。随机重复分布只描述这批家庭、同一活动轨迹与既定先验下的变化。", "",
        "`paired_grid.csv` 保留每个家庭、设备、重复与窗口的两臂绝对值、配对差和差中差；`summary.json` 还给出每户最大敏感性、"
        "重复样本均值分布、接受/退出/普通动作和完整恢复状态。未知载体保留独立能量列。", ""]
    return "\n".join(lines)


def compare(coarse_path,fine_path,output_dir):
    coarse=load_matrix(coarse_path)
    fine=load_matrix(fine_path)
    bindings=check_alignment(coarse,fine)
    rows=compare_rows(coarse[3],fine[3])
    summary=summarize(rows,coarse,fine,bindings)
    summary["source_matrices"]={"coarse":{"path":str(Path(coarse_path).resolve()),"sha256":sha256(coarse_path)},
                                "fine":{"path":str(Path(fine_path).resolve()),"sha256":sha256(fine_path)}}
    output=Path(output_dir)
    if output.exists() and any(output.iterdir()):
        raise FileExistsError("comparison output is nonempty; choose a new directory to preserve previous evidence")
    output.mkdir(parents=True,exist_ok=True)
    with (output/"paired_grid.csv").open("w",newline="",encoding="utf-8") as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (output/"summary.json").write_text(json.dumps(summary,indent=2,ensure_ascii=False,allow_nan=False),encoding="utf-8")
    (output/"brief.md").write_text(brief(summary),encoding="utf-8")
    print(json.dumps({"matched_pair_windows":len(rows),"shared_warmup_pairs":len(bindings),"output_dir":str(output)}))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coarse",type=Path,required=True)
    parser.add_argument("--fine",type=Path,required=True)
    parser.add_argument("--output-dir",type=Path,required=True)
    args=parser.parse_args()
    compare(args.coarse,args.fine,args.output_dir)
