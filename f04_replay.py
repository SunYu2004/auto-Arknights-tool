"""Run with python -B f04_replay.py. Read archived AFO sessions, never write to them."""
import csv,json,math,statistics as st
from datetime import datetime
from pathlib import Path
from f04_clock import Hybrid,Tick,cost,FPS,NS
ROOT=Path(__file__).resolve().parent
SPANS=(150,300,600,963,1023,1200,1800)
SAFE=3850

def load(folder):
    prev=None
    rows=[]
    with (folder/'raw_snapshots.jsonl').open(encoding='utf8') as f:
        for line in f:
            raw=json.loads(line)
            if raw.get('kind')!='live':
                continue
            s=raw['snapshot']
            tick=Tick.from_snapshot(raw['rx_ns'],s)
            if prev is not None and tick.fid==prev:
                continue
            rows.append((tick,cost(s),s.get('totalElapsedFrames')))
            prev=tick.fid
    return rows

def csvout(path,rows):
    if not rows: return
    with path.open('x',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

def full(rows,cut=3900,target=4923):
    clock=Hybrid(cut)
    trace=[]
    cross=None
    for x,r,shown in rows:
        est=clock.add(x,None if clock.anchor else r)
        if est is None:
            if clock.fault:break
            continue
        row=dict(id=x.fid,seconds=round((x.cap-clock.anchor.cap)/NS,6),state=x.state,
                 ruler_display=shown,ruler_valid=int(r is not None),estimate=round(est.value,6),
                 nearest=est.frame,observed=est.observed_frame,quality=est.grade,reason=est.reason,
                 switch_halfwidth=round(est.switch_halfwidth,5),missing=clock.missing)
        trace.append(row)
        if cross is None and est.grade=='estimate' and est.observed_frame>=target:
            cross=row
    return clock,trace,cross

def trial(rows,index,cut,span):
    # Replay an independent warm-up and then strip all cost information.
    target=cut+span
    z=dict(cut=cut,span=span,status='',reason='',at_target=None,raw_cap=None,
           raw_rx=None,rounded_delta=None,cross_delta=None,cross_id=None,target_id=None,bias=None)
    a=index[cut]
    b=index[target]
    c=Hybrid(cut)
    for i in range(max(0,a-125),a+1):
        x,r,_=rows[i]
        c.add(x,r)
    if c.anchor is None or c.anchor.fid!=rows[a][0].fid:
        return dict(z,status='no_anchor',reason=c.reason)
    z['bias']=c.bias
    # Neither target occurrence nor classification affects the predicted value.
    hit=rounded=None
    bad=False
    end=None
    for i in range(a+1,min(len(rows),b+12)):
        x,r,_=rows[i]
        est=c.add(x)
        if est is None:
            if i<=b:
                return dict(z,status='stopped',reason=c.fault)
            break
        if i<=b and (r is None or x.state!='1x_running'):
            bad=True
        if est.frame>=target and rounded is None:
            rounded=(x.fid,r-target if r is not None else None)
        if est.observed_frame>=target and hit is None:
            hit=(x.fid,r-target if r is not None else None)
        if i==b:
            end=est
        if i>=b and hit is not None:break
    x=rows[b][0]
    status='clean' if not bad and end.grade=='estimate' else 'review'
    return dict(z,status=status,reason=end.reason if not bad else 'state_or_reference',
                at_target=end.value-target,raw_cap=(x.cap-c.anchor.cap)*FPS/NS-span,
                raw_rx=(x.rx-c.anchor.rx)*FPS/NS-span,rounded_delta=rounded[1] if rounded else None,cross_delta=hit[1] if hit else None,
                cross_id=hit[0] if hit else None,target_id=x.fid)

def windows(rows):
    index={}
    for i,(x,r,_) in enumerate(rows):
        if r is not None and r<=SAFE:
            index.setdefault(r,i)
    for cut in range(60,SAFE,30):
        if cut not in index:continue
        for span in SPANS:
            if cut+span in index:
                yield trial(rows,index,cut,span)

def stats(rows):
    out=[]
    for name in ['ALL']+sorted(set(r['session'] for r in rows)):
        for n in SPANS:
            group=[r for r in rows if r['span']==n and (name=='ALL' or r['session']==name)]
            clean=[r for r in group if r['status']=='clean']
            if not clean:continue
            for key in ('at_target','raw_cap','raw_rx','rounded_delta','cross_delta'):
                v=[r[key] for r in clean if r[key] is not None]
                if not v:continue
                av=sorted(map(abs,v))
                out.append(dict(session=name,span=n,metric=key,candidates=len(group),
                           clean=len(clean),n=len(v),bias=round(st.mean(v),6),
                           mae=round(st.mean(av),6),p95=round(av[math.ceil(.95*len(v))-1],6),
                           maximum=round(max(av),6),within_1=sum(d<=1 for d in av),
                           exact=sum(d==0 for d in av),early=sum(d<0 for d in v),late=sum(d>0 for d in v)))
    return out

def main():
    folder=ROOT/'experiments'/datetime.now().strftime('F04-%Y%m%d-%H%M%S-%f')
    folder.mkdir()
    print(folder)
    trials=[]
    obs=[]
    phases=[]
    for src in sorted((ROOT/'experiments').glob('F01-F02-*')):
        if not (src/'raw_snapshots.jsonl').is_file():continue
        rows=load(src)
        c,trace,hit=full(rows)
        obs.append(dict(session=src.name,count=len(rows),anchor=c.anchor.fid if c.anchor else None,
                        bias=c.bias,target=hit,terminal=c.reason))
        if trace:
            csvout(folder/(src.name+'-trace.csv'),trace)
        # Additional off-grid check of all 30 cycle phases. Not independent sessions.
        index={}
        for pos,(x,r,_) in enumerate(rows):
            if r is not None and r<=SAFE:
                index.setdefault(r,pos)
        for cut in range(1110,1140):
            if cut in index and cut+1023 in index:
                phases.append(dict(session=src.name,**trial(rows,index,cut,1023)))
        for w in windows(rows):
            trials.append(dict(session=src.name,**w))
    csvout(folder/'phase_windows.csv',phases)
    csvout(folder/'phase_summary.csv',stats(phases))
    summary=stats(trials)
    csvout(folder/'windows.csv',trials)
    csvout(folder/'summary.csv',summary)
    (folder/'sessions.json').write_text(json.dumps(obs,indent=2),encoding='utf8')
    for row in summary:
        if row['session']=='ALL' and row['span']==1023:
            print(row)
    print([s for s in obs if s['anchor']])
if __name__=='__main__':
    main()
