"""No live adapters. Isolated test harness, historical prefix and pulse replays."""
from pathlib import Path
from datetime import datetime
from collections import Counter
from dataclasses import replace
import json
from f06c_core import Controller,PAUSE,RUN
from f06_metrics import Point,save_json,save_csv,analyze
from f06_v2_replay import live,ROOT

def sim(target=145,delay=420,advance=2,pattern=(),offset=0,ack=True,hold=6):
    c=Controller(target,delay)
    actual=15
    command=None
    when=-1
    idx=0
    for i in range(900):
        if command is None:
            actual=15+i//2
            state=RUN
        elif command=='F':
            if i-when<hold:
                state=RUN
            else:
                state=PAUSE
                actual=c.base.ref+advance
        else:
            amount=pattern[idx-1] if idx<=len(pattern) else 1
            length=1 if amount==0 else amount*2
            state=RUN if 3<=i-when<3+length else PAUSE
            if i-when==4:actual+=amount
        phase=(actual-offset)%30
        visible=actual-int(phase==1)
        cycle=(visible-offset)%30
        p=Point(i*1000/60,1000+i,round(i*1e9/60),state,visible,True,cycle,
                0 if not cycle else 6+int((cycle-2)*156/27))
        k=c.feed(p)
        if c.terminal:break
        if k:
            command=k
            when=i
            if k=='R':idx+=1
            if ack:c.ack(k)
    return c,actual

def replay(d):
    pts,acts,meta=live(d)
    byid={x.fid:i for i,x in enumerate(pts)}
    prefix=Controller()
    for p in pts:
        if p.ref<15:continue
        if prefix.feed(p) or prefix.terminal:break
    rows=[]
    for e in analyze(pts,acts):
        if e['op']!='pulse' or e['status']!='ok':continue
        i=byid[e['pre_id']]
        start=pts[i]
        # Isolate one historic pulse. Stop on a proposed next key; no dispatch.
        c=Controller()
        c.target=start.ref+4
        c.last=start
        c.propose('R')
        c.ack('R')
        outcome='incomplete'
        for p in pts[i+1:i+65]:
            k=c.feed(p)
            if k or c.terminal:
                outcome=c.reason or ('bounded_interval' if c.pending else 'next_proposal')
                break
        rows.append(dict(source=d.name,pre_id=start.fid,ref=start.ref,delta=e['delta'],
                         decision=outcome,mid=e['midpoint_frames'],time=round(c.last.ms-start.ms,2)))
    return rows,dict(source=d.name,decision=prefix.reason or ('would_pause' if prefix.sent else 'no_trigger'),
                     ref=prefix.last.ref if prefix.last else None,estimate=prefix.pred)

def main():
    out=ROOT/datetime.now().strftime('F06C-audit-%Y%m%d-%H%M%S-%f')
    out.mkdir()
    history=[]
    prefixes=[]
    for d in sorted(ROOT.glob('F06-live-*')):
        rows,first=replay(d)
        prefixes.append(first)
        if d.name.startswith('F06-live-20261231-'):history.extend(rows)
    trials=[]
    for t in (145,153,165):
        for g in (320,420,600):
            for n in (1,2):
                c,real=sim(t,g,n)
                trials.append(dict(target=t,delay=g,pause_advance=n,actual=real,
                     outcome=c.reason,steps=c.count,total_ms=round(c.last.ms-c.events[0]['ms'],2)))
    stress=[]
    for o in range(30):
        for n in (1,2):
            c,real=sim(145,420,n,offset=o)
            stress.append(dict(offset=o,advance=n,actual=real,result=c.reason))
    save_csv(out/'prefix.csv',prefixes)
    save_csv(out/'pulses.csv',history)
    save_csv(out/'simulation.csv',trials)
    save_csv(out/'phase_stress.csv',stress)
    data=dict(prefixes=prefixes,pulses=Counter(r['decision'] for r in history),
              simulation=Counter(r['outcome'] for r in trials),
              phase_stress=Counter(r['result'] for r in stress),
              wrong_success=sum(r['actual']!=145 and r['result']=='target' for r in stress))
    save_json(out/'summary.json',data)
    print(out)
    print(data)
if __name__=='__main__':main()
