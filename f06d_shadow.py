"""No live connections, OS input or AFA files. Classify archived action effects only."""
from pathlib import Path
from datetime import datetime
from collections import Counter
import csv,json
from f06_metrics import PAUSE,RUN,Point,save_json,save_csv
from f06c_core import valid,same
ROOT=Path(__file__).resolve().parent/'experiments'

def read(folder):
    with (folder/'frames.csv').open(encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            yield Point(float(r['ms']),int(r['fid']),int(r['cap']),r['state'],int(r['ref']),
                        r['ok']=='True',int(r['cycle']) if r['cycle'] else None,
                        int(r['width']) if r['width'] else None)

def classify(key,b,pts):
    if not valid(b) or key not in ('F','R') or b.state!=(RUN if key=='F' else PAUSE):return 'bad_base'
    prev=b
    run=[]
    stable=None
    count=0
    for p in pts:
        if p.ms-b.ms>410:break
        if not valid(p) or p.fid!=prev.fid+1 or not 0<p.cap-prev.cap<=40000000 or not 0<=p.ms-prev.ms<=60:return 'bad_sample'
        if p.ref-prev.ref not in (0,1,2) or (p.cycle-b.cycle)%30!=p.ref-b.ref:return 'inconsistent'
        if p.state==RUN:
            if stable is not None:return 'resumed_again'
            run.append(p)
        elif key=='F' or run:
            if stable is None or same(stable)!=same(p):stable=p;count=0
            count+=1
        elif same(p)!=same(b):return 'early_change'
        prev=p
    if stable is None or count<8 or prev.ms-stable.ms<160 or stable.ms-b.ms>240:return 'unconfirmed'
    d=prev.ref-b.ref
    if key=='F':return 'pause_effect' if 0<=d<=3 and prev.ms-b.ms>=300 else 'uncertain'
    if not run or not 10<=run[0].ms-b.ms<=180:return 'uncertain'
    if b.cycle in (0,1) or prev.cycle in (0,1) or min(b.width,prev.width)==0:return 'boundary_hold'
    if d!=1:return 'zero_or_multi'
    if not 3<=prev.width-b.width<=8 or len(run) not in (2,3):return 'uncertain'
    if not 12000000<=run[-1].cap-run[0].cap<=37000000:return 'uncertain'
    if any(same(x) not in (same(b),same(prev)) for x in run):return 'inconsistent'
    if len(run)==3 and (same(run[0])!=same(b) or same(run[-1])!=same(prev)):return 'uncertain'
    return 'single_effect'

def audit():
    rows=[]
    for folder in sorted(ROOT.glob('F06C-20261231-*')):
        report=json.loads((folder/'result.json').read_text(encoding='utf8'))
        if not report['keys']:continue
        pts=list(read(folder))
        # Only locally issued command stamps, never AFA receipts or result labels.
        for cmd in report['keys']:
            i=max(i for i,p in enumerate(pts) if p.ms<=cmd['ms'])
            b=pts[i]
            if b.ref!=cmd['ref'] or cmd['ms']-b.ms>35:decision='bad_alignment'
            else:decision=classify(cmd['key'],b,pts[i+1:i+32])
            rows.append(dict(report=folder.name,key=cmd['key'],ref=b.ref,fid=b.fid,decision=decision))
    return rows

if __name__=='__main__':
    rows=audit()
    folder=ROOT/datetime.now().strftime('F06D-shadow-%Y%m%d-%H%M%S-%f')
    folder.mkdir()
    save_csv(folder/'actions.csv',rows)
    data=dict(actions=len(rows),reports=len(set(r['report'] for r in rows)),
              outcomes=Counter(r['key']+' '+r['decision'] for r in rows))
    save_json(folder/'summary.json',data)
    print(folder,data)
