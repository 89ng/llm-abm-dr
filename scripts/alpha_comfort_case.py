"""Render a verified adverse case alongside the cohort comfort results."""
import html
import json
import shutil
import sys
from pathlib import Path


def case_section(matrix_path, evidence_path, out, path_map=None):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
    from urban_energy.study.analysis import read_csv, numeric, save_figure
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    matrix=json.loads(Path(matrix_path).read_text())
    evidence=json.loads(Path(evidence_path).read_text())
    evaluation=next(r for r in evidence['pair_windows'] if r['window']=='evaluation')
    task=next(t for t in matrix['tasks'] if t['task_id']==evaluation['task_id'])
    hid=str(evaluation['household_id'])
    root=Path(matrix_path).parent
    def local(path):
        path=Path(path)
        if path_map and path.is_relative_to(Path(path_map[0])):
            return Path(path_map[1])/path.relative_to(Path(path_map[0]))
        return path if path.is_absolute() else root/path
    result=json.loads((local(task['output_dir'])/'pair_result.json').read_text())
    attempt=local(result['attempt_dir'])
    current=next(r for r in read_csv(root/'paired_metrics.csv') if r['task_id']==task['task_id'] and r['household_id']==hid and r['window']=='evaluation')
    for metric in ('delta_thermal_kWh','delta_occupied_degree_hours','dr_occupied_degree_hours','no_dr_occupied_degree_hours'):
        if abs(float(current[metric])-float(evaluation[metric]))>1e-8:
            raise ValueError(f'Comfort case evidence differs from current matrix: {metric}')
    start,end=task['windows']['event']
    fig,axes=plt.subplots(3,1,figsize=(11,7.5),sharex=True,constrained_layout=True)
    for arm,color,label in [('no_dr','#3b75a3','No DR'),('with_dr','#c85145','DR')]:
        rows=[r for r in read_csv(attempt/arm/'timeseries.csv.gz') if r['household_id']==hid]
        x=[(numeric(r,'interval_end_s')-start)/3600 for r in rows]
        axes[0].plot(x,[numeric(r,'temperature_C') for r in rows],color=color,label=label)
        axes[1].step(x,[numeric(r,'target_C') for r in rows],where='pre',color=color,label=label)
        axes[2].step(x,[numeric(r,'heat_kW') for r in rows],where='pre',color=color,label=label)
    axes[0].axhspan(19,22,color='#d7e8d5',alpha=.4,label='Fixed comfort band')
    for ax,label in zip(axes,['Room temperature (°C)','Applied local setting (°C)','Delivered heat (kW)']):
        ax.set_ylabel(label); ax.set_xlim(-2,24); ax.axvspan(0,(end-start)/3600,color='#ead9be',alpha=.35); ax.legend(fontsize=9); ax.grid(alpha=.15)
    axes[-1].set_xlabel('Hours from DR start; shaded interval = 2-hour event')
    alpha=matrix['scenarios'][evaluation['scenario_id']].get('room_feedback_alpha')
    fig.suptitle(f'Household {hid}, α = {alpha:g}, {evaluation["replicate_id"]}: comfort and recovery',fontsize=14)
    save_figure(fig,Path(out),'06_comfort_case'); plt.close(fig)
    shutil.copyfile(evidence_path,Path(out)/'comfort_case_evidence.json')
    recovery=next(r for r in evidence['pair_windows'] if r['window']=='recovery')
    event=next(r for r in evidence['pair_windows'] if r['window']=='event')
    exposure=float(evaluation['delta_occupied_degree_hours'])
    share=100*float(recovery['delta_occupied_degree_hours'])/exposure if exposure>1e-9 else 0
    story=''
    relief=[e for e in evidence.get('events',[]) if e.get('reason')=='dr_reduce_discomfort' and e.get('executed') in (True,'True')]
    superseded=any((r.get('person',{}).get('dr_event') or {}).get('restore_state')=='superseded' for r in evidence.get('restore_feedback',[]))
    if relief and superseded:
        action=relief[0]
        story=f" A resident comfort adjustment at hour {float(action['h_from_event']):.2f} sets the local setting to {float(action['requested_value']):.2f}°C. At event expiry the restore state is superseded: the later resident setting retains control. Subsequent resident adjustments and delivered heat determine the recovery shown below."
    return f'''<h3>A household with prolonged recovery</h3><p>Household {html.escape(hid)}, α = {alpha:g}, repeat {html.escape(evaluation['replicate_id'])}: occupied exposure over 72 hours is {float(evaluation['no_dr_occupied_degree_hours']):.3f} K·h without DR and {float(evaluation['dr_occupied_degree_hours']):.3f} K·h with DR. The increase is {exposure:.3f} K·h; {share:.1f}% accrues after the event. Event heat reduction is {-float(event['delta_thermal_kWh']):.3f} kWh_th, followed by {float(recovery['delta_thermal_kWh']):.3f} kWh_th extra recovery heat.{story}</p><details><summary>Follow this household’s room temperature, local setting and heat delivery</summary><figure><img src="06_comfort_case.png" alt="Absolute room temperature, applied local setting and delivered heat for the comfort-cost case"><figcaption>Blue = no DR; red = DR. The pale green band is the fixed 19–22°C comfort band. Event shading covers hours 0–2; the view follows recovery through hour 24. The local-setting traces show actual applied settings, including resident adjustments. This selected adverse case explains an observed cost; cohort counts remain the comparison above. <a href="06_comfort_case.pdf">Vector PDF</a> · <a href="comfort_case_evidence.json">Verified case evidence</a></figcaption></figure></details>'''


if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--matrix',required=True,type=Path); p.add_argument('--evidence',required=True,type=Path); p.add_argument('--output',required=True,type=Path)
    args=p.parse_args(); args.output.mkdir(parents=True,exist_ok=True)
    section=case_section(args.matrix,args.evidence,args.output)
    (args.output/'comfort_case.html').write_text('<!doctype html><html lang="en"><meta charset="utf-8"><body>'+section+'</body></html>',encoding='utf-8')
