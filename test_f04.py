import unittest,json
from pathlib import Path
from f04_clock import Tick,Hybrid
from f04_replay import load,full,trial
from dataclasses import replace

def sample(i,state='1x_running',ms=0):
    t=1_000_000_000+round(i*1e9/60)+ms*1_000_000
    return Tick(i,t,t+20_000_000,state)

def primed():
    h=Hybrid(60)
    for i in range(121):
        h.add(sample(i),i//2)
    assert h.anchor is not None
    return h

class Sim(unittest.TestCase):
    def test_pre_jump(self):
        h=Hybrid(60)
        for i in range(120):
            h.add(sample(i),i//2)
        self.assertIsNone(h.add(sample(120),78))
        self.assertEqual(h.fault,'suspect_reference')

    def test_no_warmup(self):
        h=Hybrid(60)
        h.add(sample(118),59)
        h.add(sample(120),60)
        self.assertEqual(h.fault,'missed_handoff')

    def test_no_forward_leak(self):
        h=primed()
        start=h.value
        for i in range(121,2167):
            result=h.add(sample(i),-123 if i%2 else 3980)
        self.assertAlmostEqual(result.value-start,1023,places=5)
        self.assertEqual(result.grade,'estimate')

    def test_duplicate_timeout(self):
        h=primed()
        p=h.prev
        self.assertIsNone(h.add(replace(p,rx=p.rx+50_000_000)))
        self.assertFalse(h.check(p.rx+151_000_000))
        self.assertIsNone(h.add(sample(121)))

    def test_bad_interval(self):
        for x in (sample(130),sample(121,ms=160),replace(sample(121),rx=sample(135).rx)):
            h=primed()
            self.assertIsNone(h.add(x))
            self.assertEqual(h.fault,'clock_gap')

    def test_slow_drift(self):
        h=primed()
        for i in range(121,145):
            x=sample(i)
            h.add(replace(x,rx=x.rx+10_000_000*(i-120)))
        self.assertEqual(h.fault,'clock_divergence')

    def test_rewind_or_unknown(self):
        for x in (sample(119),sample(121,'not_in_battle'),sample(121,'unknown'),
                  replace(sample(121),fid=120)):
            h=primed()
            self.assertIsNone(h.add(x))
            self.assertTrue(h.fault)

    def test_pause_and_speeds(self):
        for k,expected in [('1x_paused',0),('2x_running',60),('0.2x_running',6)]:
            h=primed()
            start=h.add(sample(121,k))
            for i in range(122,182):
                r=h.add(sample(i,k))
            self.assertAlmostEqual(r.value-start.value,expected,places=5)
            self.assertEqual(r.grade,'review')
            self.assertGreater(r.switch_halfwidth,0)

    def test_missing_and_horizon(self):
        self.assertEqual(primed().add(sample(122)).reason,'missing_id')
        h=primed()
        for i in range(121,2190):
            r=h.add(sample(i))
        self.assertEqual(r.reason,'beyond_horizon')

class Archive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path=Path(__file__).parent/'experiments'/'F01-F02-20261230-114631-946967'
        if not cls.path.exists():raise unittest.SkipTest('missing archive')
        cls.rows=load(cls.path)

    def test_real_boundary(self):
        h,tr,hit=full(self.rows)
        self.assertEqual(h.anchor.fid,42432)
        x={t['id']:t for t in tr}
        self.assertEqual(x[42544]['ruler_display']-x[42543]['ruler_display'],19)
        self.assertTrue(0<x[42544]['estimate']-x[42543]['estimate']<1)
        self.assertEqual(hit['id'],44307)
        self.assertEqual(hit['ruler_valid'],0)
        self.assertTrue(all(t['quality']=='estimate' for t in tr if t['id']<=44307))

    def test_real_blind(self):
        a,b,c=Hybrid(),Hybrid(),Hybrid()
        compared=0
        with (self.path/'raw_snapshots.jsonl').open(encoding='utf8') as stream:
            for line in stream:
                obj=json.loads(line)
                if obj['kind']!='live':continue
                s=obj['snapshot']
                rx=obj['rx_ns']
                bare={k:s[k] for k in ['frameId','captureTimestampNs','battleState']}
                mask=bool(a.anchor)
                corrupt=dict(bare,totalElapsedFrames=123456,currentFrame=7,isRunning=True,cursorBlocked=False)
                expected=a.feed(rx,s)
                self.assertEqual(expected,b.feed(rx,bare if mask else s))
                self.assertEqual(expected,c.feed(rx,corrupt if mask else s))
                if mask and expected:compared+=1
        self.assertGreater(compared,4000)
        self.assertFalse(a.fault)

    def test_prior_control(self):
        ids={}
        for i,(_,ref,_) in enumerate(self.rows):
            ids.setdefault(ref,i)
        for span in [963,1023]:
            w=trial(self.rows,ids,1110,span)
            self.assertEqual(w['status'],'clean')
            self.assertLessEqual(abs(w['at_target']),1)
if __name__=='__main__':
    unittest.main()
