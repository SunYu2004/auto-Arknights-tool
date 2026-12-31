from unittest import TestCase
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from dataclasses import replace
import json
import f06d_check as check
from f06d_io import append
from f06d_shadow import audit,classify,ROOT,read
from f06_metrics import RUN,PAUSE

class TestD(TestCase):
    def test_no_open(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            p=root/'afa-20261231-094306-30560-4207421.log'
            p.write_bytes(b'dummy')
            with patch('builtins.open',side_effect=AssertionError),patch.object(Path,'open',side_effect=AssertionError):
                a=check.snapshot(root)
            self.assertEqual(a[1],5)
            self.assertEqual(check.verdict([a,a]),'unchanged')
            with p.open('rb') as f:
                self.assertEqual(append(p),32)
            self.assertEqual(append(p),0)
            b=check.snapshot(root)
            self.assertEqual(check.verdict([a,b]),'growth')
            self.assertEqual(check.verdict([b,a]),'size_reset')
            self.assertEqual(check.verdict([a,('other',6,1)]),'session_changed')

    def test_audit(self):
        rows=audit()
        known=[r for r in rows if '093812-' in r['report']]
        self.assertEqual([r['decision'] for r in known],['pause_effect']+['single_effect']*4)
        self.assertEqual([r['decision'] for r in rows if '091213-' in r['report']],['unconfirmed'])
        self.assertTrue(all(r['decision']=='boundary_hold' for r in rows if r['ref'] in (149,150)))
    def test_reject(self):
        points=list(read(ROOT/'F06C-20261231-093812-698799'))
        i=next(i for i,p in enumerate(points) if p.fid==98548)
        b=points[i]
        ps=points[i+1:i+26]
        self.assertEqual(classify('R',b,ps),'single_effect')
        self.assertEqual(classify('R',b,ps[1:]),'bad_sample')
        self.assertNotEqual(classify('R',b,ps[:7]),'single_effect')
        for d in (0,2):
            seq=[replace(p,ref=b.ref+d,cycle=b.cycle+d,width=b.width+d*5) if p.ref>b.ref else p for p in ps]
            self.assertEqual(classify('R',b,seq),'zero_or_multi')
        self.assertEqual(classify('R',b,[replace(p,state=PAUSE) for p in ps]),'early_change')
        self.assertEqual(classify('R',b,ps[:14]+[replace(ps[14],state=RUN)]),'resumed_again')
    def test_check_cli(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'experiments').mkdir()
            (root/'afa-20261231-111111-111-1.log').write_bytes(b'example')
            with patch.object(check,'BASE',root),patch.object(check,'LOGS',root),patch('builtins.input',return_value=''),patch('time.sleep'),patch('builtins.print'):
                check.main()
            meta=json.loads(next(root.glob('experiments/*/summary.json')).read_text())
            self.assertEqual(meta['status'],'unchanged')
            self.assertEqual(len(meta['rows']),81)

