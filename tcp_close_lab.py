"""Local-only TCP half-close controls. Does not access other sockets."""
import socket as so, subprocess, time, json, datetime, pathlib
def states(a,b):
    rows=subprocess.check_output(['netstat','-ano','-p','tcp'],creationflags=subprocess.CREATE_NO_WINDOW).decode('ascii','ignore')
    m={}
    for line in rows.splitlines():
        cols=line.split()
        if len(cols)!=5: continue
        if cols[1:3]==[a,b]: m['sender']=cols[3]
        if cols[1:3]==[b,a]: m['receiver']=cols[3]
    return m

def run(fill):
    with so.socket() as ls,so.socket() as c:
        ls.bind(('127.0.0.1',0))
        ls.listen(1)
        c.setsockopt(so.SOL_SOCKET,so.SO_RCVBUF,8192)
        c.settimeout(3)
        c.connect(ls.getsockname())
        s,_=ls.accept()
        a,b=['127.0.0.1:%d'%v.getsockname()[1] for v in (s,c)]
        n=0
        with s:
            s.setsockopt(so.SOL_SOCKET,so.SO_SNDBUF,65536)
            s.setblocking(False)
            while fill and n<1024*1024:
                try: n+=s.send(bytes(4096))
                except BlockingIOError: break
            s.shutdown(so.SHUT_WR)
        start=time.perf_counter()
        rows=[]
        for t in [.3,1.5,4]:
            time.sleep(max(0,t+start-time.perf_counter()))
            rows.append([round(time.perf_counter()-start,2),states(a,b)])
        read=0
        while True:
            data=c.recv(65536)
            if not data:break
            read+=len(data)
        time.sleep(.25)
        return dict(port=a,peer=b,queued=n,read=read,before=rows,after=states(a,b))
if __name__=='__main__':
    out=pathlib.Path(__file__).parent/'experiments'/datetime.datetime.now().strftime('tcp-%Y%m%d-%H%M%S')
    out.mkdir()
    print(out,flush=True)
    with (out/'pairs.jsonl').open('x') as f:
        for fill in [False,True,True]:
            row=run(fill)
            print(json.dumps(row),file=f,flush=True)
            print(row,flush=True)
