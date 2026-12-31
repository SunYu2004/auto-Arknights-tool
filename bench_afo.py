"""Local, paired-socket rehearsal only. No connections to the real tools.
Two WS channels model a pushed feed. One synthetic peer also requests snapshots.
The Python peer and relay are not the upstream Rust implementations.
"""
import json
import socket
import select
import threading
import time
import tempfile
import csv
from pathlib import Path
import observer as app
from test_offline import sample
import capture
import cv2


def pair():
    a, b = socket.socketpair()
    x,y = app.websocket.WebSocket(), app.websocket.WebSocket()
    x.sock,y.sock = a,b
    a.settimeout(.4)
    b.settimeout(.4)
    return x,y


def run(profile, duration, imgs):
    # Second channel uses the actual AFO read and persistence path.
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        primary, upstream = pair()
        afo, relay = pair()
        monitor = app.Monitor(folder, capture.Camera() if profile=="capture" else None, folder/"none")
        monitor.armed = True
        failures, stamps, threads = [], [], []
        done = threading.Event()
        def polling():
            last = -1
            while not done.is_set():
                primary.send('{"type":"getSnapshot"}')
                try:
                    data = primary.recv()
                    if not data:
                        return
                    fid = json.loads(data)["frameId"]
                    if fid > last:
                        last = fid
                        stamps.append(time.perf_counter())
                except app.websocket.WebSocketTimeoutException:
                    continue
        def listen():
            try:
                monitor.read(afo)
            except ConnectionError:
                pass
        def guarded(fn):
            try:
                fn()
            except Exception as exc:
                failures.append(str(exc))
        for fn in ([polling] if profile=="baseline" else [polling,listen]):
            t=threading.Thread(target=guarded,args=(fn,),daemon=True)
            threads.append(t)
            t.start()
        start=time.perf_counter()
        sent=offers=polls=0
        packet=""
        # Service new frames and queued polling independently. No upstream code is run.
        while time.perf_counter()-start < duration and not failures:
            elapsed=time.perf_counter()-start
            if elapsed>=sent/55:
                ref=0 if not sent else min(3980,round(3630+30*elapsed))
                packet=json.dumps(sample(sent,ref,ok=ref<3980))
                upstream.send(packet)
                if profile!="baseline":
                    relay.send(packet)
                sent+=1
            if profile=="capture" and monitor.session and elapsed>=offers/60:
                monitor.session.img.offer(time.perf_counter_ns(),offers,imgs[offers%len(imgs)])
                offers+=1
            if select.select([upstream.sock],[],[],0)[0]:
                upstream.recv()
                upstream.send(packet)
                polls+=1
            time.sleep(.002)
        done.set()
        upstream.send_close()
        if profile!="baseline":
            relay.send_close()
        for t in threads:
            t.join(2)
            assert not t.is_alive()
        for endpoint in (afo,relay,primary,upstream):
            endpoint.sock and endpoint.sock.close()
        assert not failures,failures
        m=dict(profile=profile,seconds=duration,sent=sent,polls=polls,
               primary=len(stamps),max_gap_ms=round(1000*max(b-a for a,b in zip(stamps,stamps[1:])),2))
        if profile!="baseline":
            ses=monitor.session
            ses.meta["mode"]="synthetic"
            monitor.finish("offline")
            monitor.jobs.put(None)
            monitor.process()
            assert not monitor.error,monitor.error
            m.update(afo=monitor.received)
            if ses.img:
                with (ses.path/"images.csv").open(encoding="utf8") as f:
                    times=sorted(int(row["rx_ns"]) for row in csv.DictReader(f))
                focus=[t for t in times if abs(t-ses.img.trigger_ns)<1_000_000_000]
                assert len(focus)>80
                m.update(offers=offers,skipped=ses.img.skipped,encoded=ses.img.encoded,
                         saved=ses.img.saved,dropped=ses.img.dropped,peak=ses.img.peak,
                         io_peak=ses.img.peak_disk,trigger_gap_ms=round(max(b-a for a,b in zip(focus,focus[1:]))/1e6,2))
        print(json.dumps(m),flush=True)


if __name__=="__main__":
    root=next((app.ROOT/"experiments").glob("*114631-946967"))
    imgs=[cv2.imread(str(p)) for p in sorted((root/"screenshots").glob("*.png"))[325:385]]
    for mode, seconds in [("baseline",6),("stream",6),("capture",24)]:
        run(mode,seconds,imgs)
