"""Offline tests only. Never open the real ruler, game or replicator."""
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
import observer as app
from engine import Tracker, Clocks, compare, replay, summarize, NS
import capture
import numpy as np
import cv2


def sample(fid, frame, state="1x_running", ok=True, cap=None):
    return dict(apiVersion=2, appVersion="synthetic", frameId=fid,
                captureTimestampNs=round(fid*NS/60) if cap is None else cap,
                totalElapsedFrames=frame, battleState=state,
                isRunning=ok, currentFrame=frame%30 if ok else None,
                rawPixelWidth=round(frame%30*5.4) if ok else None,
                sampleIndex=fid, droppedSincePrevious=0, cursorBlocked=False,
                timingDebug={"advancedFrames": fid%2, "matchErrorPx": 0} if ok else None)


def simulate(root, with_images=False):
    ses = app.Session(root, None, root/"NO_LOG")
    ses.meta["mode"] = "synthetic"
    if with_images:
        ses.meta.update(camera=True,profile="capture")
        ses.img = capture.Evidence(ses.path)
    for i in range(10400):
        f = i//2
        s = sample(i, min(3980,f), ok=f<=3980)
        rx = s["captureTimestampNs"]+2_000_000_000+(i%7)*150_000
        ses.feed(rx, "live", s)
        if with_images and 3780 <= f <= 4120 and i%5==0:
            img = np.full((568,420,3), (55,37,20), np.uint8)
            cv2.putText(img, "SIMULATION", (18,70), 0, 1, (220,230,240), 2)
            cv2.putText(img, f"F{f}", (18,220), 0, 1, (220,230,240), 2)
            cv2.putText(img, str(min(99,98+int(f>=3961))), (270,455), 0, 2, (255,255,255), 3)
            cv2.rectangle(img,(150,500),(150+int(f%30*8 if f<3961 else 240),507),(245,245,245),-1)
            ses.img.offer(rx, i*10, img, offline=True)
    ses.finish("仅供测试，两套模拟信号，非实机结果")
    return ses.path


class AnalysisTests(unittest.TestCase):
    def test_boundaries_precision(self):
        with tempfile.TemporaryDirectory() as d:
            p = simulate(Path(d))
            t, stats = replay(p)
            self.assertTrue(7962 <= t.fault <= 7975)
            self.assertEqual(t.last_ref,3980)
            self.assertEqual(t.last_id,10399)
            self.assertAlmostEqual(t.clock.values[2],5199.5, places=4)
            core = [s for s in stats if s["span"]==943]
            self.assertEqual(len(core),3)
            self.assertGreater(core[0]["n"],60)
            self.assertAlmostEqual(core[2]["maximum"],0)
            self.assertGreater(core[0]["maximum"],0)
            self.assertIn("1100,2043,943", (p/"clock_comparison.csv").read_text(encoding="utf8"))
            html = (p/"report.html").read_text(encoding="utf8")
            self.assertIn("估算首次跨过 F4923", html)
            self.assertIn("离线模拟数据", html)
            self.assertIn("2810,3753,943", (p/"clock_comparison.csv").read_text(encoding="utf8"))

    def test_integrator_switches(self):
        c = Clocks()
        for i, state in enumerate(["1x_running", "1x_paused", "1x_paused",
                                   "2x_running", "0.2x_running", "0.2x_running"]):
            c.tick(i*100000000, i*100000000,state,i)
        self.assertAlmostEqual(c.values[0],9.6)
        self.assertAlmostEqual(c.values[2],8.4)
        self.assertEqual(c.paused,100000000)
        self.assertEqual(c.switches,3)

    def test_gap_not_scored(self):
        t = Tracker()
        rows = []
        for i in range(301):
            if 60<i<90:
                continue
            rows.append(t.add(round(i*NS/60), sample(i, i//2)))
        self.assertEqual(t.clock.gaps,1)
        self.assertEqual(t.clock.missing,29)
        self.assertEqual(list(compare(rows))[0]["group"],"不确定")

    def test_unknown_duplicate_reset(self):
        t = Tracker()
        t.add(0,sample(0,0))
        self.assertIsNone(t.add(1,sample(0,0)))
        t.add(100,sample(1,0,"deploying_operator"))
        t.add(200,sample(2,1))
        self.assertEqual(t.clock.bad,2)
        self.assertEqual(t.clock.values[0],0.)
        with self.assertRaises(ValueError):
            t.add(300,sample(3,0))

    def test_static_and_cursor(self):
        for blocked in (True,False):
            t = Tracker()
            for i in range(40):
                s = sample(i,3961,ok=not blocked)
                s["cursorBlocked"] = blocked
                t.add(s["captureTimestampNs"], s)
            self.assertEqual(t.fault is None, blocked)

    def test_history_and_rearm(self):
        with tempfile.TemporaryDirectory() as d:
            m = app.Monitor(Path(d),log=Path(d)/"no")
            m.armed=True
            m.incoming(1, "live", sample(1,0,"1x_paused"))
            m.incoming(2, "history", {"actualFrameId":0, "fellBack":True})
            m.incoming(3, "live", sample(2,1))
            self.assertEqual(m.session.tracker.last_id,2)
            first = m.session.path
            m.incoming(4, "live", sample(3,0,"battle_begin",False))
            m.incoming(5, "live", sample(4,0,"1x_paused"))
            self.assertNotEqual(first,m.session.path)
            m.finish("stop")
            m.jobs.put(None)
            m.process()
            self.assertFalse(m.error)
            self.assertEqual(len(list(Path(d).glob("*/report.html"))),2)

    def test_percentile(self):
        windows = [dict(group="a",span=943,A=v,B=v,C=v) for v in range(-19,1)]
        stats = list(summarize(windows))
        self.assertEqual(stats[0]["p95"],18)
        self.assertEqual(stats[0]["maximum"],19)


class CameraTests(unittest.TestCase):
    def test_accelerated_gallery(self):
        with tempfile.TemporaryDirectory() as d:
            folder = simulate(Path(d), True)
            meta = json.loads((folder/"metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["dropped"],0)
            self.assertEqual(meta["saved"],137)
            html = (folder/"report.html").read_text(encoding="utf-8")
            self.assertTrue("标记首次 99" in html)
            self.assertNotIn("STARTINDEX",html)
            self.assertIn("screenshots/",html)

    def test_client_crop(self):
        image = np.zeros((1120,1936,4),np.uint8)
        image[30,1508,0]=57
        out = capture.patches(image,(8,30,1936,1120))
        self.assertEqual(out.shape,(568,420,3))
        self.assertEqual(out[0,0,0],57)
        with self.assertRaises(ValueError):
            capture.patches(image,(0,0,1920,1080))

    def test_ring_and_close(self):
        with tempfile.TemporaryDirectory() as d:
            e=capture.Evidence(Path(d))
            e.ref=3750
            img=np.full((48,120,3),43,np.uint8)
            for i in range(40):
                e.offer(i*100_000_000,i,img)
            e.trigger(4*NS)
            e.close()
            self.assertEqual(e.saved,40,e.error)
            self.assertEqual(len(list(e.root.glob("*.png"))),40)
            self.assertFalse(e.dropped)


class DiagnosisTests(unittest.TestCase):
    def test_sparse_before_boundary(self):
        with tempfile.TemporaryDirectory() as d:
            e=capture.Evidence(Path(d))
            e.ref=2234
            img=np.full((568,420,3),55,np.uint8)
            for i in range(720):
                e.offer(2*NS+round(i*NS/60),i,img,offline=True)
            e.close()
            self.assertEqual((e.saved,e.encoded,e.skipped,e.dropped),(24,24,696,0))

    def test_archived_timeout(self):
        import diagnostics as diag
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            log=path/"original.log"
            line="等待帧超时诊断 frame_id=Some(10) isRunning=true elapsed=1210"
            log.write_text(line,encoding="utf8")
            p=diag.archive(log,path)
            self.assertEqual(diag.read_log(p),line)
            self.assertEqual(log.read_text(encoding="utf8"),line)
            rows=[dict(frame_id=10+i,ref=1210+i//2,rx_ns=i*20_000_000,ok=1) for i in range(125)]
            result=diag.align(line,rows)[0]
            self.assertEqual((result["new_2s"], result["end_ref"],result["max_interval_ms"]),(100,1260,20.0))
            self.assertFalse(diag.align(line,rows[1:])[0]["matched"])

    def test_silent_even_when_idle(self):
        # An idle feed previously caused an explicit snapshot request.
        with tempfile.TemporaryDirectory() as d:
            m=app.Monitor(Path(d),log=Path(d)/"none")
            class Fake:
                def recv(self):
                    m.stop.set()
                    raise app.websocket.WebSocketTimeoutException()
            m.read(Fake())
            self.assertIsNone(m.session)


class SocketTests(unittest.TestCase):
    def test_mock_websocket(self):
        # Pair two WebSocket codecs over local, already-connected sockets.
        # No request goes to port 2606, no game window is inspected.
        a,b=socket.socketpair()
        client,server=app.websocket.WebSocket(),app.websocket.WebSocket()
        client.sock,server.sock=a,b
        a.settimeout(1)
        b.settimeout(1)
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            m=app.Monitor(root,log=root/"none")
            m.armed=True
            def receive():
                try:
                    m.read(client)
                except ConnectionError:
                    pass
            thread=threading.Thread(target=receive)
            thread.start()
            try:
                b.settimeout(.1)
                with self.assertRaises(app.websocket.WebSocketTimeoutException):
                    server.recv()
                server.send(json.dumps({"type":"snapshot","payload":sample(0,0)}))
                server.send(json.dumps(sample(1,3749)))
                server.send(json.dumps(sample(3,3750)))
                with self.assertRaises(app.websocket.WebSocketTimeoutException):
                    server.recv()
                server.send(json.dumps(dict(type="frame",actualFrameId=1,fellBack=True)))
                server.send(json.dumps(sample(4,3751)))
                server.send_close()
                thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertEqual(m.session.tracker.last_id,4)
                self.assertEqual(m.session.lines,5)
            finally:
                m.stop.set()
                a.close()
                b.close()
                thread.join(2)
                m.finish("test")
                m.jobs.put(None)
                m.process()
            self.assertFalse(m.error)


if __name__=="__main__":
    unittest.main(verbosity=2)
