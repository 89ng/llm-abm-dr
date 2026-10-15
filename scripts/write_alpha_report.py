"""Create the reader-facing English alpha-study report from verified summaries.

All numbers, the representative example and the mechanism parameters come from
the completed matrix and its analysis; nothing is copied from the earlier
parameterized study report, which stays archived unchanged.
"""
import argparse
import csv
import html
import json
import re
from collections import defaultdict
from pathlib import Path


def _g(v, fmt="{:.3f}"):
    return fmt.format(v) if v is not None else "—"


def report(matrix_path):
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
    eval_hours = int(round(matrix.get("evaluation_days", 3) * 24))
    win = matrix.get("windows") or {}
    ev_s = win.get("event", [0, 7200])
    rec_s = win.get("recovery", [0, 0])
    eval_s = win.get("evaluation", [0, 0])
    event_h = (ev_s[1] - ev_s[0]) / 3600.0
    rec_h = (rec_s[1] - rec_s[0]) / 3600.0
    ev_start_h = (ev_s[0] - eval_s[0]) / 3600.0
    prop = sorted(
        ((sid, m) for sid, m in s["modes"].items()
         if (m.get("scenario") or {}).get("room_feedback_alpha") is not None),
        key=lambda kv: kv[1]["scenario"]["room_feedback_alpha"])
    ideal = [sid for sid, m in s["modes"].items()
             if (m.get("scenario") or {}).get("mode") == "ideal_room_tracking"]
    label = {sid: m.get("label", sid) for sid, m in s["modes"].items()}

    def measure(sid, window, metric="thermal_kWh", arm="delta", stat="mean"):
        return s["modes"][sid]["windows"][window][metric][arm][stat]

    # --- headline --------------------------------------------------------
    lead_sid = prop[-1][0] if prop else (ideal[0] if ideal else next(iter(s["modes"])))
    lead_label = label[lead_sid]
    key_message = (
        f"Across the frozen {n}-household cohort, {lead_label} reduced delivered heat by "
        f"{-measure(lead_sid,'event'):.3f} kWh_th per household during the {event_h:g}-hour DR event, "
        f"returned {measure(lead_sid,'recovery'):.3f} kWh_th of additional heat over the "
        f"{rec_h:g}-hour recovery, and netted {-measure(lead_sid,'evaluation'):.3f} kWh_th over the "
        f"full {eval_hours}-hour window.")

    # --- main comparison table -------------------------------------------
    headings = ["Controller", "No-DR heat (kWh_th/hh)", "DR heat (kWh_th/hh)",
                "Event reduction (kWh_th)", "Post-event extra heat (kWh_th)",
                f"{eval_hours} h heat difference (kWh_th)", f"{eval_hours} h HVAC electricity (kWh)",
                "Occupied discomfort change (K·h)"]
    table = []
    for sid, m in prop + [(sid, s["modes"][sid]) for sid in ideal]:
        table.append([
            label[sid], _g(measure(sid, "evaluation", arm="no_dr"), "{:.2f}"),
            _g(measure(sid, "evaluation", arm="dr"), "{:.2f}"),
            _g(-measure(sid, "event")), _g(measure(sid, "recovery")),
            _g(-measure(sid, "evaluation")),
            _g(-measure(sid, "evaluation", "hvac_electricity_kWh")),
            f'{measure(sid, "evaluation", "occupied_degree_hours"):+.3f}'])
    table = [["0.000" if c == "-0.000" else c for c in row] for row in table]

    # --- participation table ----------------------------------------------
    pheaders = ["Controller", "Accepted / offered", "Zero-magnitude accepts",
                "DR applied", "DR rejected", "Withdrawals",
                "Restores executed", "End gap > 0.1 K"]
    participation = []
    adverse = []
    for sid, m in s["modes"].items():
        p, r, a = m["participation"], m["recovery"], m["adverse_outcomes"]
        participation.append([label[sid],
            f'{p["dr_accepted"]}/{p["actually_offered_person_events"]}',
            str(p["zero_magnitude_acceptances"]), str(p["dr_apply_executed"]),
            str(p["dr_apply_rejected"]), str(p["dr_withdrawn"]),
            str(p["restore_executed"]), str(r["censored_at_0_1C_pairs"])])
        adverse.append(
            f'{label[sid]}: {a["higher_total_final_energy_pairs"]} pairs ended with higher total final energy, '
            f'{a["higher_occupied_discomfort_pairs"]} pairs with higher occupied discomfort; '
            f'mean end-of-window stored-heat gap {r["residual_storage_kWh"]["mean"]:+.3f} kWh_th per household.')

    # --- absolute comfort concentration ------------------------------------
    rows = list(csv.DictReader((root / "paired_metrics.csv").open()))
    grouped = defaultdict(list)
    for r in rows:
        if r["window"] == "evaluation":
            grouped[r["household_id"]].append(float(r["no_dr_occupied_degree_hours"]))
    worst = sorted(((sum(v) / len(v), h) for h, v in grouped.items()), reverse=True)[:3]
    worst_text = "; ".join(
        f"household {h} ({v:.1f} K·h, mean across controllers and repeats)"
        for v, h in worst)

    # --- representative example --------------------------------------------
    example = s.get("representative", {})
    example_row = example.get("paired_full_window", {})
    example_label = label.get(example.get("scenario_id"),
                              example.get("scenario_id", "controller"))
    ex_ev = float(example_row.get("delta_thermal_kWh", 0.0)) if example_row else None
    example_story = ""
    if example_row:
        ev_rows = [r for r in rows if r["task_id"] == example["task_id"]
                   and r["household_id"] == example["household_id"]
                   and r["window"] == "event"]
        eval_row = next((r for r in rows if r["task_id"] == example["task_id"]
                         and r["household_id"] == example["household_id"]
                         and r["window"] == "evaluation"), None)
        if ev_rows and eval_row:
            er = ev_rows[0]
            example_story = (
                f'<p>In this pair the household accepted the event: heat fell by '
                f'{-float(er["delta_thermal_kWh"]):.3f} kWh_th during the {event_h:g} hours, while the '
                f'full-window heat difference is {-float(eval_row["delta_thermal_kWh"]):.3f} kWh_th and occupied '
                f'discomfort changed by {float(eval_row["delta_occupied_degree_hours"]):+.3f} K·h. '
                f'The absolute no-DR level ({float(eval_row["no_dr_thermal_kWh"]):.2f} kWh_th over {eval_hours} h) is shown '
                f'beside the difference so the reduction stays in context.</p>')

    mechanism = s.get("room_feedback") or {}
    mech_params = (
        f'B = {mechanism["band_K"]:g} K, closing offset = {mechanism["offset_K"]:g} K, '
        f'T_ref = {mechanism["t_ref_C"]:g}°C' if mechanism else "B = 2.5 K, offset = 1.25 K, T_ref = 20°C")

    def table_html(headers, data):
        return ('<div class="table"><table><thead><tr>' +
                ''.join(f'<th>{html.escape(h)}</th>' for h in headers) +
                '</tr></thead><tbody>' +
                ''.join('<tr>' + ''.join(f'<td>{html.escape(str(c))}</td>' for c in row) + '</tr>'
                        for row in data) + '</tbody></table></div>')

    findings = [key_message,
        f"alpha = 1 and ideal room tracking are reported as separate columns; alpha = 0 keeps the "
        f"manual setpoint effective — residents and DR can still move the local target.",
        f"Absolute comfort exposure concentrates in a few households: {worst_text}. Paired changes "
        f"should be read together with these baseline levels."]

    mechanism_copy = f'''
<h3>How does room feedback change the valve response?</h3>
<p>The local setting, <em>s</em>, changes the radiator's conducting ratio, <em>u</em>. This ratio runs from 0 (closed) to 1 (fully open). The parameter alpha sets how strongly room temperature feeds back into that response. At alpha = 0, the ratio follows the manual setting. At alpha = 0.25, room temperature adds partial feedback. At alpha = 1, the valve uses the full proportional response to room temperature.</p>
<p>For this study, the proportional band B is {mechanism.get("band_K", 2.5):g} K, the closing offset is {mechanism.get("offset_K", 1.25):g} K, and the reference temperature T_ref is {mechanism.get("t_ref_C", 20):g}°C. The effective temperature and conducting ratio are:</p>
<pre>T_eff = T_ref + alpha × (T_room − T_ref)
u = clip((s + {mechanism.get("offset_K", 1.25):g} K − T_eff) / {mechanism.get("band_K", 2.5):g} K, 0, 1)</pre>
<p>Here, clip limits the result to the range from 0 to 1. Temperature differences use kelvin; the setting, room temperature and reference temperature use degrees Celsius.</p>
<p><strong>With the setting held at 20°C</strong>, alpha = 0 keeps u at 0.5 as room temperature changes. Increasing alpha makes the valve close more strongly as the room warms and open more strongly as it cools. At alpha = 1, the valve moves from fully open at 18.75°C to fully closed at 21.25°C. Alpha = 0.25 spreads the same change over a wider room-temperature range, from 15°C to 25°C.</p>
<p><strong>With room temperature held at 21°C</strong>, raising the setting opens the valve for every alpha. The curves have the same slope through their proportional region. Alpha changes their horizontal position: the setting for u = 0.5 is 20°C at alpha = 0, 20.25°C at alpha = 0.25, and 21°C at alpha = 1. This view shows that manual adjustment remains effective at all three feedback strengths.</p>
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

    commands = f'''# Local WSL Bash — full reproduction without touching existing outputs
cd /home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/implementation
bash scripts/run_alpha_study.sh /home/zhang/llm_abm/outputs/parameterized_alpha_pilot21_reproduction

# Re-render figures and this report only (no physics re-run)
PYTHONPATH=src /home/zhang/llm_abm/.venv/bin/python -m urban_energy.study.analysis \\
  --matrix {matrix_path}
PYTHONPATH=src /home/zhang/llm_abm/.venv/bin/python scripts/write_alpha_report.py \\
  --matrix {matrix_path}
'''

    body = f'''<header><p class="eyebrow">Parameterized residents · winter heating · offline mechanism study</p>
<h1>Room feedback and demand response: how much heat is reduced, and how much returns?</h1>
<p class="lead">{html.escape(key_message)}</p>
<p>Paired DR and no-DR runs on the same frozen cohort ({n} households × {reps} repeats), comparing WCC proportional valves at alpha = 0, 0.25 and 1 with ideal room tracking as a separate capacity-limited reference.</p>
<a class="button" href="#results">Explore the results</a></header>
<main><section id="results"><h2>Demand response: reduction, recovery and comfort</h2>
<p>Means cover all {n} households × {reps} repeats, including declined and unexecuted events. Results are conditional on the declared initial temperature and the frozen {warmup_days}-day warmup history; each household is evaluated for {eval_hours} hours. Heat uses kWh_th, electricity kWh, and comfort change the sum of occupied cold and hot degree-hours (K·h). "Reduction" is no DR minus DR and includes end-of-window stored-heat and target differences; "post-event extra heat" is DR minus no DR.</p>
{table_html(headings, table)}
<ul>{''.join('<li>' + html.escape(t) + '</li>' for t in findings[1:])}</ul></section>
<section><h2>How much heat is reduced, and how much returns?</h2>
<p>The top two rows keep the absolute mean power of both arms; the x-axis is hours from DR start and the shaded band is the {event_h:g}-hour event. Each row shares one y-axis across controllers. The bottom row shows household × repeat pairs of event reduction, post-event extra heat and the {eval_hours}-hour difference; boxes show medians and quartiles, dots are pairs.</p>
<figure><img src="02_reduction_and_recovery.png" alt="Absolute power trajectories and paired reduction/recovery distributions across controllers"><figcaption>Final-electricity means include the zero electricity channel of non-electric households; other carriers are accounted separately in the data table. <a href="02_reduction_and_recovery.pdf">Vector PDF</a></figcaption></figure>
{table_html(pheaders, participation)}
<p class="note">Acceptance is counted against actually offered person-events; each person's decision is deduplicated per event. Zero-magnitude acceptances are separate. Withdrawal fractions use acceptances as denominator. An end gap above 0.1 K marks unrecovered state at the observation end — read it together with stored heat and target state.</p>
<ul>{''.join('<li>' + html.escape(t) + '</li>' for t in adverse)}</ul></section>
<section><h2>Which households face comfort costs?</h2>
<p>Columns are the controllers. The first row gives absolute {eval_hours}-hour delivered heat per household, the second absolute occupied discomfort; the third links the paired energy change to the paired comfort change. Pale dots are stochastic repeats; larger dots are household means. These are descriptive selected-cohort distributions, not population confidence intervals.</p>
<figure><img src="03_household_energy_comfort.png" alt="Absolute household heat, comfort and paired differences"><figcaption>Absolute levels reveal pre-existing underheating that differences alone would hide. <a href="03_household_energy_comfort.pdf">Vector PDF</a></figcaption></figure></section>
<section><h2>When do residents adjust the setting?</h2>
<p>{html.escape(f'The synchronized example uses {example_label}, household {example.get("household_id", "—")}, repeat {example_row.get("replicate_id", "—")}. ')}The declared selection rule prefers the alpha = 1 proportional-WCC scenario with an executed DR application and a resident comfort adjustment, then orders stably by repeat and household; it is a mechanism illustration, not a population-typical case.</p>
<figure><img src="01_household_event.png" alt="Synchronized temperature, setting, heat and action timeline for the selected pair"><figcaption>Blue = no DR, red = DR. The pale band is the fixed comfort band; the shaded interval is the event. Filled actions succeeded; hollow actions were rejected. <a href="01_household_event.pdf">Vector PDF</a></figcaption></figure>
{example_story}</section>
<section id="mechanism"><h2>Room feedback and the valve mechanism</h2>
{mechanism_copy}
<figure><img src="04_room_feedback.png" alt="Conducting ratio versus room temperature and versus setting for the three alpha values"><figcaption>Left: the setting stays at 20°C — alpha = 0 keeps the conducting ratio at 0.5 while stronger feedback sharpens the response to warming and cooling. Right: the room stays at 21°C — raising the setting opens the valve at every alpha. Sampled values: <a href="04_room_feedback_values.csv">CSV table</a>. <a href="04_room_feedback.pdf">Vector PDF</a></figcaption></figure>
<details><summary>Definitions beside the results</summary>{definitions}</details></section>
<section><h2>Study conditions and definitions</h2>
<p>The input is one supplied simulated day of parameterized stochastic occupancy and appliance load, replayed day by day, with Lausanne TMY weather. Each household has one representative decision-maker; household load and gains are counted once. Temperature preference and comfort limits are declared priors, separate from surveyed comfort labels.</p>
<p>Results fork from the same {warmup_days}-day warmup checkpoint per pair: physics substeps are 60 s and evaluation decision checks follow the matrix (300 s in the pilot recipe; 900 s warmup checks where a rebanched matrix records them). Ordinary comfort feedback stays on in both arms. The DR event starts {ev_start_h:g} h into the evaluation window, lasts {event_h:g} h, and {rec_h:g} recovery hours are observed. Warmup energy and comfort accumulation are excluded from all metrics. Study terminal parameters: {html.escape(mech_params)}.</p>
<details><summary>Cohort selection, verification and shared-layer provenance</summary>
<p>The cohort is the frozen {n}-household selection (the pilot matrix uses the 21-household sample described in planning as the 20-building test) from the parameterized study, reusing its profiles, random-stream semantics and input hashes. Duplicate EGIDs stay independent building prototypes with no shared heat source. The shared runner, DRSessionManager, arbitration and thermal backend are the accepted shared implementation; protocol participation and device execution are recorded separately.</p>
<p>Historical results under <code>parameterized_study_2026-10-13</code> used different terminal parameters (B = 2 K, offset = 1 K); their numbers are compatibility references only and are not pooled with this matrix. The archived report stays available in that output directory.</p></details></section>
<section><h2>Downloads and reproduction</h2>
<p><a href="../paired_metrics.csv">Complete paired metrics CSV</a> · <a href="summary.json">Carrier and distribution summary JSON</a> · <a href="../matrix.json">Frozen experiment matrix</a></p>
<p>Archived earlier study: <code>/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/current300/analysis/report.html</code> (retained unchanged; separate terminal parameters).</p>
<details><summary>Local WSL Bash reproduction commands and source location</summary><pre>{html.escape(commands)}</pre>
<p>Study source: <code>{html.escape(str(matrix_path.parent.parent / 'implementation'))}</code>. Fixed baseline main d3377d3 / vendor 2cf86db; each batch keeps its own source snapshot, configs, profiles, seeds, input digests and final checkpoints.</p></details>
<p class="note">Authoritative report: {html.escape(str(out / 'report.html'))}. Windows preview copies are for reading only; computation and records stay in WSL.</p></section></main>'''

    body = re.sub(r'<img src="([^"]+)"([^>]*)>',
                  lambda m: f'<a href="{m[1]}" target="_blank" title="Open full resolution"><img src="{m[1]}"{m[2]}></a>', body)
    css = '''body{margin:0;background:#f5f4f0;color:#21312e;font:17px/1.75 system-ui,"Segoe UI","Microsoft YaHei",sans-serif}header,main{max-width:1140px;margin:auto;padding:48px 32px}header{padding-top:64px;padding-bottom:28px}h1{font-size:40px;line-height:1.3;max-width:860px;margin:10px 0 22px}h2{font-size:25px;line-height:1.4;margin:0 0 18px}h3{font-size:19px;margin:24px 0 10px}.eyebrow{font-size:14px;color:#50685d;letter-spacing:.06em}.lead{font-size:22px;max-width:1000px}.button{display:inline-block;background:#254f41;color:white;padding:10px 20px;border-radius:7px;text-decoration:none;margin:14px 0}section{background:white;padding:32px;margin:0 0 24px;border-radius:12px;border:1px solid #e0e5df}a{color:#235a73}img{display:block;width:100%;height:auto}figure{margin:22px -12px 8px}figcaption,.note{font-size:14px;color:#53645f}table{border-collapse:collapse;width:100%;font-size:14px;line-height:1.55}th,td{padding:11px 10px;text-align:right;border-bottom:1px solid #dfe5e0;white-space:nowrap}th:first-child,td:first-child{text-align:left}th{background:#eef3ef}.table{overflow-x:auto;margin:24px 0}li{margin:12px 0}details{border-top:1px solid #dfe5e0;padding:18px 0}summary{cursor:pointer;font-weight:650}pre{overflow:auto;background:#f3f5f3;padding:20px;font-size:13px;line-height:1.55}code{overflow-wrap:anywhere}@media(max-width:720px){header,main{padding:22px 16px}section{padding:22px 18px}h1{font-size:30px}.lead{font-size:19px}figure{margin:18px -8px}body{font-size:16px}}'''
    document = (f'<!doctype html><html lang="en"><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>Room feedback and demand response</title><style>{css}</style>{body}</html>')
    (out / "report.html").write_text(document, encoding="utf-8")

    md = ["# Room feedback and demand response — pilot results", "", *findings, "",
          f"Study: {n} households × {reps} repeats × {len(s['modes'])} controllers × DR/no DR; "
          f"{warmup_days}-day warmup, {eval_hours}-hour evaluation.", "",
          "|" + "|".join(headings) + "|", "|" + "|".join(["---"] * len(headings)) + "|"]
    md += ["|" + "|".join(map(str, r)) + "|" for r in table]
    md += ["", "Units: heat kWh_th/hh; electricity kWh/hh; comfort change K·h/hh. "
           "Repeats are conditional on the same tiled activity replay.", "", *adverse, "",
           f"Full report and figures: {out / 'report.html'}", "",
           "Local WSL Bash:", "```bash", commands, "```"]
    (out / "REPORT.md").write_text("\n".join(md), encoding="utf-8")
    return out / "report.html"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--matrix", required=True, type=Path)
    print(report(p.parse_args().matrix))
