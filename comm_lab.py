"""Offline WS data frames on private loopback socket pairs. Never contacts port 2606."""
import argparse, bisect, collections, json, math, select, socket, sys, threading, time
from pathlib import Path
from datetime import datetime
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT/'vendor'))
import websocket
now = time.perf_counter
QUERY = '{"type":"getSnapshot"}'

def trace():
    rows = []
    path = next((ROOT/'experiments').glob('*114631-946967/raw_snapshots.jsonl'))
    for line in path.read_text(encoding='utf8').splitlines():
        r = json.loads(line)
        if r['kind'] != 'live':
            continue
        s = r['snapshot']
        if s['battleState']=='1x_running' and 1006 <= s['totalElapsedFrames'] <= 2700:
            if not rows or s['frameId'] > rows[-1][1]['frameId']:
                rows.append((r['rx_ns'], s))
    ticks = [(t-rows[0][0])/1e9 for t,s in rows]
    assert ticks==sorted(ticks) and len(rows)>2000
    return ticks, [s for t,s in rows]

def pair():
    x,y = socket.socketpair()
    client,server = websocket.WebSocket(skip_utf8_validation=True),websocket.WebSocket(skip_utf8_validation=True)
    client.sock,server.sock=x,y
    x.settimeout(.002)
    y.settimeout(.05)
    return client,server

def send(ws, data):
    frame = websocket.ABNF.create_frame(data, 1)
    frame.mask_value = 0
    ws.send_frame(frame)

def percentile(a,p):
    return round(1000*sorted(a)[max(0,math.ceil(p*len(a))-1)],3) if a else None

def trusted(s):
    # Running segment only. Reject stale or unavailable cost data.
    return (s.get("isRunning") is True and s.get("cursorBlocked") is False
            and type(s.get("currentFrame")) is int and 0 <= s["currentFrame"] < 30
            and type(s.get("totalElapsedFrames")) is int
            and s.get("battleState") == "1x_running")

class Recovery:
    """Only a diagnostic. No input, replay or authorization of gameplay actions."""
    def __init__(self, last):
        self.ref = last["totalElapsedFrames"]
        self.cap = last["captureTimestampNs"]
        self.fid = last["frameId"]
        self.good = 0
        self.blocked = False

    def observe(self,s):
        if self.blocked:
            return False
        if not trusted(s) or s["frameId"] < self.fid or s["totalElapsedFrames"] < self.ref:
            self.blocked = True
            return False
        if s["frameId"] == self.fid:
            return False
        if s["captureTimestampNs"] <= self.cap:
            self.blocked = True
            return False
        self.fid, self.cap, self.ref = s["frameId"], s["captureTimestampNs"], s["totalElapsedFrames"]
        self.good += 1
        return self.good >= 3

def run(source, duration, mode, fault='none', repair=False, onset=1.0):
    ticks, rows = source
    period = ticks[-1]+.018
    span = rows[-1]['frameId'] - rows[0]['frameId']+1
    lock, stop = threading.Lock(), threading.Event()
    peers, results, errors = {}, {}, []
    def attach(name):
        c,s = pair()
        with lock:
            prev = peers.get(name)
            peers[name] = s
        if prev:
            prev.sock.close()
        return c
    names = ['main'] + (['witness'] if mode=='dual' else [])
    clients = {k:attach(k) for k in names}
    start = now()
    def reader(name,c):
        active = name=='main' and mode!='passive'
        counts = collections.Counter()
        gate = previous = None
        last_usable = start
        valid_stale = False
        events, gaps, packets = [],[],[]
        last = rx = start
        high, poll, stale, pending = -1, -1., False, False
        def event(code,t):
            events.append([round(t-start,4),code,high,round((t-last)*1000,2),round((t-rx)*1000,2)])
        try:
            while not stop.is_set():
                t=now()
                if t-last>=2 and not stale:
                    stale=True
                    event('timeout',t)
                if t-last_usable>=2 and not valid_stale:
                    valid_stale=True
                    event('no_usable',t)
                if repair and active and t-last>=.4 and not pending and previous is not None:
                    gate=Recovery(previous)
                    event('replace',t)
                    pending=True
                    old=c
                    c=attach(name)
                    old.sock.close()
                    poll=-1.
                if mode=='burst' and active:
                    # Catch up to 500 requests/s, bounded to avoid a runaway backlog.
                    due=min(16,1+int((t-start)*500)-counts['queries'])
                    for _ in range(due):
                        c.send(QUERY)
                        counts['queries']+=1
                elif active and t-poll>=.002:
                    poll=t
                    c.send(QUERY)
                    counts['queries']+=1
                try:
                    msg=c.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                t=now()
                packets.append(t-rx)
                rx=t
                obj=json.loads(msg)
                reply=obj.get('type')=='snapshot'
                counts['reply' if reply else 'push']+=1
                s=obj['payload'] if reply else obj
                fid=s['frameId']
                if fault=='publish' and name=='main' and onset<=t-start<onset+2.65:
                    counts['unpublished']+=1
                    continue
                if gate is not None and gate.observe(s):
                    event('validated',t)
                    gate=None
                if fid<=high:
                    counts['duplicate' if fid==high else 'rollback']+=1
                    continue
                if t-last>=2 and not stale:
                    event('timeout',t)
                if pending or t-last>=.2:
                    event('new_id',t)
                if high>=0:
                    counts['skipped_ids']+=fid-high-1
                if trusted(s):
                    last_usable=t
                    previous=s
                    valid_stale=False
                else:
                    counts['invalid']+=1
                gaps.append(t-last)
                last,high,stale,pending=t,fid,False,False
        except Exception as e:
            errors.append([name,repr(e)])
            stop.set()
        finally:
            c.sock.close()
            results[name]=dict(counts, fresh=len(gaps),max_msg_ms=percentile(packets,1),
                p99_new_ms=percentile(gaps,.99),max_new_ms=percentile(gaps,1),
                ending_gap_ms=round((now()-last)*1000,2),events=events)
    workers=[threading.Thread(target=reader,args=(k,c)) for k,c in clients.items()]
    for w in workers:
        w.start()
    initial=peers['main']
    pushed={}
    loops=[]
    last=start
    cpu=time.process_time()
    try:
        while not stop.is_set() and now()-start<duration:
            t=now()
            loops.append(t-last)
            last=t
            dt=t-start
            cycle, phase=divmod(dt,period)
            ix=bisect.bisect_right(ticks,phase)-1
            snap=rows[ix].copy()
            snap['frameId']+=int(cycle)*span
            snap['totalElapsedFrames']+=int(cycle)*1695
            snap['captureTimestampNs']+=round(cycle*period*1e9)
            with lock:
                links=list(peers.items())
            for name,s in links:
                affected=onset<=dt<onset+2.65 and (fault=='global' or s is initial)
                silent=affected and fault=='silent'
                frozen=affected and fault in ('duplicate','global')
                current=pushed.get(name) if frozen else snap
                if fault=='invalid' and onset<=dt<onset+2.65:
                    current=dict(snap, currentFrame=None, isRunning=False)
                try:
                    while select.select([s.sock],[],[],0)[0]:
                        if s.recv()!=QUERY:
                            raise ValueError('unexpected request')
                        if not silent:
                            send(s,json.dumps(dict(type='snapshot',payload=current)))
                    if not silent and current!=pushed.get(name):
                        send(s,json.dumps(current))
                        pushed[name]=current
                except (OSError,websocket.WebSocketException,ValueError):
                    with lock:
                        if s is peers[name] and not stop.is_set():
                            raise
            stop.wait(.008)
    finally:
        stop.set()
        for w in workers:
            w.join(2)
            if w.is_alive():
                errors.append('join timeout')
        for s in peers.values():
            s.sock.close()
    return dict(mode=mode, fault=fault, repair=repair, seconds=round(now()-start,3),
                cpu_s=round(time.process_time()-cpu,3),loop_p99_ms=percentile(loops,.99),
                loop_max_ms=percentile(loops,1),clients=results,errors=errors)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--seconds',type=float,default=120)
    ap.add_argument('--suite',choices=['load','fault','burst'],default='load')
    args=ap.parse_args()
    if not 1<=args.seconds<=3600:
        ap.error('seconds must be 1..3600')
    out=ROOT/'experiments'/datetime.now().strftime('comm-%Y%m%d-%H%M%S-%f')
    out.mkdir()
    print(out,flush=True)
    source=trace()
    jobs=([(args.seconds,m) for m in ('poll','dual','passive')] if args.suite=='load'
          else [(4.3,'dual',f,r) for f in ('silent','duplicate','global','publish','invalid') for r in (False,True)])
    if args.suite=='burst':
        jobs=[(args.seconds,'burst')]
    (out/'version.py.txt').write_text(Path(__file__).read_text(encoding='utf-8-sig'),encoding='utf8')
    with (out/'runs.jsonl').open('x',encoding='utf8') as stream:
        for job in jobs:
            row=run(source,*job)
            print(json.dumps(row),file=stream,flush=True)
            print(row,flush=True)
            if row['errors']:
                raise RuntimeError(row['errors'])
if __name__=='__main__':
    main()
