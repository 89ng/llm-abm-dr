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
            (d/'matrix.json').write_text(json.dumps({'selected_ids': ['1']}))
            rows = [dict(scenario_id='a0', replicate_id='r000', household_id='1', window=w,
                         delta_thermal_kWh=delta, delta_mean_temperature_C=0,
                         delta_occupied_degree_hours=0, dr_occupied_degree_hours=0,
                         dr_apply_executed=0) for w in ('event','recovery','evaluation')]
            with (d/'paired_metrics.csv').open('w', newline='') as f:
                writer=csv.DictWriter(f,fieldnames=list(rows[0])); writer.writeheader(); writer.writerows(rows)
            return d/'matrix.json'
        old=build('old',-1); new=build('new',-2)
        section=comparison_section(new,old,new.parent)
        rows=list(csv.DictReader((new.parent/'building_comparison_distributions.csv').open(encoding='utf-8')))
        event=next(r for r in rows if r['version']=='After' and r['group']=='all' and r['window']=='event')
        assert float(event['mean']) == 2
        assert all(r['mean']=='' for r in rows if r['group']=='applied')
        assert '19–22' in section and '1 households × 1 repeats' in section
        for filename in ('05_building_comparison.png','05_building_comparison.pdf','building_comparison_distributions.csv'):
            assert (new.parent/filename).is_file() and filename in section
        (new.parent/'matrix.json').write_text(json.dumps({'selected_ids':['1','2']}))
        try: matched_rows(new,old)
        except ValueError: pass
        else: raise AssertionError('Missing household was accepted')
    print('Comparison checks passed: signs, zero/empty groups, links, household mismatch.')


if __name__ == '__main__':
    main()
