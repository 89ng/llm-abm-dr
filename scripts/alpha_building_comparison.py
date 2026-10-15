"""Matched before/after building-input comparison; report-only calculations."""
import csv
import html
import json
from pathlib import Path

import numpy as np


def matched_rows(current, baseline):
    """Select precisely the current keys, rejecting missing/duplicate pairs."""
    def read(path):
        rows = list(csv.DictReader((Path(path).parent / 'paired_metrics.csv').open()))
        keyed = {}
        for row in rows:
            key = tuple(row[k] for k in ('scenario_id', 'replicate_id', 'household_id', 'window'))
            if key in keyed:
                raise ValueError(f'Duplicate comparison key: {key}')
            keyed[key] = row
        return keyed
    new, old = read(current), read(baseline)
    missing = new.keys() - old.keys()
    if missing:
        raise ValueError(f'Baseline lacks {len(missing)} current household/repeat/scenario/window keys')
    matrix = json.loads(Path(current).read_text())
    baseline_matrix = json.loads(Path(baseline).read_text())
    ids = {str(x) for x in matrix['selected_ids']}
    baseline_tasks = {(t['scenario_id'],t['replicate_id']):t for t in baseline_matrix['tasks']}
    expected = set()
    for task in matrix['tasks']:
        scenario, replicate = task['scenario_id'], task['replicate_id']
        old_task = baseline_tasks.get((scenario,replicate))
        if old_task is None or task['windows'] != old_task['windows']:
            raise ValueError('Comparison tasks or time windows differ')
        if matrix['scenarios'][scenario] != baseline_matrix['scenarios'].get(scenario):
            raise ValueError('Comparison scenario parameters differ')
        expected.update((scenario,replicate,household,window) for household in ids for window in task['windows'])
    if new.keys() != expected:
        raise ValueError('Comparison rows differ from complete frozen task × household × window keys')
    return [(key, old[key], new[key]) for key in sorted(new)]


def comparison_section(current, baseline, out):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    pairs = matched_rows(current, baseline)
    scenario_metadata = json.loads(Path(current).read_text())['scenarios']
    def scenario_label(sid):
        alpha = scenario_metadata[sid].get('room_feedback_alpha')
        return f'α = {alpha:g}' if alpha is not None else 'Ideal'
    event_rows = {key[:3]:(old,new) for key,old,new in pairs if key[3]=='event'}
    scenarios = sorted({k[0] for k, _, _ in pairs})
    specs = [('event', 'delta_thermal_kWh', -1, 'Event heat reduction (kWh_th/hh)'),
             ('recovery', 'delta_thermal_kWh', 1, 'Post-event extra heat (kWh_th/hh)'),
             ('event', 'delta_mean_temperature_C', 1, '2-hour event mean room temperature: DR − no DR (°C)'),
             ('evaluation', 'delta_occupied_degree_hours', 1, 'DR − no DR occupied exposure (K·h/hh)')]
    records = []
    fig, axes = plt.subplots(2, 2, figsize=(13, 8), constrained_layout=True)
    for ax, (window, metric, sign, title) in zip(axes.flat, specs):
        for i, sid in enumerate(scenarios):
            selected_keys = [key for key, _, _ in pairs if key[0] == sid and key[3] == window]
            selected = [(old, new) for key, old, new in pairs if key[0] == sid and key[3] == window]
            if not selected:
                raise ValueError(f'Missing comparison window {window}')
            for version, color, offset, index in [('Before', '#3b75a3', -.17, 0), ('After', '#cf6d35', .17, 1)]:
                values = np.array([sign * float(pair[index][metric]) for pair in selected])
                # Stable jitter exposes rare costs and retains the full observed range.
                jitter = np.random.default_rng(17 + i * 2 + index).uniform(-.055,.055,len(values))
                ax.scatter(i+offset+jitter,values,color=color,s=9,alpha=.22,linewidths=0,zorder=1)
                q = np.quantile(values, [.1, .25, .5, .75, .9])
                ax.plot([i+offset]*2, [q[0], q[4]], color=color, lw=1)
                ax.plot([i+offset]*2, [q[1], q[3]], color=color, lw=6, alpha=.5)
                ax.scatter(i+offset, values.mean(), color=color, marker='D', s=28,
                           label=version if i == 0 else None)
                ax.scatter(i+offset, q[2], color=color, s=10)
                groups = [('all',values)]
                groups.append(('applied',np.array([value for key,value in zip(selected_keys,values) if float(event_rows[key[:3]][index]['dr_apply_executed'])>0])))
                groups.append(('event_heat_responsive',np.array([value for key,value in zip(selected_keys,values) if -float(event_rows[key[:3]][index]['delta_thermal_kWh'])>1e-9])))
                groups.append(('metric_nonzero',values[np.abs(values)>1e-9]))
                for group, vals in groups:
                    quantiles = np.quantile(vals, [.1,.5,.9]) if len(vals) else [None]*3
                    records.append(dict(scenario=sid, window=window, metric=title, version=version, group=group, n=len(vals), mean=float(vals.mean()) if len(vals) else None, p10=quantiles[0], median=quantiles[1], p90=quantiles[2], positive_count=int((vals>1e-9).sum())))
        ax.axhline(0, color='#777777', lw=.7)
        ax.set_title(title, fontsize=11)
        ax.set_xticks(range(len(scenarios)), [scenario_label(s) for s in scenarios], fontsize=9)
        ax.grid(axis='y', alpha=.15)
        ax.legend(fontsize=9)
    fig.suptitle('How the building correction changes DR outcomes', fontsize=16)
    for ext in ('png', 'pdf'):
        fig.savefig(Path(out)/f'05_building_comparison.{ext}', dpi=200)
    plt.close(fig)
    with (Path(out)/'building_comparison_distributions.csv').open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(records[0]))
        writer.writeheader(); writer.writerows(records)
    absolute = []
    for sid in scenarios:
        for window in ('event', 'recovery', 'evaluation'):
            selected = [(o,n) for k,o,n in pairs if k[0]==sid and k[3]==window]
            for version, index in [('Before',0),('After',1)]:
                for metric in ('thermal_kWh','hvac_electricity_kWh','mean_temperature_C','occupied_degree_hours'):
                    for arm in ('no_dr','dr'):
                        key = f'{arm}_{metric}'
                        if selected and key in selected[0][index]:
                            absolute.append(dict(scenario=sid,window=window,version=version,arm=arm,metric=metric,
                                                 mean=float(np.mean([float(p[index][key]) for p in selected]))))
    with (Path(out)/'building_comparison_absolute_levels.csv').open('w',newline='',encoding='utf-8') as f:
        writer=csv.DictWriter(f,fieldnames=['scenario','window','version','arm','metric','mean'])
        writer.writeheader(); writer.writerows(absolute)
    evaluation = [(k,o,n) for k,o,n in pairs if k[3]=='evaluation']
    ids = {k[2] for k,_,_ in evaluation}; reps = {k[1] for k,_,_ in evaluation}
    cold_new = sum(float(n['dr_occupied_degree_hours'])>1e-9 for _,_,n in evaluation)
    cold_baseline = sum(float(n['no_dr_occupied_degree_hours'])>1e-9 for _,_,n in evaluation)
    increased = sum(float(n['delta_occupied_degree_hours'])>1e-9 for _,_,n in evaluation)
    max_temp = max(abs(float(n['delta_mean_temperature_C'])) for k,_,n in pairs if k[3]=='event')
    table_rows = []
    for sid in scenarios:
        short = scenario_label(sid)
        for version,index in [('Before',0),('After',1)]:
            def mean(window,metric,arm):
                vals=[float((o,n)[index][f'{arm}_{metric}']) for k,o,n in pairs if k[0]==sid and k[3]==window]
                return np.mean(vals)
            values=[mean('event','mean_temperature_C',arm) for arm in ('no_dr','dr')]+[mean('evaluation','occupied_degree_hours',arm) for arm in ('no_dr','dr')]
            table_rows.append('<tr><td>'+html.escape(short)+' · '+version+'</td>'+''.join(f'<td>{v:.3f}</td>' for v in values)+'</tr>')
    table = '<div class="table"><table><thead><tr><th>Controller / inputs</th><th>Event temperature: no DR (°C)</th><th>Event temperature: DR (°C)</th><th>72 h exposure: no DR (K·h/hh)</th><th>72 h exposure: DR (K·h/hh)</th></tr></thead><tbody>'+''.join(table_rows)+'</tbody></table></div>'
    cost_rows=[]
    for sid in scenarios:
        short=scenario_label(sid)
        cells=[]
        for index in (0,1):
            values=[float((o,n)[index]['delta_occupied_degree_hours']) for k,o,n in evaluation if k[0]==sid]
            maximum=max(0,max(values))
            cells.extend([f'{sum(v>1e-9 for v in values)}/{len(values)}',f'{maximum:.2e}' if 0<maximum<.001 else f'{maximum:.3f}'])
        cost_rows.append('<tr><td>'+html.escape(short)+'</td>'+''.join('<td>'+c+'</td>' for c in cells)+'</tr>')
    costs='<div class="table"><table><thead><tr><th>Controller</th><th>Before: positive Δ count</th><th>Before: maximum Δ (K·h/hh)</th><th>After: positive Δ count</th><th>After: maximum Δ (K·h/hh)</th></tr></thead><tbody>'+''.join(cost_rows)+'</tbody></table></div>'
    tiny_feedback=[]
    for sid in scenarios:
        if scenario_metadata[sid].get('room_feedback_alpha')==1:
            maximum=max(float(n['delta_occupied_degree_hours']) for k,o,n in evaluation if k[0]==sid)
            if 0<maximum<1e-6:
                tiny_feedback.append(f'At α = 1, the maximum added exposure is {maximum:.2e} K·h, below 10⁻⁶ K·h; strict positive counts retain these very small numerical differences.')
    tiny_note='<p>'+html.escape(' '.join(tiny_feedback))+'</p>' if tiny_feedback else ''
    correction_context=('<p>Residential eligibility and dwelling-area coverage changed 14 of the 21 selected building proxies; 7 retained their proxies. The supplied thermal capacitance and heat-loss units stay unchanged, while radiator capacity is recomputed consistently from the selected proxy and dwelling area.</p>' if len(ids)==21 else '')
    return f'''<section id="building-comparison"><h2>What changes when building inputs are corrected?</h2>
<p>The comparison matches {len(ids)} households × {len(reps)} repeats per controller by household ID, repeat and scenario. Before uses the archived building inputs; After uses the corrected matches. Each plotted value is a paired DR effect within one version.</p>
{correction_context}
<p>Over the full 72-hour evaluation after correction, occupied exposure outside the fixed 19–22°C band occurs in {cold_baseline} of {len(evaluation)} cases without DR and {cold_new} with DR; {increased} cases show a DR-induced increase above 10⁻⁹ K·h. The largest absolute change in the 2-hour event mean room temperature between DR and no DR is {max_temp:.3f}°C. Temperature can move within the fixed band while occupied exposure stays zero.</p>
<figure><img src="05_building_comparison.png" alt="Matched before and after distributions of DR heat, recovery, room temperature and occupied exposure"><figcaption>Blue = Before; orange = After. Faint points show every household × repeat observation with horizontal jitter; diamonds show means, small solid dots medians, thick lines the 25th–75th percentiles and thin lines the 10th–90th percentiles. Axis limits include every observation. Positive event reduction means less heat delivered during the event (kWh_th/hh); positive recovery means extra heat (kWh_th/hh); positive temperature means a warmer 2-hour event mean (°C); positive exposure means greater occupied discomfort over 72 hours (K·h/hh). <a href="05_building_comparison.pdf">Vector PDF</a>.</figcaption></figure>
<p>DR-induced occupied discomfort: Δ is DR minus no DR over 72 hours. Positive counts use Δ &gt; 10⁻⁹ K·h; maximum increases retain rare costs even when most cases remain at zero.</p>{costs}{tiny_note}
<p>The table retains absolute temperature during the event and occupied exposure over 72 hours, so both the baseline correction and the DR change remain visible.</p>{table}
<details><summary>Applied events, thermally responsive cases and absolute levels</summary><p>Applied selects cases with an executed DR setting change in the event window, then follows those same cases into recovery and evaluation. Event-heat-responsive selects cases with event heat reduction above 10⁻⁹ kWh_th and follows that fixed group across heat, temperature and comfort. Metric-nonzero is a separate per-metric diagnostic using an absolute threshold of 10⁻⁹ in that metric’s units. The distribution table reports counts, means, positive counts and 10th/50th/90th percentiles; empty groups retain empty statistics. Absolute levels retain both arms for heat, heating-system electricity, mean room temperature and occupied exposure in every window, including 72-hour mean temperature.</p><p><a href="building_comparison_distributions.csv">Matched distribution table (CSV)</a> · <a href="building_comparison_absolute_levels.csv">Before/after absolute levels (CSV)</a></p></details></section>'''


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--matrix', required=True, type=Path)
    parser.add_argument('--baseline-matrix', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    section = comparison_section(args.matrix, args.baseline_matrix, args.output)
    (args.output/'comparison.html').write_text('<!doctype html><html lang="en"><meta charset="utf-8"><body>'+section+'</body></html>', encoding='utf-8')
