"""Focused report comparison checks; uses temporary synthetic data."""
import csv
import json
import tempfile
from pathlib import Path
from alpha_building_comparison import matched_rows, comparison_section


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        def build(name, delta):
            d = root/name; d.mkdir()
            matrix={'selected_ids':['1'], 'scenarios':{'a0':{'alpha':0}}, 'tasks':[{'scenario_id':'a0','replicate_id':'r000','windows':{'event':[0,7200],'recovery':[7200,259200],'evaluation':[0,259200]}}]}
            (d/'matrix.json').write_text(json.dumps(matrix))
            rows = [dict(scenario_id='a0', replicate_id='r000', household_id='1', window=w,
                         delta_thermal_kWh=delta, delta_mean_temperature_C=0,
                         delta_occupied_degree_hours=0, dr_occupied_degree_hours=0, no_dr_occupied_degree_hours=0,
                         no_dr_mean_temperature_C=20,dr_mean_temperature_C=20,
                         dr_apply_executed=int(w=='event')) for w in ('event','recovery','evaluation')]
            with (d/'paired_metrics.csv').open('w', newline='') as f:
                writer=csv.DictWriter(f,fieldnames=list(rows[0])); writer.writeheader(); writer.writerows(rows)
            return d/'matrix.json'
        old=build('old',-1); new=build('new',-2)
        section=comparison_section(new,old,new.parent)
        rows=list(csv.DictReader((new.parent/'building_comparison_distributions.csv').open(encoding='utf-8')))
        event=next(r for r in rows if r['version']=='After' and r['group']=='all' and r['window']=='event')
        assert float(event['mean']) == 2
        assert all(int(r['n'])==1 for r in rows if r['group'] in ('applied','event_heat_responsive'))
        assert all(r['mean']=='' for r in rows if r['group']=='metric_nonzero' and 'exposure' in r['metric'])
        assert '0 cases show a DR-induced increase' in section and 'full 72-hour evaluation' in section
        assert '19–22' in section and '1 households × 1 repeats' in section
        for filename in ('05_building_comparison.png','05_building_comparison.pdf','building_comparison_distributions.csv'):
            assert (new.parent/filename).is_file() and filename in section
        m=json.loads(new.read_text()); m['selected_ids'].append('2'); new.write_text(json.dumps(m))
        try: matched_rows(new,old)
        except ValueError: pass
        else: raise AssertionError('Missing household was accepted')
        m['selected_ids']=['1']; new.write_text(json.dumps(m))
        csv_path=new.parent/'paired_metrics.csv'
        original=csv_path.read_text()
        csv_path.write_text('\n'.join(line for line in original.splitlines() if ',recovery,' not in line)+'\n')
        try: matched_rows(new,old)
        except ValueError: pass
        else: raise AssertionError('Missing whole window was accepted')
        csv_path.write_text(original)
        m['tasks'][0]['windows']['event']=[1,7200]; new.write_text(json.dumps(m))
        try: matched_rows(new,old)
        except ValueError: pass
        else: raise AssertionError('Different event windows were accepted')
    print('Comparison checks passed: signs, zero/empty groups, links, household mismatch.')


if __name__ == '__main__':
    main()
