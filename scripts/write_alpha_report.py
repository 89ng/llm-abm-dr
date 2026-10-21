"""Create the reader-facing English alpha-study report from verified summaries.

All numbers, the representative example and the mechanism parameters come from
the completed matrix and its analysis; nothing is copied from the earlier
parameterized study report, which stays archived unchanged.
"""
import argparse
import csv
import html
import json
import math
import os
import re
import shlex
from collections import defaultdict
from pathlib import Path

import yaml


def _g(v, fmt="{:.3f}"):
    return fmt.format(v) if v is not None else "—"


def comfort_number(value, signed=False):
    if 0<abs(value)<.001:
        return format(value,'+.2e' if signed else '.2e')
    return format(value,'+.3f' if signed else '.3f')


def report(matrix_path, archive_href=None, path_map=None, baseline_matrix=None, comfort_case_json=None):
    matrix_path = Path(matrix_path).resolve()
    root = matrix_path.parent
    out = root / "analysis"
    s = json.loads((out / "summary.json").read_text())
    matrix = json.loads(matrix_path.read_text())
    if not s["complete"]:
        raise ValueError("main report requires a completed matrix")
    scenarios = s.get("scenarios") or {}
    n = len(matrix["selected_ids"])
    reps = len({t["replicate_id"] for t in matrix["tasks"]})
    warmup_days = matrix.get("warmup_days", 14)
    win = matrix.get("windows") or {}
    # Repeated-event schedules replace the contiguous 'event'/'recovery'
    # pair with event_1..N, gap_i, day_i and post_recovery; the report
    # reads the same information from the frozen window table.
    event_names = [w for w in win if w == "event" or w.startswith("event_")]
    if not event_names:
        event_names = ["event"]
        win = {**win, "event": [0, 7200]}
    ev_s = [min(win[w][0] for w in event_names),
            max(win[w][1] for w in event_names)]
    event_row = "event_union" if len(event_names) > 1 else "event"
    rec_name = "post_recovery" if "post_recovery" in win else "recovery"
    rec_s = win.get(rec_name, [0, 0])
    eval_s = win.get("evaluation", [0, 0])
    eval_hours = int(round((eval_s[1] - eval_s[0]) / 3600.0))
    event_h = sum(win[w][1] - win[w][0] for w in event_names) / 3600.0
    rec_h = (rec_s[1] - rec_s[0]) / 3600.0
    ev_start_h = (ev_s[0] - eval_s[0]) / 3600.0
    source_root = Path(__file__).resolve().parents[1]
    archive = (Path(baseline_matrix).resolve().parent / 'analysis/report.html' if baseline_matrix
               else Path('/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/current300/analysis/report.html'))
    archive_link = archive_href if archive_href is not None else os.path.relpath(archive, out)
    first_task = matrix["tasks"][0]
    config_path = Path(first_task["no_dr_config"])
    if not config_path.is_absolute():
        config_path = root / config_path
    elif path_map:
        container_prefix, local_prefix = map(Path, path_map)
        if config_path.is_relative_to(container_prefix):
            config_path = local_prefix / config_path.relative_to(container_prefix)
    config = yaml.safe_load(config_path.read_text())
    physics_s = matrix.get("physics_substep_s", config["scenario"].get("physics_substep_s"))
    decision_s = matrix.get("decision_check_s", config["scenario"]["decision_check_s"])
    # The warmup decision grid is per-task metadata; only fall back to the
    # evaluation grid when the task does not record it.
    warmup_decision_s = matrix.get(
        "warmup_decision_check_s",
        first_task.get("warmup_decision_check_s")
        or config.get("warmup_decision_check_s") or decision_s)
    preference = (matrix.get("assumptions") or {}).get("preference") or {}
    if preference.get("mean_C") is not None:
        preference_C = preference["mean_C"]
        comfort_text = (f'The declared comfort prior uses a preferred temperature of {preference_C:g}°C, '
                        f'a lower threshold of {preference_C-preference.get("low_offset_K", 0):g}°C and '
                        f'an upper threshold of {preference_C+preference.get("high_offset_K", 0):g}°C'
                        + (f', with preference half-range {preference.get("half_range_K", 0):g} K.'
                           if preference.get("half_range_K") else '.'))
    else:
        comfort_text = 'The fixed household comfort thresholds are recorded in the frozen profiles and compact series.'
    prop = sorted(
        ((sid, m) for sid, m in s["modes"].items()
         if (m.get("scenario") or {}).get("room_feedback_alpha") is not None),
        key=lambda kv: kv[1]["scenario"]["room_feedback_alpha"])
    ideal = [sid for sid, m in s["modes"].items()
             if (m.get("scenario") or {}).get("mode") == "ideal_room_tracking"]
    label = {sid: m.get("label", sid) for sid, m in s["modes"].items()}

    def measure(sid, window, metric="thermal_kWh", arm="delta", stat="mean"):
        # Empty distributions carry only {"n": 0}; a missing stat renders
        # as an em-dash rather than crashing the report.
        return (((s["modes"][sid]["windows"].get(window) or {})
                 .get(metric) or {}).get(arm) or {}).get(stat)

    def num(sid, window, metric="thermal_kWh", arm="delta", stat="mean"):
        return measure(sid, window, metric, arm, stat)

    def fmt(sid, window, metric="thermal_kWh", arm="delta",
            stat="mean", spec=".3f"):
        # An absent value is unavailable evidence, not a zero — the
        # report renders an em-dash and never fabricates a number.
        return _g(measure(sid, window, metric, arm, stat), "{:" + spec + "}")

    def neg(sid, window, metric="thermal_kWh", arm="delta", stat="mean"):
        v = measure(sid, window, metric, arm, stat)
        return None if v is None else -v

    # The summary's window enumeration is authoritative (it may be older
    # than the matrix); event_union only exists when the analysis
    # synthesized it.
    first_mode = next(iter(s["modes"].values()))
    if event_row not in first_mode["windows"]:
        event_row = "event"
    if rec_name not in first_mode["windows"]:
        rec_name = "recovery" if "recovery" in first_mode["windows"] \
            else rec_name

    # --- headline --------------------------------------------------------
    # A headline number is only publishable when the event-union and
    # full-evaluation metrics actually exist — missing windows or
    # unavailable fields must never render as a fabricated zero.
    prop_scored = [(sid, m) for sid, m in prop
                   if measure(sid, event_row) is not None]
    if prop_scored:
        lead_sid, lead_mode = max(prop_scored,
                                  key=lambda pair: -num(pair[0], event_row))
        lead_alpha = lead_mode["scenario"]["room_feedback_alpha"]
        lead_identity = f'alpha = {lead_alpha:g}, among the tested WCC valves'
    elif prop:
        # Every proportional controller lacks an accountable event metric:
        # fall back to the first controller but publish no number.
        lead_sid = prop[0][0]
        lead_identity = label[lead_sid]
    else:
        lead_sid = ideal[0] if ideal else next(iter(s["modes"]))
        lead_identity = label[lead_sid]
    n_events = len(event_names)
    single_event_h = ((win[event_names[0]][1] - win[event_names[0]][0])
                      / 3600.0)
    event_phrase = (f"during the {n_events} daily events "
                    f"({n_events} × {single_event_h:g} h = {event_h:g} h "
                    "combined)" if n_events > 1 else "during the event")
    headline_reduction = measure(lead_sid, event_row)
    headline_comfort = measure(lead_sid, "evaluation",
                               "occupied_degree_hours")
    if headline_reduction is None or headline_comfort is None:
        key_message = (
            "The paired event-window and evaluation metrics are "
            "incomplete for this matrix — the event-union or evaluation "
            "distribution is missing, so no headline reduction is "
            "published. See the window table for the available evidence.")
    else:
        key_message = (
            f'In this cohort, the largest mean event heat reduction is '
            f'{-headline_reduction:.3f} kWh_th per household {event_phrase} at {lead_identity}. '
            f'For that controller, occupied discomfort changes by '
            f'{comfort_number(headline_comfort,True)} K·h over the full observation window.')
    title = 'How room feedback changes household demand response'

    # --- main comparison table -------------------------------------------
    headings = ["Controller", "No-DR heat (kWh_th/hh)", "DR heat (kWh_th/hh)",
                "Event reduction (kWh_th)", "Post-event extra heat (kWh_th)",
                f"{eval_hours} h heat difference (kWh_th)", f"{eval_hours} h electricity reduction (kWh)",
                "Occupied discomfort change (K·h)"]
    table = []
    for sid, m in prop + [(sid, s["modes"][sid]) for sid in ideal]:
        table.append([
            label[sid], _g(measure(sid, "evaluation", arm="no_dr"), "{:.2f}"),
            _g(measure(sid, "evaluation", arm="dr"), "{:.2f}"),
            _g(neg(sid, event_row)), _g(measure(sid, rec_name)),
            _g(neg(sid, "evaluation")),
            _g(neg(sid, "evaluation", "hvac_electricity_kWh")),
            _g(measure(sid, "evaluation", "occupied_degree_hours"), "{:+.3f}")])
    table = [["0.000" if c == "-0.000" else c for c in row] for row in table]

    # --- participation table ----------------------------------------------
    pheaders = ["Controller", "Accepted / offered", "Zero-magnitude accepts",
                "DR applied", "DR rejected", "Withdrawals",
                "Restores executed", "|End temperature gap| > 0.1 K"]
    participation = []
    adverse = []
    for sid, m in s["modes"].items():
        p, r, a = m["participation"], m["recovery"], m["adverse_outcomes"]
        participation.append([label[sid],
            f'{p["dr_accepted"]}/{p["actually_offered_person_events"]}',
            str(p["zero_magnitude_acceptances"]), str(p["dr_apply_executed"]),
            str(p["dr_apply_rejected"]), str(p["dr_withdrawn"]),
            str(p["restore_executed"]), str(r["censored_at_0_1C_pairs"])])
        storage_mean = r["residual_storage_kWh"].get("mean")
        adverse.append(
            f'{label[sid]}: {a["higher_total_final_energy_pairs"]} pairs used more final heating-system energy over the evaluation '
            f'(of {a.get("energy_denominator_pairs", "an unreported number of")} pairs with accountable final energy), '
            f'{a["higher_occupied_discomfort_pairs"]} pairs with higher occupied discomfort; '
            + (f'mean end-of-window stored-heat gap {storage_mean:+.3f} kWh_th per household.'
               if storage_mean is not None else
               'no end-of-window stored-heat gap could be computed.'))

    # --- absolute comfort concentration ------------------------------------
    metrics_csv = root / "paired_metrics.csv"
    rows = (list(csv.DictReader(metrics_csv.open()))
            if metrics_csv.exists() else [])
    union_csv = out / "paired_metrics_event_union.csv"
    if union_csv.exists():
        rows += list(csv.DictReader(union_csv.open()))
    if baseline_matrix:
        from alpha_building_comparison import matched_rows
        matched_evaluation=[(old,new) for key,old,new in matched_rows(matrix_path,baseline_matrix) if key[3]=='evaluation']
        before=sum(float(old['no_dr_occupied_degree_hours'])>1e-9 for old,new in matched_evaluation)
        after=sum(float(new['no_dr_occupied_degree_hours'])>1e-9 for old,new in matched_evaluation)
        costs=sum(float(new['delta_occupied_degree_hours'])>1e-9 for old,new in matched_evaluation)
        largest=max((new for old,new in matched_evaluation),key=lambda r:float(r['delta_occupied_degree_hours']))
        sid=largest['scenario_id']; hid=largest['household_id']
        alpha=matrix['scenarios'][sid].get('room_feedback_alpha')
        concentrated=[new for old,new in matched_evaluation if new['scenario_id']==sid and new['household_id']==hid and float(new['delta_occupied_degree_hours'])>1e-9]
        values=[float(r['delta_occupied_degree_hours']) for r in concentrated]
        recovery_by_key={(r['scenario_id'],r['replicate_id'],r['household_id']):float(r['delta_occupied_degree_hours']) for r in rows if r['window']==rec_name}
        recovery_share=sum(recovery_by_key[(r['scenario_id'],r['replicate_id'],r['household_id'])] for r in concentrated)/sum(values) if sum(values)>0 else 0
        higher=[float(new['delta_occupied_degree_hours']) for old,new in matched_evaluation if alpha is not None and (matrix['scenarios'][new['scenario_id']].get('room_feedback_alpha') or 0)>alpha]
        higher_text=(f' Higher-feedback cases stay below {math.ceil(max(higher)*1000)/1000:.3f} K·h of added exposure.' if higher and max(higher)>0 else '')
        before_cold=sum(float(old['no_dr_occupied_cold_degree_hours']) for old,new in matched_evaluation)
        after_cold=sum(float(new['no_dr_occupied_cold_degree_hours']) for old,new in matched_evaluation)
        baseline_finding=('Corrected building inputs remove baseline occupied cold exposure.' if before_cold>1e-9 and after_cold<=1e-9 else 'The building correction changes baseline occupied cold exposure.')
        case_text=(f'The largest remaining DR comfort costs concentrate in household {hid} at α = {alpha:g}: {len(values)} repeats add {min(values):.2f}–{max(values):.2f} K·h' + (', mainly during recovery.' if recovery_share>.5 else '.') if alpha is not None and values else '')
        key_message=baseline_finding+' '+case_text+higher_text
    grouped = defaultdict(list)
    for r in rows:
        if r["window"] == "evaluation":
            grouped[r["household_id"]].append(float(r["no_dr_occupied_degree_hours"]))
    worst = sorted(((sum(v) / len(v), h) for h, v in grouped.items()
                    if sum(v) / len(v) > 1e-8), reverse=True)[:3]
    worst_text = "; ".join(
        f"household {h} ({v:.1f} K·h, mean across controllers and repeats)"
        for v, h in worst)
    comfort_finding = (f"The highest no-DR occupied discomfort levels occur in {worst_text}. "
                       "Read the DR-induced changes alongside these baseline levels."
                       if worst else "No-DR occupied discomfort is zero across this completed cohort and all controller scenarios. The paired changes show any exposure introduced by DR.")

    if baseline_matrix and after_cold<=1e-9:
        warm_cases=[new for old,new in matched_evaluation if float(new['no_dr_occupied_hot_degree_hours'])>1e-9]
        warm_households=', '.join(sorted({r['household_id'] for r in warm_cases}))
        warm_values=[float(r['no_dr_occupied_hot_degree_hours']) for r in warm_cases]
        comfort_finding=('No-DR occupied cold exposure is zero across all current cases. '
                         + (f'The remaining warm exposure occurs in household {warm_households}: {len(warm_cases)} household × repeat × controller cases with {min(warm_values):.3g}–{max(warm_values):.3g} K·h. ' if warm_values else 'No-DR occupied warm exposure is also zero. ')
                         + 'The DR-induced cold costs are described below.')
    context_headers = ["Controller", "Mean room temperature: no DR / DR (°C)",
                       "Occupied discomfort: no DR / DR (K·h)",
                       "End room-temperature gap: DR − no DR (K)",
                       "End stored-heat gap: DR − no DR (kWh_th)"]
    context_rows, comfort_components, action_rows, electricity_rows = [], [], [], []
    for sid, m in s["modes"].items():
        context_rows.append([label[sid],
            f'{fmt(sid,"evaluation","mean_temperature_C","no_dr",spec=".2f")} / {fmt(sid,"evaluation","mean_temperature_C","dr",spec=".2f")}',
            f'{fmt(sid,"evaluation","occupied_degree_hours","no_dr")} / {fmt(sid,"evaluation","occupied_degree_hours","dr")}',
            _g(m["recovery"]["end_delta_temperature_C"].get("mean"), "{:+.3f}"),
            _g(m["recovery"]["residual_storage_kWh"].get("mean"), "{:+.3f}")])
        comfort_components.append([label[sid], *[
            fmt(sid,"evaluation",metric,arm)
            for metric in ("occupied_cold_degree_hours", "occupied_hot_degree_hours")
            for arm in ("no_dr", "dr")]])
        action_rows.append([label[sid], *[
            fmt(sid,"evaluation",metric,arm,spec=".2f")
            for metric in ("ordinary_requests", "ordinary_applied")
            for arm in ("no_dr", "dr")]])
        cov = m.get("final_energy_coverage") or {}
        electricity_rows.append([label[sid], *[
            fmt(sid,"evaluation","hvac_electricity_kWh",arm)
            for arm in ("no_dr", "dr")],
            f'{cov.get("known_households", "?")}'
            f'/{cov.get("total_households", "?")}'])

    # --- representative example --------------------------------------------
    example = s.get("representative", {})
    example_row = example.get("paired_full_window", {})
    example_label = label.get(example.get("scenario_id"),
                              example.get("scenario_id", "controller"))
    ex_ev = float(example_row.get("delta_thermal_kWh", 0.0)) if example_row else None
    example_story = ""
    selection_rule = example.get('selection_rule', '')
    has_resident_requests = float(example_row.get('dr_ordinary_requests', 0)) > 0
    example_scenario = (s.get("scenarios") or {}).get(example.get("scenario_id")) or {}
    example_alpha = (example_scenario.get("spec") or example_scenario).get(
        "room_feedback_alpha")
    example_alpha_text = (f'alpha = {example_alpha:g}'
                          if example_alpha is not None else example_label)
    example_selection = (
        f'The selection rule ({selection_rule or "stable order"}) picked '
        f'{example_alpha_text} with an executed DR application'
        + (' and resident adjustment'
           if 'resident_adjustment' in selection_rule else '')
        + ', then stable repeat and household order. '
        + ('This case includes resident comfort requests and shows how '
           'they interact with DR and recovery.' if has_resident_requests
           else 'This case has no resident comfort request; it shows the '
                'automatic response to the DR setting change and '
                'subsequent restoration.'))
    if example_row:
        ev_rows = [r for r in rows if r["task_id"] == example["task_id"]
                   and r["household_id"] == example["household_id"]
                   and r["window"] in (event_row, "event", "event_union")]
        eval_row = next((r for r in rows if r["task_id"] == example["task_id"]
                         and r["household_id"] == example["household_id"]
                         and r["window"] == "evaluation"), None)
        if ev_rows and eval_row:
            er = ev_rows[0]
            example_story = (
                f'<p>In this pair, {int(float(eval_row["dr_accepted"]))} event acceptance and '
                f'{int(float(eval_row["dr_apply_executed"]))} executed DR application are recorded. The event heat reduction is '
                f'{-float(er["delta_thermal_kWh"]):.3f} kWh_th across the {n_events} '
                f'event{"s" if n_events != 1 else ""} ({event_h:g} h combined), while the '
                f'full-window heat difference is {-float(eval_row["delta_thermal_kWh"]):.3f} kWh_th and occupied '
                f'discomfort changed by {float(eval_row["delta_occupied_degree_hours"]):+.3f} K·h. '
                f'The absolute no-DR level ({float(eval_row["no_dr_thermal_kWh"]):.2f} kWh_th over {eval_hours} h) is shown '
                f'beside the difference so the reduction stays in context.</p>')

    mechanism = s.get("room_feedback") or {}
    mech_params = (
        f'B = {mechanism["band_K"]:g} K, closing offset = {mechanism["offset_K"]:g} K, '
        f'T_ref = {mechanism["t_ref_C"]:g}°C' if mechanism else "B = 2.5 K, offset = 1.25 K, T_ref = 20°C")
    band, offset, tref = (mechanism.get("band_K", 2.5), mechanism.get("offset_K", 1.25), mechanism.get("t_ref_C", 20))
    fixed_setting = mechanism.get("setting_fixed_C", 20)
    fixed_room = mechanism.get("room_fixed_C", 21)
    u0 = max(0, min(1, (fixed_setting + offset - tref) / band))
    open1, closed1 = fixed_setting + offset - band, fixed_setting + offset
    open025 = tref + (fixed_setting + offset - band - tref) / .25
    closed025 = tref + (fixed_setting + offset - tref) / .25
    middle_settings = [tref + alpha * (fixed_room - tref) + band / 2 - offset for alpha in (0, .25, 1)]

    def table_html(headers, data):
        return ('<div class="table"><table><thead><tr>' +
                ''.join(f'<th>{html.escape(h)}</th>' for h in headers) +
                '</tr></thead><tbody>' +
                ''.join('<tr>' + ''.join(f'<td>{html.escape(str(c))}</td>' for c in row) + '</tr>'
                        for row in data) + '</tbody></table></div>')

    findings = [key_message,
        "At alpha = 0 residents and DR can still change the local setting. Alpha = 1 uses full proportional room feedback; ideal room tracking is a separate reference.",
        comfort_finding]

    mechanism_copy = f'''
<h3>How does room feedback change the valve response?</h3>
<p>The local setting, <em>s</em>, changes the radiator's conducting ratio, <em>u</em>. This ratio runs from 0 (closed) to 1 (fully open). The parameter alpha sets how strongly room temperature feeds back into that response. At alpha = 0, the ratio follows the manual setting. At alpha = 0.25, room temperature adds partial feedback. At alpha = 1, the valve uses the full proportional response to room temperature.</p>
<p>For this study, the proportional band B is {mechanism.get("band_K", 2.5):g} K, the closing offset is {mechanism.get("offset_K", 1.25):g} K, and the reference temperature T_ref is {mechanism.get("t_ref_C", 20):g}°C. The effective temperature and conducting ratio are:</p>
<details><summary>ⓘ What do alpha, B, the closing offset and T_ref change?</summary><p>Alpha controls the strength of room-temperature feedback. B is the effective-temperature interval between a fully open and fully closed valve. The closing offset places the fully closed point at T_eff = s + offset. T_ref anchors the room-temperature feedback term. The local setting s can change through resident actions and DR; the comfort thresholds evaluate occupied temperature exposure.</p></details>
<pre>T_eff = T_ref + alpha × (T_room − T_ref)
u = clip((s + {mechanism.get("offset_K", 1.25):g} K − T_eff) / {mechanism.get("band_K", 2.5):g} K, 0, 1)</pre>
<p>Here, clip limits the result to the range from 0 to 1. Temperature differences use kelvin; the setting, room temperature and reference temperature use degrees Celsius.</p>
<p><strong>With the setting held at {fixed_setting:g}°C</strong>, alpha = 0 keeps u at {u0:g} as room temperature changes. Increasing alpha makes the valve close more strongly as the room warms and open more strongly as it cools. At alpha = 1, the valve moves from fully open at {open1:g}°C to fully closed at {closed1:g}°C. Alpha = 0.25 spreads the same change over a wider room-temperature range, from {open025:g}°C to {closed025:g}°C.</p>
<p><strong>With room temperature held at {fixed_room:g}°C</strong>, raising the setting opens the valve for every alpha. The curves have the same slope through their proportional region. Alpha changes their horizontal position: the setting for u = 0.5 is {middle_settings[0]:g}°C at alpha = 0, {middle_settings[1]:g}°C at alpha = 0.25, and {middle_settings[2]:g}°C at alpha = 1. This view shows that manual adjustment remains effective at all three feedback strengths.</p>
<p>T_ref anchors the response equation. The comfort band defines the temperatures used to evaluate occupied exposure, and remains fixed during a DR event. The resident's current setting is a third quantity: residents and DR control can change it over time. Weather-compensated control (WCC) sets the supply-water temperature in response to outdoor conditions. The local valve then sets u; delivered radiator heat also depends on supply temperature, room temperature and the radiator model.</p>
<p>Alpha = 1 is the strongest room feedback in this family. Its proportional band permits a steady temperature offset while the radiator supplies heat. Ideal room tracking provides a separate comparison in which the controller targets the requested room temperature subject to the model's capacity limits. Interpret the results using each controller's achieved baseline temperature and comfort exposure.</p>'''

    definitions = f'''<ul>
<li><strong>Event heat reduction:</strong> no DR minus DR (kWh_th); positive means reduced heat during the event.</li>
<li><strong>Post-event extra heat:</strong> DR minus no DR (kWh_th); positive means additional recovery heat.</li>
<li><strong>Full-window heat difference:</strong> no DR minus DR (kWh_th) over the stated {eval_hours}-hour horizon. End-of-window room-temperature and stored-heat differences appear beside it.</li>
<li><strong>Occupied cold exposure:</strong> integral of occupancy × max(T_low − T_room, 0), in K·h. Hot exposure is analogous; the band is fixed throughout.</li>
<li><strong>Resident setting changes:</strong> executed local changes from ordinary comfort feedback or DR comfort relief. Participation and automatic restoration are separate records.</li>
<li><strong>Paired comparison:</strong> aligned DR/no-DR runs from the same frozen warmup state with aligned household inputs and random streams, according to the matrix.</li>
</ul>
<p class="note">Means include all cohort cases — accepted, declined, withdrawn and unexecuted events alike — unless a figure states otherwise.</p>'''

    portable = bool(matrix.get("portable"))
    command_environment = "Container Bash" if portable else "Local WSL Bash"
    if portable:
        # Infer the original current300 root before applying read-only mapping.
        # Publication copies retain the frozen container config paths.
        command_root = root
        writer_path = Path(__file__).resolve()
        original_config = Path(first_task["no_dr_config"])
        if path_map and original_config.is_absolute():
            command_root = original_config.parent.parent
            writer_path = command_root.parents[1] / "scripts/write_alpha_report.py"
        cpu_python = "/scratch/ETHOS-students/yufzhang/llm_abm/parameterized_alpha_2026-10-15/envs/cpu-np1264-jax0430-v1/bin/python"
        archive_arg = (" --archive-href " + shlex.quote(archive_href)
                       if archive_href is not None else "")
        commands = f'''# Container Bash — re-render this completed portable study
cd {shlex.quote(str(command_root))}
STUDY_PYTHON={shlex.quote(cpu_python)}
export JAX_PLATFORMS=cpu CUDA_VISIBLE_DEVICES='' PYTHONNOUSERSITE=1
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 MPLBACKEND=Agg
export MPLCONFIGDIR="$(mktemp -d)"
PYTHONPATH=source_snapshot/src "$STUDY_PYTHON" -s -m urban_energy.study.analysis --matrix matrix.json
PYTHONPATH=source_snapshot/src "$STUDY_PYTHON" -s {shlex.quote(str(writer_path))} --matrix matrix.json{archive_arg}
'''
        wrapper = command_root.parents[1] / "scripts/run_workload.sh"
        if command_root.name == "current300" and command_root.parent.name in ("smoke", "pilot"):
            commands += ("\n# Container Bash — resume the complete frozen workload with its acceptance checks\n"
                         f"bash {shlex.quote(str(wrapper))} {command_root.parent.name}\n")
        report_location_note = ("Report and analysis artifacts: "
                                + html.escape(str(out)) + ".")
    else:
        commands = f'''# Local WSL Bash — re-execute the frozen matrix in a new output root
cd {source_root}
# matrix.json records the frozen task list, inputs and source hash;
# experiment re-runs it verbatim (prepare metadata is in the matrix).
PYTHONPATH=src /home/zhang/llm_abm/.venv/bin/python -m urban_energy.study.experiment \\
  --matrix {matrix_path} --workers 4

# Re-render figures and this report only (no physics re-run)
PYTHONPATH=src:/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/plot_deps /home/zhang/llm_abm/.venv/bin/python -m urban_energy.study.analysis \\
  --matrix {matrix_path}
PYTHONPATH=src /home/zhang/llm_abm/.venv/bin/python scripts/write_alpha_report.py \\
  --matrix {matrix_path}
'''

        report_location_note = ("Authoritative report: " + html.escape(str(out / 'report.html'))
                                + ". Windows preview copies are for reading only; computation and records stay in WSL.")

    if baseline_matrix or comfort_case_json:
        publication_args = ['--matrix', str(matrix_path)]
        if baseline_matrix:
            publication_args += ['--baseline-matrix', str(Path(baseline_matrix).resolve())]
        if comfort_case_json:
            publication_args += ['--comfort-case-json', str(Path(comfort_case_json).resolve())]
        if path_map:
            publication_args += ['--path-map', *map(str,path_map)]
        if archive_href is not None:
            publication_args += ['--archive-href',archive_href]
        publication_command = ('# Local WSL Bash — re-render the enhanced publication from downloaded results\n'
            + 'cd ' + shlex.quote(str(source_root)) + '\n'
            + 'PYTHONPATH=' + shlex.quote(str(source_root/'src')+':/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/plot_deps')
            + ' /home/zhang/llm_abm/.venv/bin/python ' + shlex.quote(str(Path(__file__).resolve()))
            + ' ' + ' '.join(map(shlex.quote,publication_args)) + '\n')
        commands += '\n' + publication_command

    body = f'''<header><p class="eyebrow">Parameterized residents · winter heating · offline mechanism study</p>
<h1>{title}</h1>
<p class="lead">{html.escape(key_message)}</p>
<p>Compare weather-compensated control (WCC) with proportional valves at <a href="#mechanism" title="Alpha controls how strongly room temperature changes the valve opening; see the response curves and equation.">alpha = 0, 0.25 and 1 ⓘ</a>, alongside ideal room tracking. Paired runs use the same frozen household inputs.</p>
<a class="button" href="#results">Explore the results</a></header>
<main><section id="results"><h2>Demand response: reduction, recovery and comfort</h2>
<p>Means cover all {n} households × {reps} repeats, including declined and unexecuted events. The schedule runs {n_events} daily event{'s' if n_events != 1 else ''} of {single_event_h:g} h each — {event_h:g} h of event windows in total — followed by a {rec_h:g}-hour post-event observation period inside a {eval_hours}-hour evaluation. Warmup ran {warmup_days} days on a {warmup_decision_s} s decision grid; evaluation decisions use {decision_s} s steps over {physics_s} s physics substeps. Heat uses kWh_th, electricity kWh, and comfort change the sum of occupied cold and hot degree-hours (K·h). Event reduction and full-window heat difference use no DR minus DR: positive values mean less heat with DR. Post-event extra heat uses DR minus no DR: positive values mean more recovery heat. The {eval_hours}-hour heat difference includes any remaining stored-heat difference at the observation end.</p>
{table_html(headings, table)}
<p>{html.escape(findings[1])}</p></section>
<section><h2>How much heat is reduced, and how much returns?</h2>
<p>The top two rows keep the absolute mean power of both arms; the x-axis is hours from DR start and the shaded bands mark the {n_events} event window{'s' if n_events != 1 else ''} ({single_event_h:g} h each, {event_h:g} h combined). Each row shares one y-axis across controllers. The bottom row shows household × repeat pairs of event reduction, post-event extra heat and the {eval_hours}-hour difference; boxes show medians and quartiles, dots are pairs.</p>
<figure><img src="02_reduction_and_recovery.png" alt="Absolute power trajectories and paired reduction/recovery distributions across controllers"><figcaption>Heating, ventilation and air conditioning (HVAC) energy covers the heating-system channel in this winter experiment. Electricity means average the accountable subset only — a real zero for a known non-electric system is kept, an unmetered household is excluded with its coverage noted on the panel; carrier-specific final energy is in the summary JSON and paired CSV. <a href="02_reduction_and_recovery.pdf">Vector PDF</a></figcaption></figure>
<details><summary>Heating-system electricity over {eval_hours} hours (accountable subset)</summary>{table_html(["Controller", "No DR (kWh/hh)", "DR (kWh/hh)", "Accountable households"], electricity_rows)}</details>
{table_html(pheaders, participation)}
<p class="note">Acceptance is counted against actually offered person-events; each person's decision is deduplicated per event. DR application and restoration columns count executed or rejected device requests. The last column counts household × repeat pairs whose absolute end room-temperature difference exceeds 0.1 K. Read it together with the end-state gaps below.</p>
</section>
<section><h2>Which households face comfort costs?</h2>
<p>Columns are the controllers. The first row gives absolute {eval_hours}-hour delivered heat per household, the second absolute occupied discomfort; the third links the paired energy change to the paired comfort change. Pale dots are stochastic repeats; larger dots are household means. Repeated points describe stochastic variation within this selected cohort.</p>
<p>{html.escape(comfort_finding)} {html.escape(comfort_text)} The comfort band remains fixed during DR and is separate from the current local setting and the device reference temperature T_ref.</p>
<figure><img src="03_household_energy_comfort.png" alt="Absolute household heat, comfort and paired differences"><figcaption>Blue dots = no DR; red crosses = DR in the absolute-level rows. In the bottom row, left means lower final HVAC energy and up means more discomfort with DR; carrier colors identify the energy source. <a href="03_household_energy_comfort.pdf">Vector PDF</a></figcaption></figure>
{table_html(context_headers, context_rows)}
<p class="note">Room-temperature means include all evaluation hours. End-state gaps use DR minus no DR; a negative gap means a cooler room or less stored heat with DR.</p>
<ul>{''.join('<li>' + html.escape(t) + '</li>' for t in adverse)}</ul>
<details><summary>Separate occupied cold and hot exposure</summary>{table_html(["Controller", "Cold: no DR (K·h)", "Cold: DR (K·h)", "Hot: no DR (K·h)", "Hot: DR (K·h)"], comfort_components)}</details></section>
<section><h2>How do setting changes and room feedback shape recovery?</h2>
<p>{html.escape(f'The synchronized example uses {example_label}, household {example.get("household_id", "—")}, repeat {example_row.get("replicate_id", "—")}. ')}{html.escape(example_selection)}</p>
<figure><img src="01_household_event.png" alt="Synchronized temperature, setting, heat and action timeline for the selected pair"><figcaption>Blue = no DR, red = DR. The pale band is the fixed comfort band; the shaded interval is the event. Filled actions succeeded; hollow actions were rejected. <a href="01_household_event.pdf">Vector PDF</a></figcaption></figure>
{example_story}
<details><summary>Cohort resident setting changes</summary><p>Means per household over {eval_hours} hours. Resident requests include ordinary comfort feedback and DR comfort relief. Executed changes are the successful subset; automatic restoration and participation decisions are counted separately above.</p>{table_html(["Controller", "Requests: no DR", "Requests: DR", "Executed: no DR", "Executed: DR"], action_rows)}</details></section>
<section id="mechanism"><h2>Room feedback and the valve mechanism</h2>
{mechanism_copy}
<figure><img src="04_room_feedback.png" alt="Conducting ratio versus room temperature and versus setting for the three alpha values"><figcaption>Left: the setting stays at {fixed_setting:g}°C — alpha = 0 keeps the conducting ratio at {u0:g} while stronger feedback sharpens the response to warming and cooling. Right: the room stays at {fixed_room:g}°C — raising the setting opens the valve at every alpha. Sampled values: <a href="04_room_feedback_values.csv">CSV table</a>. <a href="04_room_feedback.pdf">Vector PDF</a></figcaption></figure>
<details><summary>Definitions beside the results</summary>{definitions}</details></section>
<section><h2>Study conditions and definitions</h2>
<details><summary>Inputs, comfort prior and simulation timing</summary>
<p>The input is one supplied simulated day of parameterized stochastic occupancy and appliance load, replayed day by day, with Lausanne TMY weather. Each household has one representative decision-maker; household load and gains are counted once. Temperature preference and comfort limits are declared priors, separate from surveyed comfort labels.</p>
<p>Results fork from the same {warmup_days}-day warmup checkpoint per pair, with {physics_s:g} s physics substeps, {warmup_decision_s:g} s warmup decision checks and {decision_s:g} s evaluation decision checks. Ordinary comfort feedback stays on in both arms. The schedule places {n_events} event{'s' if n_events != 1 else ''} of {single_event_h:g} h each ({event_h:g} h of event windows in total), the first starting {ev_start_h:g} h into the evaluation, and {rec_h:g} recovery hours are observed after the last event. Warmup energy and comfort accumulation are excluded from all metrics. Study terminal parameters: {html.escape(mech_params)}.</p></details>
<details><summary>Cohort selection, verification and shared-layer provenance</summary>
<p>The cohort is the frozen {n}-household selection from the parameterized study, reusing its profiles, random-stream semantics and input hashes. Households are the reporting unit. Duplicate EGIDs stay independent building prototypes with no shared heat source. Protocol participation and device execution are recorded separately by the shared runner, DR session manager, arbitration and thermal backend.</p>
<p>Historical results under <code>parameterized_study_2026-10-13</code> used different terminal parameters (B = 2 K, offset = 1 K); their numbers are compatibility references only and are not pooled with this matrix. The archived report stays available in that output directory.</p></details></section>
<section><h2>Downloads and reproduction</h2>
<p><a href="../paired_metrics.csv">Complete paired metrics CSV</a> · <a href="summary.json">Carrier and distribution summary JSON</a> · <a href="../matrix.json">Frozen experiment matrix</a></p>
<p><a href="{html.escape(archive_link)}">Archived earlier study</a> — separate terminal parameters.</p>
<details><summary>{command_environment} reproduction commands and source location</summary><pre>{html.escape(commands)}</pre>
<p>Report writer source: <code>{html.escape(str(source_root))}</code>. Matrix base commit: <code>{html.escape(matrix.get("base_commit", "recorded in frozen matrix"))}</code>. The frozen matrix records source and input hashes; each batch retains configs, profiles, seeds and final checkpoints.</p></details>
<p class="note">{report_location_note}</p></section></main>'''

    css = '''body{margin:0;background:#f5f4f0;color:#21312e;font:17px/1.75 system-ui,"Segoe UI","Microsoft YaHei",sans-serif}header,main{max-width:1140px;margin:auto;padding:48px 32px}header{padding-top:64px;padding-bottom:28px}h1{font-size:40px;line-height:1.3;max-width:860px;margin:10px 0 22px}h2{font-size:25px;line-height:1.4;margin:0 0 18px}h3{font-size:19px;margin:24px 0 10px}.eyebrow{font-size:14px;color:#50685d;letter-spacing:.06em}.lead{font-size:22px;max-width:1000px}.button{display:inline-block;background:#254f41;color:white;padding:10px 20px;border-radius:7px;text-decoration:none;margin:14px 0}section{background:white;padding:32px;margin:0 0 24px;border-radius:12px;border:1px solid #e0e5df}a{color:#235a73}img{display:block;width:100%;height:auto}figure{margin:22px -12px 8px}figcaption,.note{font-size:14px;color:#53645f}.note{overflow-wrap:anywhere}table{border-collapse:collapse;table-layout:fixed;width:100%;min-width:760px;font-size:14px;line-height:1.55}th,td{padding:11px 8px;text-align:right;border-bottom:1px solid #dfe5e0}td{white-space:nowrap}th{background:#eef3ef;white-space:normal;overflow-wrap:break-word;vertical-align:bottom}th:first-child,td:first-child{text-align:left;width:18%;white-space:normal;overflow-wrap:anywhere}.table{overflow-x:auto;margin:24px 0}li{margin:12px 0}details{border-top:1px solid #dfe5e0;padding:18px 0}summary{cursor:pointer;font-weight:650}pre{overflow:auto;background:#f3f5f3;padding:20px;font-size:13px;line-height:1.55}code{overflow-wrap:anywhere}@media(max-width:720px){header,main{padding:22px 16px}section{padding:22px 18px}h1{font-size:30px}.lead{font-size:19px}figure{margin:18px -8px}body{font-size:16px}}'''
    if baseline_matrix:
        from alpha_building_comparison import comparison_section
        comparison = comparison_section(matrix_path, baseline_matrix, out)
        body = body.replace('<section><h2>How much heat', comparison + '<section><h2>How much heat', 1)
        body = body.replace('Archived earlier study</a> — separate terminal parameters.', 'Before building correction</a> — the same alpha controls with the archived building inputs.')
    if comfort_case_json:
        from alpha_comfort_case import case_section
        case = case_section(matrix_path, comfort_case_json, out, path_map)
        body = body.replace('<details><summary>Separate occupied cold and hot exposure</summary>', case + '<details><summary>Separate occupied cold and hot exposure</summary>',1)
    body = re.sub(r'<img src="([^"]+)"([^>]*)>',
                  lambda m: f'<a href="{m[1]}" target="_blank" title="Open full resolution"><img src="{m[1]}"{m[2]}></a>', body)
    document = (f'<!doctype html><html lang="en"><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>{title}</title><style>{css}</style>{body}</html>')
    (out / "report.html").write_text(document, encoding="utf-8")

    md = [f"# {title}", "", *findings, "",
          f"Study: {n} households × {reps} repeats × {len(s['modes'])} controllers × DR/no DR; "
          f"{warmup_days}-day warmup, {eval_hours}-hour evaluation.", "",
          "|" + "|".join(headings) + "|", "|" + "|".join(["---"] * len(headings)) + "|"]
    md += ["|" + "|".join(map(str, r)) + "|" for r in table]
    md += ["", "Units: heat kWh_th/hh; electricity kWh/hh; comfort change K·h/hh. "
           "Repeats are conditional on the same tiled activity replay.", "", *adverse, "",
           f"Full report and figures: {out / 'report.html'}", "",
           f"{command_environment}:", "```bash", commands, "```"]
    (out / "REPORT.md").write_text("\n".join(md), encoding="utf-8")
    return out / "report.html"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--matrix", required=True, type=Path)
    p.add_argument("--archive-href", help="Archive destination for a hosted preview; defaults to a relative link to the authoritative WSL archive")
    p.add_argument("--path-map", nargs=2, metavar=("CONTAINER_PREFIX", "LOCAL_PREFIX"),
                   help="Resolve config reads under a container prefix from a downloaded local tree; frozen files remain unchanged")
    p.add_argument("--baseline-matrix", type=Path, help="Archived baseline; compare only exact current household/repeat/scenario keys")
    p.add_argument("--comfort-case-json", type=Path, help="Verified case evidence; must match the current paired metrics")
    args = p.parse_args()
    print(report(args.matrix, archive_href=args.archive_href, path_map=args.path_map, baseline_matrix=args.baseline_matrix, comfort_case_json=args.comfort_case_json))
