"""F06 passive timing analysis. Times are local epoch milliseconds for log joins.
The measurement is AFA-log -> receipt of ruler state, never physical key latency.
"""
import bisect, csv, datetime as dt, json, math, re, statistics as st
from collections import Counter
from dataclasses import dataclass,asdict
from pathlib import Path
from engine import usable, SPEED

PAUSE='1x_paused'
RUN='1x_running'
ACT=re.compile(r'\[HotkeyActions\]\s+Action(PressPause|ReleasePause|33ms)\s')
WAITS=(50,75,100,125,150,200)
@dataclass(frozen=True)
class Point:
    ms:float
    fid:int
    cap:int
    state:str
    ref:int
    ok:bool
    cycle:int|None
    width:int|None

def point(ms,s):
    return Point(ms,s['frameId'],s['captureTimestampNs'],s.get('battleState') or '?',
                 s['totalElapsedFrames'],usable(s),s.get('currentFrame'),s.get('rawPixelWidth'))

def action(line):
    match=ACT.search(line)
    if not match:return None
    try: ms=round(dt.datetime.fromisoformat(line[:23]).timestamp()*1000)
    except ValueError:return None
    return ms,{'PressPause':'F','ReleasePause':'Space','33ms':'R'}[match[1]]

def read_actions(path,low,high):
    with path.open(encoding='utf-8-sig',errors='replace') as f:
        return [a for line in f if (a:=action(line)) and low<=a[0]<=high]

def percentile(values,p=.95):
    return round(sorted(values)[max(0,math.ceil(len(values)*p)-1)],3) if values else None

def dist(values):
    return dict(n=len(values),median=round(st.median(values),3) if values else None,
                p95=percentile(values),maximum=percentile(values,1))

def wilson(k,n,z=1.959964):
    if not n:return None
    p=k/n
    radius=z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))
    return [round(max(0,(p+z*z/(2*n)+sign*radius)/(1+z*z/n)),6) for sign in (-1,1)]

def analyze(points,actions):
    pts=[]
    for x in points:
        if pts and (x.ms<pts[-1].ms or x.fid<pts[-1].fid or x.cap<pts[-1].cap):
            raise ValueError('时钟或截图编号回退，请分段')
        if not pts or x.fid!=pts[-1].fid:pts.append(x)
    times=[p.ms for p in pts]
    acts=sorted(actions)
    out=[]
    for j,(t,key) in enumerate(acts):
        after=acts[j+1][0]-t if j+1<len(acts) else math.inf
        before=t-acts[j-1][0] if j else math.inf
        i=bisect.bisect_left(times,t)
        pre=pts[bisect.bisect_left(times,t-85):i]
        post=pts[i:bisect.bisect_left(times,t+min(360,after-20))]
        op={'F':'pause','R':'pulse','Space':'resume'}[key]
        if key=='F' and pre and pre[-1].state==PAUSE:op='resume'
        row=dict(ms=t,key=key,op=op,status='pending',before=None,final=None,delta=None,
                 pre_id=None,first_id=None,final_id=None,first_ms=None,stable_ms=None,
                 first_change_ms=None,run_seen=False,edge=False,cycle0=None,cycle1=None,
                 width0=None,width1=None,midpoint_frames=None,spacing_ms=None,
                 **{'gate'+str(w):None for w in WAITS})
        out.append(row)
        if j and key==acts[j-1][1]=='R' and before<2000:row['spacing_ms']=round(before,3)
        def reject(why):row.update(status=why)
        if min(before,after)<280:
            reject('overlap');continue
        if len(pre)<2 or len(post)<6 or t-pre[-1].ms>55 or post[-1].ms-t<220:
            reject('coverage');continue
        seq=pre+post
        if any(y.fid!=x.fid+1 or y.ms-x.ms>90 or not 0<y.cap-x.cap<=90_000_000
               for x,y in zip(seq,seq[1:])):
            reject('gap');continue
        if not all(p.ok and p.state in (RUN,PAUSE) and 0<=p.ref<=3850 for p in seq):
            reject('invalid_state_or_cost');continue
        if any(b.ref<a.ref or b.ref-a.ref>3 for a,b in zip(seq,seq[1:])):
            reject('reference_jump');continue
        p=pre[-1]
        want=RUN if op=='pause' else PAUSE
        if any(x.state!=want or (want==PAUSE and x.ref!=p.ref) for x in pre):
            reject('precondition');continue
        dest=RUN if op=='resume' else PAUSE
        end=post[-1]
        if end.state!=dest:
            reject('no_expected_state');continue
        def stable(x):
            return x.state==dest and (dest==RUN or x.ref==end.ref)
        k=len(post)-1
        while k and stable(post[k-1]):k-=1
        if len(post)-k<3 or end.ms-post[k].ms<60:
            reject('unstable_tail');continue
        # Retrospective first sample of the final stable run, and a separate
        # confirmation timestamp after three distinct samples and >= 60 ms.
        confirm=next(x for x in post[k+2:] if x.ms-post[k].ms>=60)
        change=next((x for x in post if x.ref!=p.ref or x.state!=p.state),None)
        first=post[k]
        delta=first.ref-p.ref
        ran=any(q.state==RUN for q in post)
        ambiguous=op=='pulse' and not ran and delta==0
        edge=(p.cycle in (0,1,29) or first.cycle in (0,1))
        row.update(status='unconfirmed' if ambiguous else 'ok',before=p.ref,
                   final=first.ref,delta=delta,pre_id=p.fid,first_id=first.fid,final_id=end.fid,
                   first_ms=None if ambiguous else round(first.ms-t,3),
                   stable_ms=None if ambiguous else round(confirm.ms-t,3),
                   first_change_ms=round(change.ms-t,3) if change else None,
                   run_seen=ran,edge=edge,cycle0=p.cycle,cycle1=first.cycle,
                   width0=p.width,width1=first.width)
        if op!='pulse':continue
        row['midpoint_frames']=round(sum((y.cap-x.cap)*15e-9*(SPEED[x.state]+SPEED[y.state])
                 for x,y in zip([p]+post,post)),4)
        for w in WAITS:
            # Causal gate: wait for positive motion evidence plus 3 paused IDs
            # on the same reference. No zero-motion auto-retry.
            for h in range(2,len(post)):
                sample=post[h]
                if sample.ms-t<w:continue
                if not any(x.state==RUN or x.ref!=p.ref for x in post[:h+1]):continue
                if all(x.state==PAUSE and x.ref==sample.ref for x in post[h-2:h+1]):
                    row['gate'+str(w)]=round(sample.ms-t,3) if sample.ref==end.ref else -1
                    break
    return out

def summarize(events):
    clean=[r for r in events if r['status']=='ok']
    pa=[r for r in clean if r['op']=='pause']
    pu=[r for r in clean if r['op']=='pulse']
    lost=sum(r['op']=='pulse' and r['status']=='unconfirmed' for r in events)
    def rates(rows):
        n=len(rows)
        k=sum(r['delta']>=2 for r in rows)
        return dict(n=n,zero=sum(r['delta']==0 for r in rows),one=sum(r['delta']==1 for r in rows),
                    multi=k,rate=k/n if n else None,wilson95=wilson(k,n))
    result=dict(actions=len(events),status=dict(Counter(r['status'] for r in events)),
                pause_advance=dict(Counter(r['delta'] for r in pa)),pulses=rates(pu),
                away_from_cycle_boundary=rates([r for r in pu if not r['edge']]),
                unconfirmed=lost,spacing=dist([r['spacing_ms'] for r in pu if r['spacing_ms'] is not None]))
    for op in ['pause','resume','pulse']:
        group=[r for r in clean if r['op']==op]
        result[op]={k:dist([r[k] for r in group if r[k]!=None]) for k in ('first_ms','stable_ms','first_change_ms')}
    result['gates']={}
    for w in WAITS:
        vals=[r['gate'+str(w)] for r in pu]
        result['gates'][str(w)]=dict(wrong=vals.count(-1),no_decision=vals.count(None),
                                    **dist([v for v in vals if v is not None and v>=0]))
    return result

def save_csv(path,rows):
    with path.open('w',encoding='utf-8-sig',newline='') as stream:
        if rows:
            w=csv.DictWriter(stream,fieldnames=rows[0].keys())
            w.writeheader();w.writerows(rows)

def save_json(path,obj):
    path.write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf8')

