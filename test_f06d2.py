"""Offline only. No connected sockets, real windows or keystrokes."""
from unittest import TestCase
from unittest.mock import patch,Mock
from tempfile import TemporaryDirectory
from pathlib import Path
from dataclasses import replace
import threading,time,json
from f06d_shadow import read,ROOT
from f06d2_core import Controller,RUN,PAUSE
import f06d2_trial as trial
import f06d2_win as win
from test_f06c import Dummy

class NoLog(Dummy):
    afa=4242
    def __init__(self):
        self.i=self.frame=0
        self.next=time.perf_counter()
        self.pause=False
        self.tap_i=-50
        self.keys=[]
    def action(self,k):pass
    def interference(self):return False
    def tap(self,k,stop,deadline):
        super().tap(k,stop,deadline)
        down=time.perf_counter()
        time.sleep(.05)
        return down

class Integration(TestCase):
    def test_three(self):
        with TemporaryDirectory() as temp,patch.object(trial,'LOGS',Path(temp)):
            path=Path(temp)/'afa-20261231-090000-4242-1.log'
            for n in range(3):
                port=NoLog()
                if n==1:path.touch()
                if n==2:
                    def grow(k):
                        with path.open('ab') as f:f.write(b'x')
                    port.action=grow
                m=trial.run(Path(temp)/str(n),port,145,420,threading.Event(),lambda s:None,lambda *a,**kw:port)
                self.assertEqual(m['reason'],'target',m)
                self.assertEqual(m['health'],['unknown','unchanged','growth'][n])
                self.assertEqual(m['last'],145)
                self.assertEqual(port.keys[0],'F')
                self.assertEqual(port.keys.count('F'),1)
                self.assertTrue(all(b['ms']-a['ms']>=420 for a,b in zip(m['keys'],m['keys'][1:])))
                print(n,m['health'],m['reason'],port.keys)
    def test_tap_cancelled(self):
        w=Mock()
        w.held.return_value=False
        w.focused.return_value=True
        w.emergency.return_value=True
        with self.assertRaises(ValueError):win.Windows.tap(w,'F',threading.Event(),time.perf_counter()+1)
        w.send.assert_not_called()
    def test_release(self):
        w=Mock()
        w.held.return_value=False
        w.focused.side_effect=[True,False]
        w.emergency.return_value=False
        stop=threading.Event()
        win.Windows.tap(w,'R',stop,time.perf_counter()+1)
        self.assertTrue(stop.is_set())
        self.assertEqual([x.args for x in w.send.call_args_list],[('R',False),('R',True)])

class Replay(TestCase):
    def test_target(self):
        c=Controller()
        keys=[]
        for p in read(ROOT/'F06C-20261231-093812-698799'):
            if p.ref<15:continue
            k=c.feed(p)
            if k:keys.append((k,p.ref))
        self.assertEqual(c.reason,'target')
        self.assertEqual(keys,[('F',140),('R',141),('R',142),('R',143),('R',144)])
    def test_overshoot(self):
        c=Controller()
        for p in read(ROOT/'F06C-20261231-091213-468847'):
            if p.ref>=15:c.feed(p)
        self.assertEqual((c.reason,c.count),('overshoot',0))
    def test_limits(self):
        for t,i in [(153,420),(145,320)]:
            with self.assertRaises(ValueError):Controller(t,i)
    def test_pulse_guards(self):
        pts=list(read(ROOT/'F06C-20261231-093812-698799'))
        i=next(i for i,p in enumerate(pts) if p.fid==98548)
        b=pts[i]
        for delta in (0,1,2):
            c=Controller()
            c.last=b
            c.propose('R')
            for p in pts[i+1:i+29]:
                if p.ref>b.ref:p=replace(p,ref=b.ref+delta,cycle=b.cycle+delta,width=b.width+5*delta)
                if c.feed(p) or c.terminal:break
            self.assertEqual((c.reason,c.count),[('zero_or_multi',1),('',2),('multi',1)][delta])
    def test_three_samples(self):
        c=Controller()
        for p in read(ROOT/'F06C-20261231-093352-833512'):
            if p.ref>=15:c.feed(p)
        self.assertEqual((c.count,c.last.ref),(4,144))

