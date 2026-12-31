"""Offline only. Compare archived F06-C and individual historical pulses."""
from collections import Counter
from datetime import datetime
from dataclasses import replace
import json
from f06_metrics import analyze,save_json,save_csv
from f06_v2_replay import ROOT,live
from f06c_core import Controller,PAUSE,RUN
from test_f06c_v12 import points

def recorded():
    name='093352-833512'
    meta=json.loads((ROOT/('F06C-20261231-'+name)/'result.json').read_text(encoding='utf8'))
    c=Controller()
    receipts=iter(meta['afa'][1:])
    for p in points(name):
        if p.ref<15:continue
        key=c.feed(p)
        if c.terminal:break
        if key:
            if c.count==4:break
            t,k=next(receipts)
            if k!=key or not -12<=t-p.ms<=12:raise ValueError('receipt mismatch')
            c.ack(k)
    return c

def synthetic(c):
    if c.count!=4 or c.terminal:raise ValueError('no proposal')
    c.ack('R')
    b=c.last
    for i in range(1,31):
        moved=int(i>=4)
        p=replace(b,ms=b.ms+i*1000/60,cap=b.cap+round(i*1e9/60),fid=b.fid+i,
                  state=RUN if i in (3,4) else PAUSE,ref=b.ref+moved,
                  cycle=b.cycle+moved,width=b.width+5*moved)
        if c.feed(p):raise ValueError('unexpected proposal')
        if c.terminal:break
    return c.reason

def history():
    rows=[]
    for folder in sorted(ROOT.glob('F06-live-20261231-*')):
        pts,acts,_=live(folder)
        ids={p.fid:i for i,p in enumerate(pts)}
        for e in analyze(pts,acts):
            if e['op']!='pulse' or e['status']!='ok':continue
            i=ids[e['pre_id']]
            row=dict(folder=folder.name,fid=pts[i].fid,cycle=pts[i].cycle,delta=e['delta'])
            for ack in (True,False):
                c=Controller()
                c.last=pts[i]
                c.target=c.last.ref+4
                c.propose('R')
                if ack:c.ack('R')
                decision='incomplete'
                for p in pts[i+1:i+65]:
                    k=c.feed(p)
                    if k or c.terminal:
                        decision=('bounded' if c.pending else 'continue') if k else c.reason
                        break
                row['logged' if ack else 'silent']=decision
            rows.append(row)
    return rows

def counts(rows):
    return {key:dict(Counter(str(r['delta'])+' '+r[key] for r in rows)) for key in ('logged','silent')}

if __name__=='__main__':
    out=ROOT/datetime.now().strftime('F06C-v13-audit-%Y%m%d-%H%M%S-%f')
    out.mkdir()
    c=recorded()
    rows=history()
    save_csv(out/'pulses.csv',rows)
    data=dict(real_prefix=list(c.events),historical=counts(rows),synthetic_fourth_R=synthetic(c))
    save_json(out/'summary.json',data)
    print(out,data['historical'],data['synthetic_fourth_R'])
