"""Read old sessions. Never edit them. Without arguments include F06 live and paired F01 sessions."""
import csv,json,sys,datetime as dt
from pathlib import Path
from f06_metrics import Point,analyze,save_json,save_csv
from f06_observer import report
from f06_offline import load,candidates
from f06_v2 import evidence,summary
ROOT=Path(__file__).resolve().parent/'experiments'

def live(folder):
    meta=json.loads((folder/'meta.json').read_text(encoding='utf8'))
    actions=json.loads((folder/'keys.json').read_text(encoding='utf8'))
    def number(s):return int(s) if s else None
    with (folder/'frames.csv').open(encoding='utf-8-sig') as f:
        points=[Point(float(r['ms']),int(r['fid']),int(r['cap']),r['state'],int(r['ref']),
                   r['ok']=='True',number(r['cycle']),number(r['width'])) for r in csv.DictReader(f)]
    if len(points)!=meta['frames']:raise ValueError('incomplete session '+folder.name)
    return points,actions,meta

def replay(names=()):
    out=ROOT/dt.datetime.now().strftime('F06-v2-audit-%Y%m%d-%H%M%S-%f')
    out.mkdir()
    print(out,flush=True)
    totals=[]
    combined=[]
    done=set()
    if names:
        sources=[ROOT/name for name in names]
    else:
        sources=sorted(ROOT.glob('F06-live-*'))+sorted(ROOT.glob('F01-F02-*'))
    for d in sources:
        if d.resolve().parent!=ROOT.resolve() or d.name in done:raise ValueError(d.name)
        done.add(d.name)
        if d.name.startswith('F06-live-'):
            pts,actions,meta=live(d)
            kind='v2_live' if meta.get('algorithm')=='F06-v2' else 'v1_live'
        elif d.name.startswith('F01-F02-') and not names:
            if not (d/'replicator.log').exists() or 'pulse settled:' not in (d/'replicator.log').read_text(encoding='utf-8-sig',errors='replace'):continue
            pts=load(d)
            logs=list(candidates(pts))
            if len(logs)!=1:continue
            actions=logs[0][1]
            meta={}
            kind='legacy_estimated_sync'
        else:raise ValueError(d.name)
        target=out/d.name
        target.mkdir()
        data=report(target,pts,actions,meta)['v2']
        rows=evidence(pts,analyze(pts,actions),meta)
        combined.extend(dict(session=d.name,**r) for r in rows)
        totals.append(dict(session=d.name,kind=kind,**data))
        print(d.name,data['raw'],{k:v for k,v in data['labels'].items() if v})
    save_csv(out/'pulses.csv',combined)
    save_json(out/'sessions.json',totals)
    if names and totals and all(t['kind']=='v2_live' for t in totals):
        # Group indices are per session. Never pair across sessions.
        result=summary(combined)
        result['groups']=[g for t in totals for g in t['groups']]
        result['sessions']=list(names)
        result['planned']=50*len(names)
        save_json(out/'cohort.json',result)
    return out

if __name__=='__main__':replay(sys.argv[1:])

