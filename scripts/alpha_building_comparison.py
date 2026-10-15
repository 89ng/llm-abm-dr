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
    ids = {str(x) for x in matrix['selected_ids']}
    for scenario, replicate, _, window in new:
        actual = {k[2] for k in new if (k[0], k[1], k[3]) == (scenario, replicate, window)}
        if actual != ids:
            raise ValueError('Comparison household counts differ from frozen matrix')
    return [(key, old[key], new[key]) for key in sorted(new)]


def comparison_section(current, baseline, out):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    pairs = matched_rows(current, baseline)
    scenarios = sorted({k[0] for k, _, _ in pairs})
    specs = [('event', 'delta_thermal_kWh', -1, 'Event heat reduction (kWh_th/hh)'),
             ('recovery', 'delta_thermal_kWh', 1, 'Post-event extra heat (kWh_th/hh)'),
             ('evaluation', 'delta_mean_temperature_C', 1, 'DR − no DR mean room temperature (°C)'),
             ('evaluation', 'delta_occupied_degree_hours', 1, 'DR − no DR occupied exposure (K·h/hh)')]
    records = []
    fig, axes = plt.subplots(2, 2, figsize=(13, 8), constrained_layout=True)
    for ax, (window, metric, sign, title) in zip(axes.flat, specs):
        for i, sid in enumerate(scenarios):
            selected = [(old, new) for key, old, new in pairs if key[0] == sid and key[3] == window]
            if not selected:
                raise ValueError(f'Missing comparison window {window}')
            for version, color, offset, index in [('Before', '#3b75a3', -.17, 0), ('After', '#cf6d35', .17, 1)]:
                values = np.array([sign * float(pair[index][metric]) for pair in selected])
                q = np.quantile(values, [.1, .25, .5, .75, .9])
                ax.plot([i+offset]*2, [q[0], q[4]], color=color, lw=1)
                ax.plot([i+offset]*2, [q[1], q[3]], color=color, lw=6, alpha=.5)
                ax.scatter(i+offset, values.mean(), color=color, marker='D', s=28,
                           label=version if i == 0 else None)
                ax.scatter(i+offset, q[2], color=color, s=10)
                for group, vals in [('all', values), ('applied', np.array([sign*float(p[index][metric]) for p in selected if float(p[index]['dr_apply_executed']) > 0])), ('nonzero', values[np.abs(values)>1e-9])]:
                    quantiles = np.quantile(vals, [.1,.5,.9]) if len(vals) else [None]*3
                    records.append(dict(scenario=sid, window=window, metric=title, version=version, group=group, n=len(vals), mean=float(vals.mean()) if len(vals) else None, p10=quantiles[0], median=quantiles[1], p90=quantiles[2], positive_count=int((vals>1e-9).sum())))
        ax.axhline(0, color='#777777', lw=.7)
        ax.set_title(title, fontsize=11)
        ax.set_xticks(range(len(scenarios)), [s.replace('wcc_proportional_terminal-', '').replace('-tref20-b2.5-o1.25','').replace('ideal_room_tracking','Ideal') for s in scenarios], fontsize=9)
        ax.grid(axis='y', alpha=.15)
        ax.legend(fontsize=9)
    fig.suptitle('Building inputs: matched before and after', fontsize=16)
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
    max_temp = max(abs(float(n['delta_mean_temperature_C'])) for _,_,n in evaluation)
    return f'''<section id="building-comparison"><h2>What changes when building inputs are corrected?</h2>
<p>The comparison matches {len(ids)} households × {len(reps)} repeats per controller by household ID, repeat and scenario. Before uses the archived building inputs; After uses the corrected matches. Each plotted value is a paired DR effect within one version.</p>
<p>After correction, {cold_new} of {len(evaluation)} household × repeat × controller cases have occupied exposure outside the fixed 19–22°C band during DR. The largest absolute change in evaluation mean room temperature between DR and no DR is {max_temp:.3f}°C. Room-temperature changes and occupied exposure answer separate questions: temperature can move within the fixed band while exposure stays zero.</p>
<figure><img src="05_building_comparison.png" alt="Matched before and after distributions of DR heat, recovery, room temperature and occupied exposure"><figcaption>Blue = Before; orange = After. Diamonds show means, small dots medians, thick lines the 25th–75th percentiles and thin lines the 10th–90th percentiles. All matched cases enter these distributions. Positive event reduction means heat saved; positive recovery means extra heat; positive exposure means greater occupied discomfort. <a href="05_building_comparison.pdf">Vector PDF</a>.</figcaption></figure>
<details><summary>Applied events, nonzero responses and absolute levels</summary><p>Applied includes cases with an executed DR setting change. Nonzero is selected separately for each metric using an absolute threshold of 10⁻⁹ in that metric’s units. The distribution table reports counts, means, positive counts and 10th/50th/90th percentiles for all three groups; empty groups retain empty statistics. Absolute levels retain both arms for heat, heating-system electricity, mean room temperature and occupied exposure in every window.</p><p><a href="building_comparison_distributions.csv">Matched distribution table (CSV)</a> · <a href="building_comparison_absolute_levels.csv">Before/after absolute levels (CSV)</a></p></details></section>'''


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
