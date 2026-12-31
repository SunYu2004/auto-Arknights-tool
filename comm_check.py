"""Check one experiment folder. Exit nonzero for missing runs or unexpected behavior."""
from pathlib import Path
import argparse, json

def check(rows):
    seen=set()
    failures=[]
    for r in rows:
        mode=r['mode']
        f=r['fault']
        fix=r['repair']
        key=mode,f,fix
        def require(ok,note):
            if not ok:
                failures.append((key,note))
        require(key not in seen,'duplicate run')
        seen.add(key)
        require(not r['errors'],'worker errors')
        a=r['clients']['main']
        b=r['clients'].get('witness')
        require((b is not None)==(mode=='dual'),'monitor missing/unexpected')
        require(a['fresh']>0,'no new frames')
        rate=a.get('queries',0)/r['seconds']
        require((rate==0)==(mode=='passive'),'unexpected poll mode')
        if mode=='burst':
            require(475<=rate<=505,'burst rate outside tolerance')
        def labels(c):
            return [e[1] for e in c['events']]
        events=labels(a)
        expected_timeout=(f in ['silent','duplicate'] and not fix or f in ['global','publish'])
        require(events.count('timeout')==int(expected_timeout),'unexpected timeout count')
        require(events.count('replace')==int(fix and f!='invalid'),'unexpected replacements')
        require(events.count('validated')==int(fix and f!='invalid'),'unexpected validation count')
        if 'validated' in events:
            require(events.index('validated')>events.index('replace'),'validation order')
        if f=='invalid':
            require('no_usable' in events and a['invalid']>0,'missed invalid frames')
        if f=='publish':
            require(a.get('unpublished',0)>0,'publish fault missing')
        if b:
            require(b.get('queries',0)==0,'monitor sent query')
            require(('timeout' in labels(b))==(f=='global'),'witness timeout mismatch')
        if f=='none':
            for c in r['clients'].values():
                require(max(c['max_new_ms'],c['ending_gap_ms'])<2000,'2s gap')
                require(not c.get('rollback',0),'regressed frame id')
        print(mode,f,fix,round(rate,1),a['fresh'],a['max_msg_ms'],a['max_new_ms'],events,
              b['max_new_ms'] if b else '-')
    if any(f!='none' for m,f,r in seen):
        expected={('dual',f,r) for f in ['silent','duplicate','global','publish','invalid'] for r in (False,True)}
    elif any(m=='burst' for m,f,r in seen):
        expected={('burst','none',False)}
    else:
        expected={(m,'none',False) for m in ('dual','poll','passive')}
    if seen!=expected:
        failures.append(('suite','incomplete or mixed suites'))
    return failures

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('folder',type=Path)
    args=parser.parse_args()
    with (args.folder/'runs.jsonl').open(encoding='utf8') as f:
        errors=check([json.loads(line) for line in f])
    if errors:
        raise SystemExit(str(errors))
    print('PASS')

