"""F06 tests. Synthetic WS, timestamped fixture logs, and read-only history."""
from unittest import TestCase,main,mock
from tempfile import TemporaryDirectory
import datetime as dt
import pathlib,json,threading,queue
import f06_metrics as m
import f06_observer as app
from f06_offline import match

def pulse(delta=1,move=80,seen=True,start=310):
    return [m.Point(t,1000+t//20,(t+120)*1000000,m.RUN if seen and move<=t<move+40 else m.PAUSE,
                start+delta*(t>=move),True,(start+delta*(t>=move))%30,51+6*delta*(t>=move))
                for t in range(-100,401,20)]

def row(points,key='R'):
    return m.analyze(points,[(0,key)])[0]

class Metrics(TestCase):
    def test_one(self):
        e=row(pulse())
        self.assertEqual((e['status'],e['delta'],e['first_change_ms'],e['first_ms'],e['stable_ms']),('ok',1,80,120,180))
        self.assertEqual(e['gate50'],160)
    def test_premature(self):
        e=row(pulse(move=140))
        self.assertEqual(e['gate100'],220)
        self.assertEqual(e['delta'],1)
    def test_missing_transition_with_motion(self):
        e=row(pulse(2,seen=False))
        self.assertEqual(e['delta'],2)
        self.assertFalse(e['run_seen'])
        self.assertEqual(e['status'],'ok')
    def test_zero(self):
        self.assertEqual(row(pulse(0))['delta'],0)
        self.assertEqual(row(pulse(0,seen=False))['status'],'unconfirmed')
    def test_distinct(self):
        rows=[row(pulse(d)) for d in [0,1,1,2]]+[row(pulse(0,seen=False))]
        data=m.summarize(rows)
        self.assertEqual(data['pulses']['rate'],.25)
        self.assertEqual(data['unconfirmed'],1)
        self.assertEqual(data['gates']['100']['n'],4)
    def test_wilson(self):
        self.assertIsNone(m.wilson(0,0))
        self.assertAlmostEqual(m.wilson(0,60)[1],.06017,4)
    def test_cycle(self):
        self.assertTrue(row(pulse(2,start=300))['edge'])
        self.assertEqual(m.summarize([row(pulse(2,start=300))])['away_from_cycle_boundary']['n'],0)
    def test_gap(self):
        pts=pulse()
        del pts[8]
        self.assertEqual(row(pts)['status'],'gap')
    def test_unknown(self):
        pts=pulse()
        import dataclasses
        pts[6]=dataclasses.replace(pts[6],ok=False)
        self.assertEqual(row(pts)['status'],'invalid_state_or_cost')
    def test_duplicate(self):
        pts=pulse()
        self.assertEqual(row(pts),row([p for p in pts for _ in range(3)]))
        with self.assertRaises(ValueError):row(pts[::-1])
    def test_coverage(self):
        self.assertEqual(row(pulse()[:10])['status'],'coverage')
        self.assertEqual(m.analyze(pulse(),[(0,'R'),(170,'R')])[0]['status'],'overlap')
    def test_press_and_resume(self):
        import dataclasses
        f=[dataclasses.replace(p,state=m.RUN if p.ms<60 else m.PAUSE,ref=310+int(p.ms>=40)) for p in pulse()]
        self.assertEqual(row(f,'F')['first_ms'],60)
        for key in ['F','Space']:
            r=[dataclasses.replace(p,state=m.PAUSE if p.ms<60 else m.RUN) for p in pulse()]
            self.assertEqual(row(r,key)['op'],'resume')
            self.assertEqual(row(r,key)['first_ms'],60)
    def test_wrong_early_gate(self):
        import dataclasses
        pts=[dataclasses.replace(p,ref=312) if p.ms>=240 else p for p in pulse()]
        self.assertEqual(row(pts)['gate100'],-1)
    def test_match(self):
        p=pulse()
        r=match(p,[row(p)],[(1003,310,0)])
        self.assertEqual(r[0]['verdict'],'different')
        self.assertEqual(r[0]['next_ref'],311)
        self.assertEqual(match(p,[],[(1003,310,0)])[0]['verdict'],'missing_or_ambiguous_action')

class Capture(TestCase):
    def test_config(self):
        with TemporaryDirectory() as tmp,mock.patch.object(app,'AFA',pathlib.Path(tmp)):
            for enc in ['utf-16','utf-8-sig']:
                (app.AFA/'Settings.ini').write_text('PressPause=F\n33ms=R\nReleasePause=Space\nFrameSkip33msDelay=30',encoding=enc)
                self.assertEqual(app.config(),app.BINDINGS)
    def test_tail(self):
        with TemporaryDirectory() as tmp:
            log=pathlib.Path(tmp)/'a.log'
            cmd='2026-12-30 11:41:35.086 [INFO] [HotkeyActions] Action33ms 执行，key=r\n'
            log.write_bytes(cmd.encode())
            tail=app.Tail(log)
            with log.open('ab') as f:f.write(cmd[:30].encode())
            tail.update()
            self.assertFalse(tail.acts)
            with log.open('ab') as f:f.write((cmd[30:]+'random\n[WARN] [HookMonitor] warning\n').encode())
            tail.update();tail.update()
            self.assertEqual([key for t,key in tail.acts],['R'])
            self.assertEqual(tail.warnings,1)

    def test_capture_no_commands(self):
        with TemporaryDirectory() as tmp:
            root=pathlib.Path(tmp)
            log=root/'test.log'
            log.write_bytes(b'')
            stop=threading.Event()
            epoch=round(dt.datetime(2026,12,30,12,0).timestamp()*1000)
            class Socket:
                t=0
                def settimeout(self,timeout):pass
                def shutdown(self):pass
                def recv(self):
                    self.t+=20
                    t=self.t
                    if t==200:
                        log.write_bytes('2026-12-30 12:00:00.200 [INFO] [HotkeyActions] Action33ms 执行，key=r\n'.encode('utf8'))
                    if t==660:stop.set()
                    return json.dumps(dict(frameId=t//20,totalElapsedFrames=310+int(t>=260),currentFrame=10+int(t>=260),
                        captureTimestampNs=t*1000000,battleState=m.RUN if 260<=t<300 else m.PAUSE,
                        cursorBlocked=False,isRunning=True,apiVersion=2))
            ws=Socket()
            with mock.patch.object(app,'config',return_value=app.BINDINGS),mock.patch.object(app,'now_ms',side_effect=lambda:epoch+ws.t),mock.patch.object(app.time,'perf_counter_ns',side_effect=lambda:ws.t*1000000):
                summary,meta=app.capture(root/'exp',stop,queue.Queue(),lambda *a,**k:ws,log)
            self.assertEqual(summary['pulses']['one'],1)
            self.assertEqual(meta['issues'],[])
            self.assertTrue((root/'exp'/'report.html').is_file())
            self.assertEqual(len(json.loads((root/'exp'/'keys.json').read_text())),1)

class Archived(TestCase):
    def test_previous_pair(self):
        from f06_offline import load
        d=app.ROOT/'experiments'/'F01-F02-20261230-114115-897144'
        if not d.exists():self.skipTest('archive missing')
        p=load(d)
        events=m.analyze(p,[(1798602095086,'R'),(1798602095653,'R')])
        self.assertEqual([(e['before'],e['final']) for e in events],[(310,311),(311,312)])
        self.assertEqual([e['delta'] for e in events],[1,1])

class Shadow(TestCase):
    def test_advice(self):
        from f06_shadow import forecast
        from f04_clock import Tick
        rows=[(Tick(i,round(i*1e9/60),round(i*1e9/60),m.RUN),i//2,i//2) for i in range(500)]
        blind=[(x,None if x.fid>120 else r,None) for x,r,_ in rows]
        self.assertEqual(forecast(rows,60,160,5,3850)['remaining'],5)
        self.assertEqual(forecast(rows,60,160,5)['id'],forecast(blind,60,160,5)['id'])
        self.assertEqual(forecast(rows,60,160,5)['status'],'forecast_only')
        self.assertEqual(forecast(rows[:150],60,160,5)['status'],'insufficient')
        self.assertEqual(forecast(rows[:140]+rows[170:],60,160,5)['status'],'clock_gap')
        with self.assertRaises(ValueError):forecast(rows,60,2000,5)
if __name__=='__main__':main()
