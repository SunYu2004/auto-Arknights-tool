"""F01 real ruler, non-battle only. No commands except getSnapshot."""
from pathlib import Path
import sys, json, time, threading, collections, argparse, datetime as dt
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/'vendor'))
import websocket
URL='ws://127.0.0.1:2606/'
QUERY='{"type":"getSnapshot"}'
clock=time.perf_counter
PLAN=[('passive',120,0,False),('slow',180,.016,False),
      ('fast',900,.002,False),('guard',540,.002,True),('drill',60,.002,True)]

def stage(t,scale):
    for name,length,interval,guard in PLAN:
        if t<length*scale:
            return name,interval,guard,t
        t-=length*scale
    return 'end',0,False,0

def parse(msg):
    obj=json.loads(msg)
    reply=obj.get('type')=='snapshot'
    s=obj['payload'] if reply else obj
    ambiguous=s.get('battleState')=='adjusting_operator_facing' and s.get('isRunning') is False
    if not ambiguous and s.get('battleState')!='not_in_battle':
        raise ValueError('stop: battleState='+str(s.get('battleState')))
    if s.get('apiVersion')!=2 or s.get('appVersion')!='v2.3.2':
        raise ValueError('unrecognized ruler')
    fid,cap=s.get('frameId'),s.get('captureTimestampNs')
    if type(fid)!=int or type(cap)!=int:
        raise ValueError('missing ID or capture timestamp')
    return int(reply),fid,cap,ambiguous

def stamp():
    return dt.datetime.now().astimezone().isoformat(timespec='milliseconds')

def run(scale):
    folder=ROOT/'experiments'/dt.datetime.now().strftime('live-%Y%m%d-%H%M%S-%f')
    folder.mkdir()
    print(folder,flush=True)
    (folder/'source.txt').write_text(Path(__file__).read_text(encoding='utf-8-sig'),encoding='utf8')
    stop=threading.Event()
    lock=threading.Lock()
    start=clock()
    errors=[]
    ids={}
    holds=set()
    def event(side,kind,**info):
        with lock:
            item=dict(wall=stamp(),t=round(clock()-start,5),side=side,event=kind,ids=ids.copy(),**info)
            with (folder/'events.jsonl').open('a',encoding='utf8') as f:
                print(json.dumps(item,ensure_ascii=False),file=f)
            if kind not in ('phase','gap'):
                print(side,kind,round(clock()-start,3),flush=True)
    def worker(side):
        ws=None
        main=side=='main'
        epoch=0
        high=-1
        cap0=-1
        sent=backlog=0
        rx=fresh=last_send=last_flush=start
        pending=warned=expired=drilled=sim=False
        confirmed=0
        mode=''
        since=None
        clear=0
        try:
            with (folder/(side+'.csv')).open('x',encoding='ascii',buffering=65536) as f:
                print('us,phase,epoch,reply,id,cap_ns,queries,outstanding,masked',file=f)
                while not stop.is_set():
                    t=clock()
                    name,interval,guard,offset=stage(t-start,scale)
                    if name=='end':
                        break
                    if name!=mode:
                        mode=name
                        event(side,'phase',phase=name)
                    if t-last_flush>=1:
                        f.flush()
                        last_flush=t
                    if not main:
                        interval=0
                    if main and not holds and name=='drill' and not drilled and offset>=min(10,20*scale):
                        drilled=sim=True
                        event(side,'mask_begin')
                    if high>=0 and t-fresh>=.2 and not warned:
                        warned=True
                        event(side,'gap',phase=mode,ms=round((t-fresh)*1000,2),
                              rx_ms=round((t-rx)*1000,2),outstanding=backlog,masked=sim)
                    if high>=0 and t-fresh>=2 and not expired:
                        expired=True
                        event(side,'timeout',phase=mode,rx_ms=round((t-rx)*1000,2),masked=sim)
                    if t-fresh>8:
                        raise RuntimeError('8s without updates')
                    if (main and guard and high>=0 and t-fresh>=.4 and not pending
                        and (sim or ids.get('witness',-1)>high)):
                        event(side,'replace',phase=mode,ms=round((t-fresh)*1000,2),masked=sim)
                        pending=True
                        recovered_from=fresh
                        confirmed=0
                        sim=False
                        if ws:
                            ws.shutdown()
                            ws=None
                    if ws is None:
                        epoch+=1
                        if epoch>6:
                            raise RuntimeError('reconnect limit')
                        ws=websocket.create_connection(URL,timeout=1.5,http_no_proxy=['127.0.0.1'],
                                                       skip_utf8_validation=True)
                        backlog=0
                        ready=False
                        event(side,'connected',epoch=epoch)
                    try:
                        ws.settimeout(.002 if interval else .05)
                        if ready and not holds and interval and t-last_send>=interval and backlog<24:
                            ws.send(QUERY)
                            sent+=1
                            backlog+=1
                            last_send=t
                        try:
                            msg=ws.recv()
                        except websocket.WebSocketTimeoutException:
                            continue
                        if not msg:
                            raise ConnectionError('closed')
                    except (OSError,websocket.WebSocketException) as exc:
                        event(side,'disconnect',reason=repr(exc))
                        ws.shutdown()
                        ws=None
                        stop.wait(.8)
                        continue
                    rx=clock()
                    reply,fid,cap,ambiguous=parse(msg)
                    if ambiguous:
                        holds.add(side)
                        clear=0
                        if since is None:
                            since=rx
                            event(side,'suspend_queries',phase=mode)
                        elif rx-since>=1:
                            raise ValueError('persistent ambiguous UI')
                    elif since is not None:
                        clear+=1
                        if clear>=10:
                            since=None
                            holds.discard(side)
                            event(side,'clear',phase=mode)
                    ready=True
                    if reply:
                        backlog=max(0,backlog-1)
                    f.write(f'{int((rx-start)*1e6)},{mode},{epoch},{reply},{fid},{cap},{sent},{backlog},{int(sim)}\n')
                    if sim:
                        continue
                    if fid<high or cap<cap0:
                        raise ValueError('frameId or timestamp regressed')
                    if fid==high:
                        continue
                    if cap<=cap0:
                        raise ValueError('capture time did not increase')
                    if warned or (rx-fresh>=.2 and high>=0):
                        event(side,'fresh_again',phase=mode,ms=round((rx-fresh)*1000,2),epoch=epoch)
                    high,cap0,fresh=fid,cap,rx
                    ids[side]=fid
                    warned=expired=False
                    if pending:
                        confirmed+=1
                        if confirmed>=3:
                            event(side,'validated',phase=mode,ms=round((rx-recovered_from)*1000,2),epoch=epoch)
                            pending=False
        except Exception as exc:
            errors.append(repr(exc))
            event(side,'error',reason=repr(exc))
            stop.set()
        finally:
            if ws:
                ws.shutdown()
            event(side,'closed',sent=sent,epoch=epoch,tail_ms=round(1000*(clock()-fresh),2))
    event('all','start',scale=scale,plan=PLAN)
    threads=[threading.Thread(target=worker,args=(s,)) for s in ('witness','main')]
    try:
        for th in threads:
            th.start()
        while clock()-start<1800*scale and not stop.wait(.15):
            if (folder/'STOP').exists():
                event('all','manual_stop')
                break
    finally:
        stop.set()
        for th in threads:
            th.join(4)
        event('all','end',errors=errors)
    if errors:
        raise SystemExit(1)

if __name__=='__main__':
    ap=argparse.ArgumentParser()
    ap.add_argument('--short',action='store_true',help='45-second preflight')
    run(.025 if ap.parse_args().short else 1)
