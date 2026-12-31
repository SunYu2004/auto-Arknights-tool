"""Synthetic counterexamples and historical regression. No network or real inputs."""
import unittest, json, tempfile, copy
from pathlib import Path
from dataclasses import replace
import f06_metrics as m
import f06_v2 as v
from f06_v2_replay import live,ROOT
from f06_observer import report

def fixture(steps=(0,2),durations=(2,2),base=300,phase=0,interval=60):
    pts=[]
    acts=[(round(n*interval*1000/60),'R') for n in range(len(steps))]
    for i in range(-9,(len(steps)-1)*interval+30):
        moved=sum(d for n,d in enumerate(steps) if i>=n*interval+4)
        running=any(n*interval+3<=i<n*interval+3+d for n,d in enumerate(durations))
        c=(phase+moved)%30
        w=0 if c<2 else 6+(c-2)*5
        pts.append(m.Point(i*1000/60,1000+i,round((i+10)*1e9/60),
                           m.RUN if running else m.PAUSE,base+moved,True,c,w))
    return pts,acts

def labels(p,a,meta=None):
    return [x['label'] for x in v.evidence(p,m.analyze(p,a),meta)]

class Guard(unittest.TestCase):
    def test_pair(self):
        p,a=fixture()
        e=m.analyze(p,a)
        original=copy.deepcopy(e)
        r=v.evidence(p,e)
        self.assertEqual(e,original)
        self.assertEqual([x['delta'] for x in r],[0,2])
        self.assertEqual([x['label'] for x in r],['boundary_pair']*2)
        self.assertTrue(all(x['pair']==1 and not x['allow_retry'] for x in r))
        self.assertEqual(v.summary(r)['pairs'],1)
    def test_start_pending(self):
        p,a=fixture()
        self.assertEqual(labels(p[:36],a[:1]),['boundary_wait'])
        self.assertEqual(labels(p,a[1:]),['conflict'])
    def test_nonboundary(self):
        self.assertEqual(labels(*fixture(phase=12)),['conflict','conflict'])
    def test_double(self):
        self.assertEqual(labels(*fixture((0,2),(1,4),phase=10)),['short_zero','multi'])
        self.assertNotIn('boundary_pair',labels(*fixture((0,2),(1,4))))
        self.assertNotIn('boundary_pair',labels(*fixture((0,2),(2,4))))
    def test_no_running(self):
        self.assertEqual(labels(*fixture((0,2),(0,2))),['excluded','conflict'])
    def test_interrupted(self):
        p,a=fixture()
        for change in [dict(state=m.RUN),dict(width=6),dict(ref=301),dict(ok=False),dict(state='0.2x_paused')]:
            q=p.copy()
            q[41]=replace(q[41],**change)
            self.assertNotIn('boundary_pair',labels(q,a))
        self.assertNotIn('boundary_pair',labels(p[:41]+p[42:],a))
        self.assertNotIn('boundary_pair',labels(p,[a[0],(500,'Space'),a[1]]))
    def test_time(self):
        self.assertNotIn('boundary_pair',labels(*fixture(interval=270)))
        self.assertNotIn('boundary_pair',labels(*fixture(interval=18)))
    def test_width(self):
        p,a=fixture()
        q=[replace(x,width=101) if x.width==6 else x for x in p]
        self.assertNotIn('boundary_pair',labels(q,a))
    def test_meta(self):
        p,a=fixture()
        for why in [dict(hook_warnings=1),dict(max_skew_ms=20),dict(issues=['disconnect']),dict(settings={'FrameSkip33msDelay':'25'})]:
            self.assertEqual(labels(p,a,why),['uncertain']*2)
    def test_no_manual_groups_across_space(self):
        p,a=fixture(interval=125)
        items=v.evidence(p,m.analyze(p,[a[0],(1000,'Space'),a[1]]))
        self.assertEqual(v.summary(items)['groups'],[1,1])
    def test_offset_phase(self):
        self.assertEqual(labels(*fixture(base=4111,phase=0)),['excluded','excluded'])
        self.assertEqual(labels(*fixture(base=571,phase=0)),['boundary_pair']*2)
        self.assertEqual(labels(*fixture(base=300,phase=12)),['conflict']*2)
    def test_capture_stall(self):
        p,a=fixture()
        q=[replace(x,cap=x.cap+30000000) if x.fid>=1004 else x for x in p]
        self.assertNotIn('boundary_pair',labels(q,a))
    def test_100_normal(self):
        p,a=fixture([1]*100,[2]*100,phase=15)
        items=v.evidence(p,m.analyze(p,a))
        self.assertEqual(v.summary(items)['labels']['single'],100)
        self.assertEqual(v.summary(items)['pairs'],0)
    def test_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            d=Path(tmp)
            s=report(d,*fixture(),{})
            self.assertEqual(s['v2']['pairs'],1)
            self.assertEqual(s['pulses']['multi'],1)
            self.assertIn('疑似边界', (d/'report.html').read_text(encoding='utf8'))
            self.assertEqual(json.loads((d/'summary_v2.json').read_text())['raw'],{'0':1,'2':1})
    def test_no_data(self):
        self.assertEqual(v.summary([])['pairs'],0)

class Archived(unittest.TestCase):
    def test_f300_f414(self):
        p,a,meta=live(ROOT/'F06-live-20261230-234753-141869')
        items=v.evidence(p,m.analyze(p,a),meta)
        self.assertEqual([r['number'] for r in items if r['pair']],[8,9])
        self.assertEqual(items[12]['label'],'short_zero')
        self.assertEqual(v.summary(items)['groups'],[5]*5)
        self.assertEqual(v.summary(items)['median_interval_ms'],2092.5)
    def test_f506(self):
        p,a,meta=live(ROOT/'F06-live-20261230-234539-352268')
        self.assertEqual(labels(p,a,meta)[17],'conflict')

if __name__=='__main__':unittest.main()

