"""F06-D/E offline only. Forecast a pause trigger on F04's estimates.
No I/O with AFA, live tools, processes, or game. Does not simulate game physics.
"""
from pathlib import Path
import datetime as dt, math
from f04_clock import Hybrid
from f04_replay import load
from f06_metrics import save_csv

def forecast(rows,cut,target,margin,reference_limit=None):
    if not 1<=target-cut<=1023 or margin<=0 or margin>=target-cut:
        raise ValueError('invalid horizon')
    c=Hybrid(cut)
    out=dict(cut=cut,target=target,margin=margin,status='no_anchor',id=None,estimate=None,
             reference=None,remaining=None,projected_low=None,projected_high=None)
    for x,r,_ in rows:
        e=c.add(x,None if c.anchor else r)
        if c.fault:return dict(out,status=c.fault)
        if e is None:continue
        if e.grade!='estimate':return dict(out,status=e.reason)
        if e.observed_frame<target-margin:continue
        # Actual reference is allowed only for scoring, never for trigger selection.
        score=r if r is not None and reference_limit is not None and r<=reference_limit else None
        remain=target-score if score is not None else None
        if e.observed_frame>=target:return dict(out,status='too_late')
        return dict(out,status='scored' if score is not None else 'forecast_only',
                    id=x.fid,estimate=e.observed_frame,reference=score,remaining=remain,
                    projected_low=None if remain is None else remain-2,
                    projected_high=None if remain is None else remain-1)
    return dict(out,status='insufficient' if c.anchor else 'no_anchor')

def main():
    root=Path(__file__).resolve().parent/'experiments'
    cases=[('F01-F02-20261230-232807-373924',1500,2523,3850),
           ('F01-F02-20261230-232807-373924',2610,3633,3850),
           ('F01-F02-20261230-114631-946967',3900,4923,None),
           ('F01-F02-20261230-232011-029821',3900,4923,None)]
    out=root/dt.datetime.now().strftime('F06-shadow-%Y%m%d-%H%M%S-%f')
    out.mkdir()
    result=[]
    for s,start,target,limit in cases:
        data=load(root/s)
        for margin in (4,5,8):
            result.append(dict(session=s,**forecast(data,start,target,margin,limit)))
    save_csv(out/'forecast.csv',result)
    print(out)
    print((out/'forecast.csv').read_text(encoding='utf-8-sig'))

if __name__=='__main__':main()
