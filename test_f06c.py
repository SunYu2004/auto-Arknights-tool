"""Isolated tests. All game, AFA and WS endpoints replaced by test doubles."""
from unittest import TestCase, main
from unittest.mock import Mock
from tempfile import TemporaryDirectory
from datetime import datetime
from pathlib import Path
from dataclasses import replace
import queue, threading, time, json
import ctypes as C
from f06c_core import Controller, PAUSE, RUN
from f06c_replay import sim
from f06c_trial import run
from f06c_win import Windows, find_setup, packet, INPUT
from f06_metrics import Point
from f06_v2_replay import live,ROOT
from f06_metrics import analyze

class Regression(TestCase):
    def test_privilege_gate(self):
        from f06c_win import check_privilege
        with TemporaryDirectory() as d:
            log=Path(d)/'afa.log'
            log.write_text('[INFO] [Startup] 管理员进程启动，脚本=AFA.exe',encoding='utf8')
            with self.assertRaisesRegex(ValueError,'未发键'):check_privilege(log,False)
            check_privilege(log,True)

    def replay(self,name):
        import csv
        f=ROOT/('F06C-20261231-'+name)/'frames.csv'
        if not f.exists():self.skipTest('local F06-C data missing')
        c=Controller()
        keys=[]
        with f.open(encoding='utf-8-sig') as stream:
            for r in csv.DictReader(stream):
                if int(r['ref'])<15:continue
                p=Point(float(r['ms']),int(r['fid']),int(r['cap']),r['state'],int(r['ref']),
                        r['ok']=='True',int(r['cycle']),int(r['width']))
                k=c.feed(p)
                if k:keys.append((p.ref,k))
        return c,keys

    def test_missing_ack_recording(self):
        c,keys=self.replay('091213-468847')
        self.assertEqual((keys,c.reason),([(140,'F')],'pause_no_ack'))

    def test_zero_recording_then_simulated_recovery(self):
        c,keys=self.replay('091336-743122')
        self.assertEqual((keys,c.deferred,c.terminal),([],True,False))
        p=c.last
        for i in range(97):
            ref=92+i//2
            if ref%30==1:ref-=1
            k=c.feed(replace(p,ms=p.ms+(i+1)*1000/60,cap=p.cap+round((i+1)*1e9/60),
                        fid=p.fid+i+1,ref=ref,cycle=ref%30,width=round(ref%30*5.4)))
            if k:keys.append((ref,k))
        self.assertEqual(keys,[(140,'F')],c.events)
        self.assertFalse(c.deferred)

    def test_stalled_zero(self):
        c,_=self.replay('091336-743122')
        p=c.last
        c.feed(replace(p,ms=p.ms+28,cap=p.cap+28000000,fid=p.fid+1))
        self.assertEqual(c.reason,'clock_mismatch')

    def test_nonzero_mismatch(self):
        c,_=self.replay('091336-743122')
        p=c.last
        c.feed(replace(p,ms=p.ms+8,cap=p.cap+8000000,fid=p.fid+1,width=1))
        self.assertEqual(c.reason,'clock_mismatch')

class Control(TestCase):
    def test_targets(self):
        for t in (145,153,165):
            for a in (1,2):
                for ms in (320,420,600):
                    c,actual=sim(t,ms,a)
                    self.assertEqual((c.reason,actual),('target',t))
                    self.assertEqual(c.count,5-a)
                    self.assertTrue(c.terminal)
                    self.assertEqual(sum(x.get('kind')=='proposal' and x['key']=='F' for x in c.events),1)
                    if t==153:self.assertTrue(any(x.get('paired') for x in c.events))
    def test_limits(self):
        with self.assertRaises(ValueError):Controller(146)
        with self.assertRaises(ValueError):Controller(145,110)
        c=Controller()
        c.count=6
        self.assertIsNone(c.propose('R'))
        self.assertEqual(c.reason,'pulse_budget')
    def test_regress(self):
        c=Controller()
        p=Point(0,1,10,RUN,33,True,3,12)
        c.feed(p)
        c.feed(replace(p,ms=10,fid=2,cap=11,ref=30))
        self.assertEqual(c.reason,'counter_jump')
    def test_no_update(self):
        c=Controller()
        c.feed(Point(0,1,10,RUN,33,True,3,12))
        c.check(110)
        self.assertEqual(c.reason,'stale')
    def test_jump(self):
        c=Controller()
        p=Point(0,1,10,RUN,33,True,3,12)
        c.feed(p)
        c.feed(replace(p,ms=10,fid=3,cap=13))
        self.assertEqual(c.reason,'sample_gap')
    def test_no_ack(self):
        c,_=sim(ack=False)
        self.assertEqual((c.reason,c.count),('confirmation_timeout',0))
    def test_short_zero(self):
        c,_=sim(pattern=(0,))
        self.assertEqual((c.reason,c.count),('short_zero',1))
    def test_multi(self):
        c,_=sim(pattern=(2,))
        self.assertEqual((c.reason,c.count),('multi',1))
    def test_no_pause(self):
        c,_=sim(hold=40)
        self.assertEqual(c.reason,'still_running')
        self.assertEqual(c.count,0)
    def test_over(self):
        c,_=sim(pattern=(1,1,2))
        self.assertEqual(c.reason,'overshoot')
        self.assertEqual(c.count,3)
    def test_unknown(self):
        c=Controller()
        c.ack('R')
        self.assertEqual(c.reason,'unexpected_action')
        self.assertIsNone(c.feed(None))
    def test_blind_phase(self):
        for off in range(30):
            for a in (1,2):
                c,actual=sim(offset=off,advance=a)
                self.assertIn(c.reason,('blind_too_close','target'))
                self.assertLessEqual(actual,145)
                if c.reason=='target':self.assertEqual(actual,145)
    def test_no_retry_at_boundary(self):
        c,_=sim(153,420,2,(0,))
        self.assertEqual(c.count,1)
        self.assertEqual(c.reason,'ambiguous_zero')
    def test_real_pairs(self):
        count=0
        for d in sorted(ROOT.glob('F06-live-20261231-08*')):
            pts,acts,_=live(d)
            rows=analyze(pts,acts)
            ids={p.fid:i for i,p in enumerate(pts)}
            for a,b in zip(rows,rows[1:]):
                if a['op']!='pulse' or a['before']!=150 or a['delta']!=0 or b['delta']!=2:continue
                c=Controller(153)
                c.last=pts[ids[a['pre_id']]]
                c.propose('R')
                for r in (a,b):
                    c.ack('R')
                    base=pts[ids[r['pre_id']]]
                    last=c.last
                    cmd=None
                    for x in pts[ids[r['pre_id']]+1:ids[r['pre_id']]+36]:
                        cmd=c.feed(replace(x,ms=last.ms+(x.ms-base.ms),fid=last.fid+(x.fid-base.fid),
                                           cap=last.cap+(x.cap-base.cap)))
                        if cmd or c.terminal:break
                    self.assertEqual(cmd,'R')
                self.assertTrue(any(x.get('paired') for x in c.events))
                self.assertEqual(c.last.ref,152)
                count+=1
        self.assertGreaterEqual(count,3)

class Adapter(TestCase):
    def test_keys(self):
        self.assertEqual(C.sizeof(INPUT),40 if C.sizeof(C.c_void_p)==8 else 28)
        self.assertEqual(packet('F',33,True).data.keyboard.flags,2)
        with self.assertRaises(ValueError):packet('X',0,False)
    def test_client(self):
        ps=[dict(Id=i,ProcessName=n) for i,n in enumerate(('Arknights','AFA','ruler-app','repl-app'),1)]
        self.assertEqual(find_setup(ps,{3},set()),(1,2,3))
        for p,o,t in [(ps,{3},{4}),(ps,{4},set()),(ps+[ps[0]],{3},set())]:
            with self.assertRaises(ValueError):find_setup(p,o,t)
    def test_focus(self):
        w=Mock()
        w.held.return_value=False
        w.focused.return_value=False
        w.emergency.return_value=False
        with self.assertRaises(ValueError):Windows.tap(w,'F',threading.Event(),time.perf_counter()+1)
        w.send.assert_not_called()
    def test_emergency_release(self):
        w=Mock()
        w.held.return_value=False
        w.focused.return_value=True
        w.emergency.side_effect=[False,True]
        stop=threading.Event()
        Windows.tap(w,'R',stop,time.perf_counter()+1)
        self.assertTrue(stop.is_set())
        self.assertEqual([x.args for x in w.send.call_args_list],[('R',False),('R',True)])

class Dummy:
    """60-Hz fake game, only writes to a temporary log; does not call Windows."""
    def __init__(self,root):
        self.log=root/'fake.log'
        self.log.touch()
        self.i=0
        self.frame=0
        self.next=time.perf_counter()
        self.pause=False
        self.tap_i=-50
        self.keys=[]
    def focused(self):return True
    def emergency(self):return False
    def ready(self):pass
    def action(self,k):
        with self.log.open('a',encoding='utf8') as f:
            f.write(datetime.now().isoformat(' ',timespec='milliseconds')+' [INFO] [HotkeyActions] Action'+k+' key=test\n')
    def tap(self,k,stop,deadline):
        self.keys.append(k)
        self.action('33ms' if k=='R' else 'PressPause')
        self.tap_i=self.i
        if k=='F':self.pause=True
    def settimeout(self,t):pass
    def shutdown(self):pass
    def recv(self):
        self.next+=1/60
        time.sleep(max(0,self.next-time.perf_counter()))
        self.i+=1
        if self.i==62:self.action('ReleasePause')
        t=self.i-self.tap_i
        if self.i<62:state=PAUSE
        elif not self.pause or (self.keys[-1]=='F' and t<4):
            state=RUN
            self.frame=(self.i-62)//2
        else:
            state=PAUSE
            if self.keys[-1]=='R':
                if t in (3,4):state=RUN
                if t==4:self.frame+=1
        r=self.frame-int(self.frame%30==1)
        return json.dumps(dict(apiVersion=2,captureWidth=1920,captureHeight=1080,
            frameId=self.i,captureTimestampNs=round(self.i*1e9/60),totalFramesInCycle=30,
            totalElapsedFrames=r,currentFrame=r%30,isRunning=True,cursorBlocked=False,
            rawPixelWidth=0 if r%30==0 else (r%30-1)*6,battleState=state))

class EndToEnd(TestCase):
    def test_mock_round(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            port=Dummy(root)
            ret=run(root/'session',port,145,420,threading.Event(),lambda text:None,lambda *a,**k:port)
            self.assertEqual(ret['reason'],'target',ret)
            self.assertEqual(port.frame,145)
            self.assertTrue(3<=port.keys.count('R')<=4)
            self.assertEqual(port.keys.count('F'),1)
            self.assertTrue((root/'session'/'result.json').is_file())
if __name__=='__main__':main()
