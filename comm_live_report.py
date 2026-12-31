"""Read live test CSVs without altering the running experiment."""
import csv, json, sys, math, collections
from pathlib import Path
def analyze(path):
    folder=Path(path)
    def records(name):
        with (folder/name).open(encoding='ascii') as f:
            for line in f:
                if line.endswith('\n'):
                    yield line
    ev=[json.loads(x) for x in (folder/'events.jsonl').read_text(encoding='utf8').splitlines() if x.endswith('}')]
    stats={}
    for side in ['main','witness']:
        phases={}
        high=0
        fresh=rx=q=0
        for row in csv.DictReader(records(side+'.csv')):
            phase=row['phase']
            t=int(row['us'])
            fid=int(row['id'])
            queries=int(row['queries'])
            p=phases.setdefault(phase,dict(begin=t,fresh=0,push=0,reply=0,duplicates=0,
                     regress=0,masked=0,queries=0,peak=0,rxmax=0,gaps=[],timeouts=0,first=fid))
            p['end']=t
            p['last']=fid
            p['queries']+=queries-q
            q=queries
            p['peak']=max(p['peak'],int(row['outstanding']))
            p['reply' if int(row['reply']) else 'push']+=1
            if rx:p['rxmax']=max(p['rxmax'],t-rx)
            rx=t
            if int(row['masked']):
                p['masked']+=1
                continue
            if fid<=high:
                p['duplicates' if fid==high else 'regress']+=1
                continue
            if fresh:
                gap=t-fresh
                p['gaps'].append(gap)
                p['timeouts']+=int(gap>=2000000)
            fresh=t
            high=fid
            p['fresh']+=1
        for phase,p in phases.items():
            gaps=sorted(p.pop('gaps'))
            p['seconds']=round((p.pop('end')-p.pop('begin'))/1e6,3)
            p['rxmax_ms']=p.pop('rxmax')/1e3
            if gaps:
                p['p99_ms']=gaps[math.ceil(.99*len(gaps))-1]/1e3
                p['max_ms']=gaps[-1]/1e3
        stats[side]=phases
    full=bool(ev and ev[-1]['event']=='end' and ev[0]['scale']==1 and ev[-1]['t']>=1799.9 and
              not any(e['event'] in ('manual_stop','error') for e in ev))
    return {'complete':full,'stats':stats,'events':[x for x in ev if x['event'] not in ('start','phase')]}
if __name__=='__main__':
    data=analyze(sys.argv[1])
    if '--save' in sys.argv:
        (Path(sys.argv[1])/'analysis.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf8')
    for side,rows in data['stats'].items():
        for phase,stats in rows.items():
            print(side,phase,stats)
    print('full_run',data['complete'])
    for e in data['events'][-12:]:
        print(e['side'],e['t'],e['event'],e.get('ms',''),e.get('reason',''))
