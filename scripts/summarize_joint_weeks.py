"""Recompute per-meter outcomes and verify the complete task movements from source cycles."""
import csv,json,sys,math,hashlib
from pathlib import Path
from datetime import datetime,timedelta
from collections import defaultdict,Counter
import numpy as np
BASE=Path(sys.argv[1]); OUT=BASE/(sys.argv[3] if len(sys.argv)>3 else 'results');OUT.mkdir(exist_ok=True)
ARMS=('baseline','evening_voluntary','solar_voluntary','joint_voluntary','evening_target','solar_target','joint_target')
def rows(path):
    with path.open() as f:return list(csv.DictReader(f))
def write(name,data):
    with (OUT/name).open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(data[0]));w.writeheader();w.writerows(data)
def check(x,y,atol=1e-6):
    if not np.allclose(x,y,atol=atol,rtol=0,equal_nan=True):raise ValueError(f'Paired audit error: {np.nanmax(np.abs(np.array(x)-np.array(y)))}')
def js(p):return json.loads(p.read_text())
days=[];hhrows=[];moves=[];ops=[];scope=[];checks=Counter()
for season in ('winter','spring'):
  solar_rows=rows(BASE/'solar'/f'{season}.csv'); pv=np.array([float(r['pv_w'])/4000 for r in solar_rows])
  for rep in range(10):
    rid=f'r{rep:03d}';a=BASE/'appliance'/season/rid;t=BASE/(sys.argv[2] if len(sys.argv)>2 else 'thermal')/season/rid
    assert (t/'complete.json').exists(),t
    ap=np.load(a/'baseline.npz',allow_pickle=False);ids=list(ap['household_id']); original=ap['values']; C=list(ap['channels']); wet=ap['wet_w']; wc=list(ap['wet_channels'])
    stamp=list(ap['timestamps']); ix={x:i for i,x in enumerate(stamp)}; assert stamp==[r['timestamp'] for r in solar_rows] and len(stamp)==2304
    home=original[:,:,C.index('occupancy')]; sleep=original[:,:,C.index('sleeping')]
    cv={(r['household_id'],r['cycle_id']):r for r in rows(a/'cycles.csv')}; md=js(a/'household_metadata.json')
    for (hid,g),row in cv.items():
        j=ids.index(hid);q=int(row['start']);assert home[j,q] and not sleep[j,q],(season,rid,hid,g,'baseline start')
    checks['input_release']+=1;pre=14*96;end=21*96;last=24*96
    for arm in ARMS:
        dp=js(t/f'{arm}_dispatch.json'); pack=np.load(t/f'{arm}.npz',allow_pickle=False)
        assert set(ids)==set(pack['household_id']) and list(pack['timestamps'])==stamp
        seq=[list(pack['household_id']).index(h) for h in ids];v=pack['values'][seq]; names=list(pack['channels'])
        ch=lambda k:v[:,:,names.index(k)]
        private=ch('private_meter_kwh');outside=ch('outside_meter_kwh');hv=ch('hvac_kwh_e'); heat=ch('hvac_kwh_th')
        actual=private+hv; cold=ch('occupied_cold_kh');hot=ch('occupied_hot_kh')
        check(ch('occupied_h'),home/4); assert np.sum(cold<0)+np.sum(hot<0)==0
        sub=pack['comfort5m_values'][seq]; sn=list(pack['comfort5m_channels']);check(sub[:,:,sn.index('occupied_cold_kh')].reshape(len(seq),-1,3).sum(2),cold[:,pre:])
        t0=sub[:,:,sn.index('temperature_start_c')]; t1=sub[:,:,sn.index('temperature_end_c')];check(t0[:,1:],t1[:,:-1])
        def degree(a,b):
            cross=(a*b<0); upper=np.maximum(a,b); out=(np.maximum(a,0)+np.maximum(b,0))/2;out[cross]=upper[cross]**2/(2*np.abs((b-a)[cross]));return out*sub[:,:,sn.index('occupied_h')]
        check(degree(19-t0,19-t1),sub[:,:,sn.index('occupied_cold_kh')]);check(degree(t0-22,t1-22),sub[:,:,sn.index('occupied_hot_kh')])
        if arm=='baseline':
            baseline=actual.copy();base_private=private.copy();baseline_heat=hv.copy();base_cold=cold.copy();base_hot=hot.copy();base_t0=t0[:,0].copy();check(private,original[:,:,0]/4000);check(outside,original[:,:,1]/4000)
        check(t0[:,0],base_t0);check(private[:,:pre],base_private[:,:pre]);check(outside,original[:,:,1]/4000)
        check(ch('private_sensible_kwh')-original[:,:,2]/4000,(private-base_private)*.5)
        checks['arm']+=1
        for j,hid in enumerate(ids):
            known=np.isfinite(baseline[j]).all();assert known==(hid not in ('446','753','788')) and known==np.isfinite(actual[j]).all()
            key=dict(season=season,rep=rid,arm=arm,household_id=hid); n=int(md[hid]['household_size']);schedule=dp['decisions'].get(hid,{})
            changed=schedule.get('wet_moves',[]); seen=set(); revised={}; device_delta=np.zeros(len(pv));meter_fixed=baseline[j].copy()
            for offer in schedule.get('wet_offers',[]):
                ops.append({**key,'offer_json':json.dumps(offer,separators=(',',':'))})
            for move in changed:
                dd=np.zeros(len(pv)); group=[]; old=[];new=[]
                for cyc in move['cycles']:
                    g=str(cyc['cycle_id']);assert g not in seen;seen.add(g); src=cv[hid,g]
                    i0,i1=int(src['start']),int(src['end']); ns=ix[cyc['shifted_start']]; ne=ns+i1-i0
                    revised[g]=(ns,ne)
                    assert src['meter']=='household' and home[j,ns] and not sleep[j,ns] and pre<=ns<last and ne<=last
                    assert datetime.fromisoformat(cyc['shifted_start'])>=datetime.fromisoformat(cyc['earliest_start']) and datetime.fromisoformat(cyc['shifted_end'])<=datetime.fromisoformat(cyc['latest_completion'])
                    profile=wet[j,i0:i1,wc.index(src['appliance'])]/4000;check(profile.sum(),float(cyc['kwh']))
                    dd[i0:i1]-=profile;dd[ns:ne]+=profile;group.append(src['appliance']);old.append(i0);new.append(ns)
                check(dd.sum(),0);device_delta+=dd
                day=(datetime.fromisoformat(move.get('service_day',move['day'])+'T00:00')-datetime.fromisoformat(stamp[0]).replace(tzinfo=None)).days
                win=slice(day*96+40,day*96+60);dself=np.minimum(pv,meter_fixed+dd)-np.minimum(pv,meter_fixed)
                shift=int(move['completion_delay_minutes'])
                moves.append({**key,'day':move['day'],'service_day':move.get('service_day',move['day']),'service':move['window'],'task':'+'.join(group),'group_id':move['group_id'],'start_before':stamp[min(old)],'start_after':stamp[min(new)],'signed_minutes':shift,'late_minutes':max(shift,0),'early_minutes':max(-shift,0),'cycle_kwh':move['original_cycle_kwh'],'absorbed_destination_solar_kwh':float(np.minimum(np.maximum(dd,0),np.maximum(0,pv-meter_fixed))[win].sum()) if known else '', 'incremental_selfuse_fixed_heat_kwh':float(dself.sum()) if known else ''})
                meter_fixed+=dd
            occupied_appliance_slots=set()
            for (hh,g),src in cv.items():
                if hh!=hid:continue
                lo,hi=revised.get(g,(int(src['start']),int(src['end'])))
                for qtr in range(lo,hi):
                    pos=(src['appliance'],qtr)
                    assert pos not in occupied_appliance_slots,(season,rid,arm,hid,pos)
                    occupied_appliance_slots.add(pos)
                parent=src['predecessor_cycle_id'].removesuffix('.0')
                if parent:
                    pred=cv[hid,parent]
                    pe=revised.get(parent,(int(pred['start']),int(pred['end'])))[1]
                    assert pe<=lo,(season,rid,arm,hid,parent,g,pe,lo)
            check(private[j]-base_private[j],device_delta)
            check(private[j,pre:].sum(),base_private[j,pre:].sum())
            sbase=np.minimum(pv,baseline[j]);sc=np.minimum(pv,actual[j]);imports=np.maximum(actual[j]-pv,0);bimport=np.maximum(baseline[j]-pv,0)
            if known:check(sc+imports,actual[j])
            def amount(x):return float(np.sum(x)) if known else None
            hit=0
            for di in range(7):
                st=pre+di*96; sl=slice(st+68,st+88); b=baseline[j,sl].sum();saved=(baseline[j,sl]-actual[j,sl]).sum();q=.1*b
                met=bool(saved>=q-1e-7) if known and q>1e-8 else None
                if met:hit+=1
                days.append({**key,'day':stamp[st][:10],'evening_occupied_h':float(home[j,sl].sum()/4),'evening_gross0_kwh':b if known else None,'quota_kwh':q if known else None,'delivered_kwh':saved if known else None,'met':int(met) if met is not None else None,'deficit_kwh':max(q-saved,0) if met is not None else None,'overshoot_kwh':max(saved-q,0) if met is not None else None,'private_appliance_saving_kwh':float((base_private[j,sl]-private[j,sl]).sum()),'hvac_electric_saving_kwh':amount(baseline_heat[j,sl]-hv[j,sl]),'evening_import_reduction_kwh':amount(bimport[sl]-imports[sl])})
            w=slice(pre,end); f=slice(pre,last);x=slice(end,last)
            delays=[m['completion_delay_minutes'] for m in changed]
            drc=cold[j,f].sum();drh=hot[j,f].sum()
            hhrows.append({**key,'applicable':known,'member_count':n,'met_nights':hit if known else None,'gross_week_kwh':amount(actual[j,w]),'generation_week_kwh':float(pv[w].sum()),'self_use_week_kwh':amount(sc[w]),'added_self_use_week_kwh':amount(sc[w]-sbase[w]),'import_week_kwh':amount(imports[w]),'export_week_kwh':amount(pv[w]-sc[w]),'saved_import_week_kwh':amount(bimport[w]-imports[w]),'added_self_use_with_tail_kwh':amount(sc[f]-sbase[f]),'saved_import_with_tail_kwh':amount(bimport[f]-imports[f]),'thermal_week_kwh':float(heat[j,w].sum()),'home_h_week':float(home[j,w].sum()/4),'cold_week_kh':float(cold[j,w].sum()),'hot_week_kh':float(hot[j,w].sum()),'cold_tail_kh':float(cold[j,x].sum()),'hot_tail_kh':float(hot[j,x].sum()),'added_cold_with_tail_kh':float(drc-base_cold[j,f].sum()),'added_hot_with_tail_kh':float(drh-base_hot[j,f].sum()),'cold_person_kh_lower':float(drc),'cold_person_kh_upper':float(n*drc),'hot_person_kh_lower':float(drh),'hot_person_kh_upper':float(n*drh),'shifts':len(delays),'delayed_min':sum(max(0,d) for d in delays),'advanced_min':sum(max(0,-d) for d in delays)})
  print('finished',season,flush=True)
write('household_evenings.csv',days);write('household_weeks.csv',hhrows);write('chore_moves.csv',moves);write('offers.csv',ops)
def scalar(rows,k):return sum(float(r[k]) for r in rows if r[k] is not None)
summary=[]
for season in ('winter','spring'):
 for arm in ARMS:
    allrows=[r for r in hhrows if r['season']==season and r['arm']==arm];known=[r for r in allrows if r['applicable']]
    ev=[r for r in days if r['season']==season and r['arm']==arm and r['met'] is not None]
    nrep=len({r['rep'] for r in allrows}); dv=lambda k:scalar(known,k)/nrep
    e=[r['delivered_kwh'] for r in ev]
    summary.append(dict(season=season,arm=arm,hhs_known=len(known)//nrep,days=len(ev),hits=sum(r['met'] for r in ev),any_night_hhs=sum(r['met_nights']>0 for r in known)/nrep,all_nights_hhs=sum(r['met_nights']==7 for r in known)/nrep,evening_target_kwh=scalar(ev,'quota_kwh')/nrep,evening_saved_kwh=sum(e)/nrep,evening_shortfall_kwh=scalar(ev,'deficit_kwh')/nrep,evening_overshoot_kwh=scalar(ev,'overshoot_kwh')/nrep,import_evening_saved_kwh=scalar(ev,'evening_import_reduction_kwh')/nrep,pv_selfuse_kwh=dv('self_use_week_kwh'),added_pv_week_kwh=dv('added_self_use_week_kwh'),pv_selfcons_pct=100*dv('self_use_week_kwh')/dv('generation_week_kwh'),selfsuff_pct=100*dv('self_use_week_kwh')/dv('gross_week_kwh'),added_pv_w_tail_kwh=dv('added_self_use_with_tail_kwh'),saved_import_w_tail_kwh=dv('saved_import_with_tail_kwh'),added_cold_w_tail_kh=scalar(allrows,'added_cold_with_tail_kh')/nrep,added_hot_w_tail_kh=scalar(allrows,'added_hot_with_tail_kh')/nrep,shifts=scalar(allrows,'shifts')/nrep,delay_h=scalar(allrows,'delayed_min')/60/nrep,advance_h=scalar(allrows,'advanced_min')/60/nrep))
write('comparison.csv',summary)
assert checks=={'input_release':20,'arm':140} and len(days)==15680 and len(hhrows)==2240
(OUT/'audit.json').write_text(json.dumps(dict(checks=checks,days=len(days),weeks=len(hhrows),moves=len(moves),extent='7 civil days plus 3 full tail days; 13 accountable meters, comfort and chores 16',root=str(BASE)),indent=2))
