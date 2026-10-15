"""Render paired study results without changing the simulation or its metrics.

Distributions describe conditional stochastic repeats and the selected household
sample. They are not population confidence intervals. Warmup is excluded by the
metrics module; plots retain both absolute arms and explicit paired differences.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import yaml

from .metrics import CARRIERS

MODE_NAMES = {
    "ideal_room_tracking": "Ideal room tracking",
    "wcc_fixed_terminal": "WCC: fixed terminal",
    "wcc_proportional_terminal": "WCC: proportional terminal",
    "wcc_hysteresis_terminal": "WCC: hysteresis terminal",
}
MODE_ORDER = list(MODE_NAMES)
BLUE, RED, GREY = "#245b85", "#bd4b37", "#697680"
CARRIER_COLORS = dict(zip(CARRIERS, ("#007c91", "#b48a2c", "#8a5b41", "#926bae", "#51945b", "#d48152", "#626a75")))
NUMERIC_METRICS = ("thermal_kWh", "hvac_final_kWh", "non_hvac_kWh",
    *[f"hvac_{c}_kWh" for c in CARRIERS], "occupied_cold_degree_hours",
    "occupied_hot_degree_hours", "occupied_degree_hours", "uncomfortable_occupied_s",
    "ordinary_requests", "ordinary_applied", "capacity_limited_h", "mean_temperature_C")


def read_csv(path):
    path = Path(path)
    if not path.exists():
        return []
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def numeric(row, key, default=0.):
    value = row.get(key)
    return default if value in (None, "", "None") else float(value)


def distribution(values):
    values = np.asarray(values, dtype=float)
    if not len(values):
        return {"n": 0}
    if not np.all(np.isfinite(values)):
        raise ValueError("nonfinite value in study result")
    return {"n": len(values), "mean": float(np.mean(values)), "sum": float(np.sum(values)),
        "min": float(np.min(values)), "q05": float(np.quantile(values, .05)),
        "q25": float(np.quantile(values, .25)), "median": float(np.median(values)),
        "q75": float(np.quantile(values, .75)), "q95": float(np.quantile(values, .95)),
        "max": float(np.max(values)), "std": float(np.std(values))}


def load_completed(matrix_path):
    matrix_path = Path(matrix_path)
    matrix = json.loads(matrix_path.read_text())
    tasks, results, rows, statuses = {}, {}, [], {}
    for task in matrix["tasks"]:
        tid = task["task_id"]
        result_path = Path(task["output_dir"]) / "pair_result.json"
        result = json.loads(result_path.read_text()) if result_path.exists() else {}
        statuses[tid] = result.get("status", "not_started")
        if statuses[tid] != "completed":
            continue
        if result.get("task_sha256") != task["task_sha256"]:
            raise ValueError(f"completed task fingerprint differs: {tid}")
        tasks[tid], results[tid] = task, result
        task_rows = read_csv(result["pair_metrics"])
        if any(r["task_id"] != tid for r in task_rows):
            raise ValueError(f"metrics task identity differs: {tid}")
        expected={(str(hid),window) for hid in task["household_ids"] for window in task["windows"]}
        if {(r["household_id"],r["window"]) for r in task_rows} != expected:
            raise ValueError(f"metrics household/window coverage differs: {tid}")
        required={f"{arm}_{key}" for arm in ("no_dr","dr","delta") for key in NUMERIC_METRICS}
        if any(not required.issubset(r) or any(r[k] in (None, "") for k in required) for r in task_rows):
            raise ValueError(f"missing numerical metric fields: {tid}")
        rows.extend(task_rows)
    if not results:
        raise ValueError("no completed pairs are available for analysis")
    unique = {(r["task_id"], r["household_id"], r["window"]) for r in rows}
    if len(unique) != len(rows):
        raise ValueError("duplicate household/window pair rows")
    return matrix, tasks, results, rows, statuses


def summarize(matrix, tasks, results, rows, statuses, carriers):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["mode"], row["window"]].append(row)
    modes = {}
    for mode in sorted({r["mode"] for r in rows}, key=MODE_ORDER.index):
        output = {"windows": {}, "carriers": {}}
        for window in ("evaluation", "pre_event", "event", "recovery"):
            subset = grouped[mode, window]
            output["windows"][window] = {key: {
                arm: distribution([numeric(r, f"{arm}_{key}") for r in subset])
                for arm in ("no_dr", "dr", "delta")}
                for key in NUMERIC_METRICS}
            # Separate stochastic-repeat variation of the selected-cohort mean
            # from variation of each household's mean effect across repeats.
            for key in ("thermal_kWh","hvac_final_kWh","hvac_electricity_kWh","occupied_degree_hours"):
                for grouping,label in (("replicate_id","between_replicate_mean_delta"),
                                       ("household_id","between_household_mean_delta")):
                    means=[]
                    for identity in sorted({r[grouping] for r in subset}):
                        means.append(float(np.mean([numeric(r,f"delta_{key}") for r in subset if r[grouping]==identity])))
                    output["windows"][window][key][label]=distribution(means)
        evaluation = grouped[mode, "evaluation"]
        output["households"] = len({r["household_id"] for r in evaluation})
        output["replicates"] = len({r["replicate_id"] for r in evaluation})
        output["household_replicate_pairs"] = len(evaluation)
        output["adverse_outcomes"] = {
            "higher_total_final_energy_pairs": sum(numeric(r, "delta_hvac_final_kWh") > 1e-8 for r in evaluation),
            "higher_occupied_discomfort_pairs": sum(numeric(r, "delta_occupied_degree_hours") > 1e-8 for r in evaluation),
            "lower_energy_and_higher_discomfort_pairs": sum(
                numeric(r, "delta_hvac_final_kWh") < -1e-8 and numeric(r, "delta_occupied_degree_hours") > 1e-8
                for r in evaluation),
            "unchanged_energy_pairs": sum(abs(numeric(r, "delta_hvac_final_kWh")) <= 1e-8 for r in evaluation),
        }
        for carrier in CARRIERS:
            subset = [r for r in evaluation if carriers.get(r["household_id"], "unknown") == carrier]
            output["carriers"][carrier] = {
                "households": len({r["household_id"] for r in subset}), "pairs": len(subset),
                "absolute_final_kWh": {arm: distribution([numeric(r, f"{arm}_hvac_final_kWh") for r in subset]) for arm in ("no_dr", "dr")},
                "delta_final_kWh": distribution([numeric(r, "delta_hvac_final_kWh") for r in subset]),
                "delta_electricity_kWh": distribution([numeric(r, "delta_hvac_electricity_kWh") for r in subset]),
            }
        counts = {key: int(sum(numeric(r, key) for r in evaluation)) for key in
            ("dr_accepted", "dr_declined", "dr_withdrawn", "dr_apply_executed",
             "dr_apply_rejected", "restore_executed", "restore_rejected")}
        offered, published, zero_offer = 0, 0, 0
        control_states, restore_states = Counter(), Counter()
        endpoints = []
        for tid, task in tasks.items():
            if task["mode"] != mode:
                continue
            config = yaml.safe_load(Path(task["with_dr_config"]).read_text())
            for event in config["closed_loop"]["dr_events"]:
                published += sum(event.get("person_id") in (None, p["person_id"])
                                 for p in config["scenario"]["persons"])
            checkpoint = json.loads((Path(results[tid]["attempt_dir"]) / "with_dr/checkpoint.json").read_text())
            parts = checkpoint.get("dr_sessions", {}).get("parts", {}).values()
            for part in parts:
                offered += 1
                zero_offer += part.get("control_state") == "zero_offer"
                control_states[str(part.get("control_state"))] += 1
                restore_states[str(part.get("restore_state"))] += 1
            path = Path(task["output_dir"]) / "recovery_endpoints.json"
            endpoints.extend(json.loads(path.read_text()) if path.exists() else [])
        output["participation"] = {**counts, "published_person_events": published,
            "actually_offered_person_events": offered,
            "accepted_fraction_of_offered": counts["dr_accepted"]/offered if offered else None,
            "withdrawn_fraction_of_accepted": counts["dr_withdrawn"]/counts["dr_accepted"] if counts["dr_accepted"] else None,
            "undecided_person_events": offered-counts["dr_accepted"]-counts["dr_declined"],
            "zero_magnitude_acceptances": int(zero_offer),
            "final_control_states": dict(control_states), "final_restore_states": dict(restore_states)}
        output["recovery"] = {"endpoints": len(endpoints),
            "censored_at_0_1C_pairs": sum(bool(e.get("recovery_censored")) for e in endpoints),
            "end_delta_temperature_C": distribution([e["delta_temperature_C"] for e in endpoints]),
            "residual_storage_kWh": distribution([e["residual_storage_kWh"] for e in endpoints])}
        modes[mode] = output
    return {"version": "paired_study_analysis_v1", "complete": all(v == "completed" for v in statuses.values()),
        "task_statuses": statuses, "sample_design": matrix["sample_design"], "windows_s": matrix["windows"],
        "evaluation_days": matrix["evaluation_days"], "warmup_days_excluded": matrix["warmup_days"],
        "interpretation": {
            "differences": "delta = DR minus no DR; negative energy means lower energy; positive degree-hours means more discomfort",
            "uncertainty": "Descriptive selected-household and conditional stochastic-repeat distributions; no population confidence interval",
            "variation_levels": "Pair distributions combine household and replicate variation; between_replicate_mean_delta varies the selected-cohort mean over repeats; between_household_mean_delta varies household means across the sample",
            "activity": "One day of colleague-provided parameterized stochastic occupancy/appliance trajectories, tiled across days; not measured activities",
            "weather": "Lausanne EPW typical meteorological year on a declared calendar; not observed 2025 weather",
            "energy": "thermal_kWh is delivered heat; final carrier energy uses declared device priors; grid reduction uses electricity channel only",
            "unknown": "unknown/other carrier energy remains separate and is never assigned to electricity",
            "comfort": "Occupied cumulative comfort endpoint difference; degree-hours and duration use actual dt; warmup excluded",
            "participation": "One representative per household; protocol decisions deduplicated by person/event; companions counted by executed request; zero magnitude separate",
            "recovery": "Remaining state difference at the observation endpoint is recorded; the full-window difference may include unrecovered stored heat",
        }, "modes": modes,
        "cost": {"summed_pair_wall_s": sum(r["elapsed_wall_s"] for r in results.values()),
            "household_steps": sum(r["household_steps"] for r in results.values()),
            "retained_bytes": sum(r["retained_bytes"] for r in results.values()),
            "raw_trace_bytes_processed": sum(r["raw_trace_bytes"] for r in results.values())}}


def configure_plots():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10,
        "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True,
        "grid.alpha": .18, "axes.titleweight": "bold", "figure.facecolor": "white",
        "savefig.facecolor": "white", "pdf.fonttype": 42})
    return plt


def save_figure(fig, directory, name):
    for suffix in ("png", "pdf"):
        fig.savefig(directory / f"{name}.{suffix}", dpi=160, bbox_inches="tight")


def plot_household(matrix, tasks, results, rows, out, plt):
    evaluation = sorted((r for r in rows if r["window"] == "evaluation"),
                        key=lambda r: (r["replicate_id"], int(r["household_id"]), r["task_id"]))
    # The principal mechanism example uses the project's preferred mechanical
    # TRV approximation, independently of the ordering of benchmark arms.
    preferred = [r for r in evaluation if r["mode"] == "wcc_proportional_terminal"]
    candidates = preferred or evaluation
    accepted = [r for r in candidates if numeric(r, "dr_apply_executed") > 0]
    feedback_cases = [r for r in accepted if numeric(r, "dr_ordinary_applied") > 0]
    selected = (feedback_cases or accepted or candidates)[0]
    selection_rule = (
        "preferred_proportional_wcc_executed_dr_and_resident_adjustment_stable_replicate_household_order"
        if preferred and feedback_cases else
        "preferred_proportional_wcc_executed_dr_stable_replicate_household_order"
        if preferred and accepted else
        "preferred_proportional_wcc_no_executed_dr_available"
        if preferred else "available_mode_executed_dr_and_feedback_then_stable_order")
    tid, hid = selected["task_id"], selected["household_id"]
    task, result = tasks[tid], results[tid]
    selected_config = yaml.safe_load(Path(task["with_dr_config"]).read_text())
    components = selected_config["closed_loop"]["household_overrides"][hid]["carriers"]
    carrier_label = "+".join(c["carrier"] for c in components)
    start, end = matrix["windows"]["event"]
    series = {arm: [r for r in read_csv(Path(result["attempt_dir"])/arm/"timeseries.csv.gz")
                    if r["household_id"] == hid] for arm in ("no_dr", "with_dr")}
    events = [r for r in read_csv(Path(result["attempt_dir"])/"with_dr/events.csv") if r["household_id"] == hid]
    fig, axes = plt.subplots(4, 1, figsize=(11.8, 10.2), sharex=True,
                             gridspec_kw={"height_ratios": [2.1, 1.5, 2, 1.6]})
    fig.suptitle(f"{MODE_NAMES[selected['mode']]}: DR and resident comfort feedback\nMechanism example · household {hid} · {selected['replicate_id']} · {carrier_label}",
                 fontsize=15, x=.07, ha="left", y=.995)
    lo = max(-6., (matrix["windows"]["evaluation"][0]-start)/3600)
    hi = min(26., (matrix["windows"]["evaluation"][1]-start)/3600)
    for arm, color, label in (("no_dr", BLUE, "No DR"), ("with_dr", RED, "DR")):
        data = series[arm]
        x = np.array([numeric(r, "interval_end_s")-start for r in data])/3600
        axes[0].plot(x, [numeric(r, "temperature_C") for r in data], color=color, label=label, lw=1.9)
        axes[1].step(x, [numeric(r, "target_C") for r in data], where="pre", color=color, label=f"{label}: applied", lw=1.6)
        if arm == "with_dr":
            req = [r for r in data if r.get("requested_target_C") not in (None, "", "None")]
            axes[1].scatter([(numeric(r,"elapsed_s")-start)/3600 for r in req],
                [numeric(r,"requested_target_C") for r in req], marker="x", color="black", s=30, zorder=4, label="DR: requested")
        axes[2].step(x, [numeric(r,"heat_kW") for r in data], where="pre", color=color, lw=1.6, label=f"{label}: heat")
        axes[2].step(x, [numeric(r,"hvac_electric_kW") for r in data], where="pre", color=color, lw=1.2, ls="--", label=f"{label}: electricity")
    data = series["with_dr"]
    x = np.array([numeric(r,"interval_end_s")-start for r in data])/3600
    axes[0].fill_between(x, [numeric(r,"comfort_low_C") for r in data], [numeric(r,"comfort_high_C") for r in data],
                         color="#d7e8d5", alpha=.45, zorder=0, label="Fixed comfort band")
    axes[0].set_ylabel("Room temperature (°C)")
    axes[1].set_ylabel("Room target (°C)")
    axes[2].set_ylabel("Heat / electric power (kW)")
    occupied = [numeric(r,"occupied")*.55 for r in data]
    axes[3].fill_between(x, 0, occupied, step="pre", color="#78986f", alpha=.45, label="At home")
    limited = [numeric(r,"capacity_limited")*.25+.7 for r in data]
    axes[3].fill_between(x, .7, limited, step="pre", color="#daa646", alpha=.7, label="Capacity limit")
    labels = set()
    for event in events:
        action, reason = event["action"], event["reason"]
        if action == "request_local_setpoint":
            label = {"dr_participation": "DR control", "dr_revoke": "Restore",
                     "dr_reduce_discomfort": "DR comfort relief"}.get(reason, "Daily comfort adjustment")
        else:
            label = {"accept_dr": "Accept", "decline_dr": "Decline", "withdraw_dr": "Withdraw"}.get(action, action)
        is_physical = action == "request_local_setpoint"
        marker = "o" if is_physical else "v"
        successful = (event.get("executed") == "True" if is_physical
                      else event["status"] == "accepted")
        color = (RED if label in ("DR control", "Accept") else BLUE if label == "Restore"
                 else "#9474ab" if label == "DR comfort relief" else GREY)
        t = (numeric(event,"elapsed_s")-start)/3600
        axes[3].scatter([t], [1.35 if is_physical else 1.9], marker=marker, s=44,
            facecolors=color if successful else "none", edgecolors=color, label=label if label not in labels else None, zorder=5)
        labels.add(label)
    axes[3].set_yticks([.25,.85,1.35,1.9], ["At home", "Limited", "Device", "Decision"])
    axes[3].set_ylim(-.1,2.2)
    axes[3].set_xlabel("Hours from DR start (shaded interval = 2-hour event)")
    for ax in axes:
        ax.axvspan(0,(end-start)/3600,color="#ead9be",alpha=.35,zorder=-1)
        ax.set_xlim(lo,hi)
        ax.legend(loc="upper right", fontsize=8, ncol=3)
    selection_caption = ("Selection: preferred proportional-WCC structure; executed DR with resident adjustment where available."
                         if preferred else "Selection: available structure; executed DR with resident adjustment where available.")
    fig.text(.07,.008,selection_caption+"\nStable replicate/household order; a mechanism illustration, not a population-typical case. Comfort band stays fixed.\nSolid power = delivered heat; dashed power = final HVAC electricity. Filled actions succeeded; hollow actions were rejected.",fontsize=9,color=GREY)
    fig.tight_layout(rect=[.02,.065,1,.94])
    save_figure(fig,out,"01_household_event")
    plt.close(fig)
    return {"task_id": tid, "household_id": hid, "mode": selected["mode"],
            "replicate_id": selected["replicate_id"], "selection_rule": selection_rule,
            "example_purpose": "illustrate shared DR execution, resident comfort feedback and recovery ownership",
            "paired_full_window": selected}


def aggregate_series(tasks, results):
    collected = defaultdict(lambda: defaultdict(list))
    expected_counts=Counter()
    for tid, task in tasks.items():
        expected_counts[task["mode"]]+=len(task["household_ids"])
        for arm in ("no_dr", "with_dr"):
            arm_rows=read_csv(Path(results[tid]["attempt_dir"])/arm/"timeseries.csv.gz")
            identities={(r["household_id"],r["elapsed_s"]) for r in arm_rows}
            if len(identities)!=len(arm_rows) or len(arm_rows)!=len(task["household_ids"])*results[tid][f"{arm}_steps"]:
                raise ValueError(f"compact series is not complete all-step evidence: {tid}/{arm}")
            for row in arm_rows:
                key = (int(numeric(row,"elapsed_s")),int(numeric(row,"interval_end_s")))
                collected[task["mode"],arm][key].append((numeric(row,"heat_kW"),numeric(row,"hvac_electric_kW")))
    for (mode,arm),values in collected.items():
        if any(len(v)!=expected_counts[mode] for v in values.values()):
            raise ValueError(f"inconsistent averaging coverage: {mode}/{arm}")
    return {key: {t: np.mean(v,axis=0) for t,v in vals.items()} for key,vals in collected.items()}


def plot_reduction(matrix,tasks,results,rows,out,plt):
    modes = sorted({r["mode"] for r in rows},key=MODE_ORDER.index)
    fig,axes = plt.subplots(3,len(modes),figsize=(max(7,4.4*len(modes)),10),squeeze=False)
    fig.suptitle("How much is reduced during DR, and how much returns afterward?",fontsize=16,x=.05,ha="left",y=.995)
    aggregate = aggregate_series(tasks,results)
    start,end = matrix["windows"]["event"]
    for column,mode in enumerate(modes):
        axes[0,column].set_title(MODE_NAMES[mode],fontsize=11,pad=12)
        for arm,color,label in (("no_dr",BLUE,"No DR"),("with_dr",RED,"DR")):
            vals = aggregate[mode,arm]
            grid = sorted(vals)
            x = [(t[1]-start)/3600 for t in grid]
            for k in range(2):
                axes[k,column].step(x,[vals[t][k] for t in grid],where="pre",color=color,lw=1.5,label=label)
        for k,label in ((0,"Heat (kW thermal / hh)"),(1,"HVAC electricity (kW / hh)")):
            ax=axes[k,column]
            ax.axvspan(0,(end-start)/3600,color="#ead9be",alpha=.55,zorder=0)
            ax.set_xlabel("Hours from DR start")
            ax.set_xlim((matrix["windows"]["evaluation"][0]-start)/3600,(matrix["windows"]["evaluation"][1]-start)/3600)
            ax.set_ylabel(label if column==0 else "")
            ax.legend(fontsize=8,loc="upper right")
        ax=axes[2,column]
        vals=[]
        for window,sign in (("event",-1),("recovery",1),("evaluation",-1)):
            subset=[r for r in rows if r["mode"]==mode and r["window"]==window]
            vals.append([sign*numeric(r,"delta_thermal_kWh") for r in subset])
        bp=ax.boxplot(vals,positions=[0,1,2],widths=.4,patch_artist=True,showfliers=False)
        for box,color in zip(bp["boxes"],["#c9aa73","#94b2cd","#9db694"]):
            box.set_facecolor(color)
        for i,values in enumerate(vals):
            jitter=np.linspace(-.13,.13,len(values)) if len(values)>1 else [0]
            ax.scatter(i+np.asarray(jitter),values,s=8,alpha=.35,color=GREY,zorder=2)
        ax.axhline(0,color=GREY,lw=.8)
        ax.set_xticks([0,1,2],["Event heat\nreduction","Post-event\nextra heat","72 h heat\nreduction"])
        ax.set_ylabel("Paired heat (kWh thermal / hh)" if column==0 else "")
    for row_axes in axes:
        lower=min(ax.get_ylim()[0] for ax in row_axes)
        upper=max(ax.get_ylim()[1] for ax in row_axes)
        for ax in row_axes:
            ax.set_ylim(lower,upper)
    fig.text(.05,.01,"Top: unweighted means across all households and repeats; non-electric HVAC contributes zero electricity. WCC = weather-compensated supply control.\nBottom: dots are household × replicate pairs; boxes show median and quartiles. Positive reduction means less heat within that window.\nThe 72 h difference includes changed targets and terminal stored heat. Post-event extra heat may be positive or negative. Shading marks DR.",fontsize=9,color=GREY)
    fig.tight_layout(rect=[.01,.075,1,.95])
    save_figure(fig,out,"02_reduction_and_recovery")
    plt.close(fig)


def plot_heterogeneity(matrix,rows,carriers,out,plt):
    modes=sorted({r["mode"] for r in rows},key=MODE_ORDER.index)
    evaluation=[r for r in rows if r["window"]=="evaluation"]
    fig,axes=plt.subplots(3,len(modes),figsize=(max(7,4.4*len(modes)),15),squeeze=False,
                          gridspec_kw={"height_ratios":[1.15,1.15,1]})
    fig.suptitle("Which households save energy, and which experience more discomfort?",fontsize=16,x=.05,ha="left",y=.995)
    all_carriers=set()
    for column,mode in enumerate(modes):
        subset=[r for r in evaluation if r["mode"]==mode]
        ids=sorted({r["household_id"] for r in subset},key=int)
        axes[0,column].set_title(MODE_NAMES[mode],fontsize=11,pad=12)
        for y,hid in enumerate(ids):
            hrows=[r for r in subset if r["household_id"]==hid]
            no=np.mean([numeric(r,"no_dr_thermal_kWh") for r in hrows])
            dr=np.mean([numeric(r,"dr_thermal_kWh") for r in hrows])
            axes[0,column].plot([no,dr],[y,y],color=GREY,lw=1.2)
            axes[0,column].scatter([no],[y],color=BLUE,s=23,label="No DR" if y==0 else None)
            axes[0,column].scatter([dr],[y],color=RED,s=23,marker="x",label="DR" if y==0 else None)
            no_comfort=np.mean([numeric(r,"no_dr_occupied_degree_hours") for r in hrows])
            dr_comfort=np.mean([numeric(r,"dr_occupied_degree_hours") for r in hrows])
            axes[1,column].plot([no_comfort,dr_comfort],[y,y],color=GREY,lw=1.2)
            axes[1,column].scatter([no_comfort],[y],color=BLUE,s=23)
            axes[1,column].scatter([dr_comfort],[y],color=RED,s=23,marker="x")
            carrier=carriers.get(hid,"unknown")
            all_carriers.add(carrier)
            x=[numeric(r,"delta_hvac_final_kWh") for r in hrows]
            q=[numeric(r,"delta_occupied_degree_hours") for r in hrows]
            axes[2,column].scatter(x,q,color=CARRIER_COLORS[carrier],s=12,alpha=.25)
            axes[2,column].scatter([np.mean(x)],[np.mean(q)],color=CARRIER_COLORS[carrier],s=42,
                                  edgecolors="white",linewidths=.7,zorder=3)
        axes[0,column].set_yticks(range(len(ids)),ids,fontsize=8)
        axes[0,column].set_ylabel("Household ID")
        axes[0,column].set_xlabel(f"Delivered heat over {matrix['evaluation_days']*24:g} h (kWh thermal)")
        axes[0,column].legend(fontsize=8)
        axes[1,column].set_yticks(range(len(ids)),ids,fontsize=8)
        axes[1,column].set_ylabel("Household ID")
        axes[1,column].set_xlabel(f"Occupied discomfort over {matrix['evaluation_days']*24:g} h (K·h)")
        axes[2,column].axhline(0,color=GREY,lw=.8)
        axes[2,column].axvline(0,color=GREY,lw=.8)
        axes[2,column].set_xlabel("DR − no DR final HVAC energy (kWh)\n← lower energy | higher energy →")
        axes[2,column].set_ylabel("DR − no DR occupied discomfort (K·h)\n↑ more discomfort")
    for row_axes in axes:
        lower=min(ax.get_xlim()[0] for ax in row_axes)
        upper=max(ax.get_xlim()[1] for ax in row_axes)
        for ax in row_axes:
            ax.set_xlim(lower,upper)
    lower=min(ax.get_ylim()[0] for ax in axes[2])
    upper=max(ax.get_ylim()[1] for ax in axes[2])
    for ax in axes[2]:
        ax.set_ylim(lower,upper)
    handles=[plt.Line2D([0],[0],marker="o",color="none",markerfacecolor=CARRIER_COLORS[c],label=c)
             for c in CARRIERS if c in all_carriers]
    fig.legend(handles=handles,loc="lower center",ncol=min(7,len(handles)),bbox_to_anchor=(.5,.047),frameon=False)
    fig.text(.05,.01,"Top two rows: absolute household means across repeats; blue dots = no DR, red crosses = DR. Bottom: pale dots = repeats; larger dots = household means.\nCarrier colors distinguish final-energy channels, including unknown. Occupied discomfort combines cold and hot degree-hours; the summary retains both separately.",fontsize=9,color=GREY)
    fig.tight_layout(rect=[.01,.09,1,.95])
    save_figure(fig,out,"03_household_energy_comfort")
    plt.close(fig)


def analyze(matrix_path,output_dir=None,plots=True):
    matrix_path=Path(matrix_path)
    out=Path(output_dir) if output_dir else matrix_path.parent/"analysis"
    out.mkdir(parents=True,exist_ok=True)
    matrix,tasks,results,rows,statuses=load_completed(matrix_path)
    carriers={r["household_id"]:r["carrier"] for r in read_csv(matrix_path.parent/"cohort/cohort_manifest.csv")}
    summary=summarize(matrix,tasks,results,rows,statuses,carriers)
    if plots:
        plt=configure_plots()
        summary["representative"]=plot_household(matrix,tasks,results,rows,out,plt)
        plot_reduction(matrix,tasks,results,rows,out,plt)
        plot_heterogeneity(matrix,rows,carriers,out,plt)
    (out/"summary.json").write_text(json.dumps(summary,indent=2,allow_nan=False),encoding="utf-8")
    print(json.dumps({"complete":summary["complete"],"completed_tasks":len(results),
                      "paired_metric_rows":len(rows),"analysis_dir":str(out)}))
    return summary


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix",type=Path,required=True)
    parser.add_argument("--output-dir",type=Path)
    parser.add_argument("--no-plots",action="store_true")
    args=parser.parse_args(argv)
    analyze(args.matrix,args.output_dir,not args.no_plots)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
