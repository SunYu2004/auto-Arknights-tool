"""Offline replay only. Never connect to the live ruler or issue Windows input."""
import csv,json,threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from dataclasses import replace
from test_f06c import Dummy
from f06c_trial import SampleGate,run
from f06c_core import Controller,RUN,PAUSE
from f06_metrics import Point
from f06_v2_replay import ROOT

def points(name):
    d=ROOT/('F06C-20261231-'+name)
    with (d/'frames.csv').open(encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            yield Point(float(r['ms']),int(r['fid']),int(r['cap']),r['state'],
                        int(r['ref']),r['ok']=='True',int(r['cycle']),int(r['width']))

def replay():
    c=Controller()
    data=json.loads((ROOT/'F06C-20261231-092238-033576/result.json').read_text(encoding='utf8'))
    for p in points('092238-033576'):
        if p.ref<15:continue
        key=c.feed(p)
        if key=='F':
            assert any(k=='F' and 0<=t-p.ms<=10 for t,k in data['afa'])
            c.ack('F')
        if c.count==2 or c.terminal:break # Remaining recording had no second R.
    return c

def packet(p):
    return dict(apiVersion=2,captureWidth=1920,captureHeight=1080,totalFramesInCycle=30,
                frameId=p.fid,captureTimestampNs=p.cap,totalElapsedFrames=p.ref,
                currentFrame=p.cycle,rawPixelWidth=p.width,isRunning=True,cursorBlocked=False,
                battleState=p.state)

class Archive(TestCase):
    def test_step(self):
        c=replay()
        self.assertEqual([(e['key'],e['ref']) for e in c.events if e['kind']=='proposal'],
                         [('F',140),('R',141),('R',142)])
        self.assertEqual(c.events[-2]['source'],'state_only')
        self.assertGreaterEqual(c.events[-1]['ms']-c.events[-3]['ms'],420)

    def test_opening(self):
        g=SampleGate()
        for p in points('092110-190820'):
            self.assertTrue(g.accept(packet(p),'manual',p.ms))
        self.assertEqual(p.fid,39746)
        # Missing sample not saved by v1.1. Inject a synthetic missing field.
        s=packet(p)
        self.assertFalse(g.accept(dict(s,totalElapsedFrames=None),'manual',p.ms+17))
        self.assertTrue(g.accept(dict(s,battleState=RUN),'manual',p.ms+34))
        self.assertIn('totalElapsedFrames',g.events[0]['issues'][0])

    def test_reject(self):
        s=packet(next(points('092110-190820')))
        for k,v in [('captureWidth',1280),('totalFramesInCycle',60),('apiVersion',1)]:
            with self.assertRaisesRegex(ValueError,k):SampleGate().accept({**s,k:v},'manual',0)
        with self.assertRaisesRegex(ValueError,'frameId'):SampleGate().accept(dict(s,frameId=None),'track',0)
        g=SampleGate()
        for i in range(5):self.assertFalse(g.accept(dict(s,currentFrame=None),'start',17*i))
        with self.assertRaisesRegex(ValueError,'currentFrame'):g.accept(dict(s,currentFrame=None),'start',85)
        g=SampleGate()
        g.accept(dict(s,currentFrame=None),'start',0)
        with self.assertRaisesRegex(ValueError,'120'):g.accept(s,'start',130)

    def test_weak_or_ambiguous(self):
        for cycle,delta,runs,width in [(21,0,2,0),(21,2,2,10),(21,1,1,5),
                                       (21,1,2,0),(0,1,2,5),(21,1,4,5),(21,1,0,5)]:
            c=Controller()
            b=Point(0,1,0,PAUSE,141,True,cycle,113 if cycle else 0)
            c.last=b
            c.propose('R')
            for i in range(1,62):
                moved=i>=4
                p=replace(b,ms=i*17,cap=i*17000000,fid=i+1,
                          state=RUN if 3<=i<3+runs else PAUSE,
                          ref=b.ref+delta*moved,cycle=b.cycle+delta*moved,width=b.width+width*moved)
                self.assertIsNone(c.feed(p))
            self.assertEqual(c.reason,'confirmation_timeout')
            self.assertEqual(c.count,1)

class SilentR(Dummy):
    def action(self,k):
        if k!='33ms':super().action(k)
    def recv(self):
        s=json.loads(super().recv())
        if self.i in (62,63):s['totalElapsedFrames']=None
        return json.dumps(s)

class Integration(TestCase):
    def test_missing_R_logs(self):
        with TemporaryDirectory() as t:
            root=Path(t)
            port=SilentR(root)
            meta=run(root/'run',port,145,420,threading.Event(),lambda s:None,lambda *a,**k:port)
            self.assertEqual(meta['reason'],'target',meta)
            self.assertEqual(meta['state_only'],port.keys.count('R'))
            self.assertGreaterEqual(meta['state_only'],3)
            self.assertEqual(meta['sample_events'][-1]['skipped'],2)
            self.assertEqual(port.frame,145)

if __name__=='__main__':main()
