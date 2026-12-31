"""Offline regression tests. Do not open sockets or change installed tools."""
import json, unittest
from pathlib import Path
from comm_live import parse, stage, QUERY
from comm_live_report import analyze

class Live(unittest.TestCase):
    def setUp(self):
        self.sample=dict(apiVersion=2, appVersion='v2.3.2', battleState='not_in_battle',
                         frameId=53,captureTimestampNs=240,isRunning=False)

    def test_push_reply(self):
        self.assertEqual(json.loads(QUERY),dict(type='getSnapshot'))
        self.assertEqual(parse(json.dumps(self.sample)),(0,53,240,False))
        self.assertEqual(parse(json.dumps(dict(type='snapshot',payload=self.sample))),(1,53,240,False))

    def test_state(self):
        for state in ('1x_running','1x_paused','2x_running',None,'unexpected'):
            with self.assertRaises(ValueError):
                parse(json.dumps(dict(self.sample,battleState=state)))
        ambiguous=dict(self.sample,battleState='adjusting_operator_facing')
        self.assertTrue(parse(json.dumps(ambiguous))[-1])
        with self.assertRaises(ValueError):
            parse(json.dumps(dict(ambiguous,isRunning=True)))

    def test_plan(self):
        self.assertEqual([stage(t,1)[0] for t in [0,119.9,120,300,1200,1740,1800]],
                         ['passive','passive','slow','fast','guard','drill','end'])

    def test_incomplete(self):
        for name in ['live-20261230-205031-411635','live-20261230-220858-900150']:
            folder=Path(__file__).parent/'experiments'/name
            if not folder.exists(): self.skipTest('historical trace unavailable')
            self.assertFalse(analyze(folder)['complete'])

if __name__=='__main__':
    unittest.main()
