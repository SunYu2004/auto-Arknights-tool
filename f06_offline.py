"""Read archived sessions and existing AFA text logs. All outputs in a new F06 folder."""
import os,re,json,bisect,datetime as dt
from collections import Counter
from pathlib import Path
from f06_metrics import point,analyze,summarize,save_csv,save_json,read_actions,dist
ROOT=Path(__file__).resolve().parent
LOG=Path(os.environ.get('APPDATA',''))/'ArknightsFrameAssistant/PC/logs'
SETTLED=re.compile(r'pulse settled: frame_id=(\d+) elapsed=(\d+) delta=(\d+)')
PAUSED=re.compile(r'runtime pause confirmed: frame_id=(\d+) elapsed=(\d+) advanced=(\d+)')
def load(folder):
    meta=json.loads((folder/'metadata.json').read_text(encoding='utf-8-sig'))
    origin=dt.datetime.fromisoformat(meta['start']).timestamp()*1000
    pts=[]
    with (folder/'raw_snapshots.jsonl').open(encoding='utf8') as f:
        for line in f:
            r=json.loads(line)
            if r.get('kind')=='live':
                pts.append(point(origin+(r['rx_ns']-meta['origin_ns'])/1e6,r['snapshot']))
    return pts

def candidates(pts):
    for log in LOG.glob('afa-*.log'):
        acts=read_actions(log,pts[0].ms,pts[-1].ms)
        if acts:yield log,acts

def match(pts,events,settled):
    byid={x.fid:i for i,x in enumerate(pts)}
    stamps=[x.ms for x in pts]
    matched=[]
    for fid,ref,delta in settled:
        r=dict(fid=fid,reported=delta,ref=ref,key_ms=None,observed=None,pre=None,final=None,
               last_ms=None,next_id=None,next_ref=None,next_ms=None,verdict='missing_id')
        matched.append(r)
        if fid not in byid:continue
        i=byid[fid]
        a=pts[i]
        if a.ref!=ref:
            r.update(verdict='id_mismatch')
            continue
        nxt=next((x for x in pts[i+1:i+12] if x.fid>fid),None)
        if nxt:
            r.update(next_id=nxt.fid,next_ref=nxt.ref,next_ms=round(nxt.ms-a.ms,3))
        hits=[e for e in events if e['key']=='R' and 0<=a.ms-e['ms']<320]
        if len(hits)!=1:
            r.update(verdict='missing_or_ambiguous_action')
            continue
        e=hits[0]
        r.update(key_ms=e['ms'],observed=e['delta'],pre=e['before'],final=e['final'],
                 last_ms=round(a.ms-e['ms'],3),verdict=('agree' if e['delta']==delta else
                 'different') if e['status']=='ok' else 'inconclusive')
    return matched

def main():
    root=ROOT/'experiments'
    out=root/dt.datetime.now().strftime('F06-audit-%Y%m%d-%H%M%S-%f')
    out.mkdir()
    events=[];matched=[];reported=[];pauses=[];sessions=[]
    for d in sorted(root.iterdir()):
        if not d.name.startswith(('baseline-','F01-F02-')) or not (d/'replicator.log').is_file():continue
        text=(d/'replicator.log').read_text(encoding='utf-8-sig',errors='replace')
        pulses=[tuple(map(int,m)) for m in SETTLED.findall(text)]
        if not pulses:continue
        pp=[tuple(map(int,m)) for m in PAUSED.findall(text)]
        reported.extend(m[2] for m in pulses)
        pauses.extend(m[2] for m in pp)
        info=dict(session=d.name,reported=len(pulses),pauses=len(pp),actions=None)
        sessions.append(info)
        if not (d/'raw_snapshots.jsonl').exists():continue
        pts=load(d)
        logs=list(candidates(pts))
        if len(logs)!=1:
            info['warning']='No unique overlapping AFA log'
            continue
        log,acts=logs[0]
        info.update(actions=len(acts),source=log.name)
        rows=analyze(pts,acts)
        events.extend(dict(session=d.name,**e) for e in rows)
        matched.extend(dict(session=d.name,**r) for r in match(pts,rows,pulses))
    result=summarize(events)
    result.update(sessions=sessions,reported_pulses=dict(Counter(reported)),
                  reported_pause_advance=dict(Counter(pauses)),
                  matched=dict(Counter(x['verdict'] for x in matched)))
    # Replay only the pause margin. Assumes stationary delay, ignores action cost.
    result['margin_simulation']={str(m):dict(overshoot=sum(d>m for d in pauses),
       remaining=dist([m-d for d in pauses if d<=m]),total=sum(max(0,m-d) for d in pauses))
       for m in (2,3,4,5,8)}
    save_json(out/'summary.json',result)
    save_csv(out/'actions.csv',events)
    save_csv(out/'settle_check.csv',matched)
    print(out)
    print(json.dumps(result))
if __name__=='__main__': main()
