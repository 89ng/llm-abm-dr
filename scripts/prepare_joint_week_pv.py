"""Prepare a common virtual rooftop sensitivity using actual hourly PV AC yield."""
import csv,json,hashlib,sys
from datetime import datetime,timedelta,timezone
from pathlib import Path
from zoneinfo import ZoneInfo

def generate(study, source):
    output=study/'solar'
    output.mkdir(exist_ok=True)
    ref=list(csv.DictReader((source/'summary.csv').open()))
    assert len(ref)==1 and abs(float(ref[0]['installed_kwp'])-8.36)<1e-9
    tz=ZoneInfo('Europe/Zurich')
    hourly={datetime.fromisoformat(r['timestamp']):float(r['ac_kw']) for r in csv.DictReader((source/'hourly.csv').open())}
    assert len(hourly)==8760 and min(hourly.values())>=0
    meta={}
    for season,month,day in [('winter',1,15),('spring',4,16)]:
        begin=datetime(2025,month,day,tzinfo=tz)-timedelta(days=14)
        totals=[0.,0.,0.]
        with (output/(season+'.csv')).open('w',newline='') as f:
            w=csv.writer(f);w.writerow(['timestamp','pv_w'])
            for t in range(24*96):
                civil=begin+timedelta(minutes=t*15)
                ref_hour=civil.astimezone(timezone(timedelta(hours=1))).replace(minute=0)
                power=hourly[ref_hour]*3/8.36*1000
                w.writerow([civil.isoformat(),format(power,'.14g')])
                if 14*96<=t<21*96:
                    totals[0]+=power/4000
                    if 10<=civil.hour<15:totals[1]+=power/4000
                    if 17<=civil.hour<22:totals[2]+=power/4000
        meta[season]=dict(civil_start=begin.isoformat(),target_week_generation_kwh=totals[0],solar_window_kwh=totals[1],evening_window_kwh=totals[2])
    meta.update(assumption='3 kWp virtual share per private meter, common reference roof trace; no storage or communal pooling',reference_egid=ref[0]['egid'],reference_kwp=8.36,source_sha256=hashlib.sha256((source/'hourly.csv').read_bytes()).hexdigest(),resampling='constant mean within each source standard-time hour, mapped via offset')
    (output/'manifest.json').write_text(json.dumps(meta,indent=2))
    print(meta)

if __name__=='__main__':
    generate(Path(sys.argv[1]),Path(sys.argv[2]))
