import json
import unittest
from pathlib import Path
import comm_lab as lab

class RecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t, cls.rows = lab.trace()

    def test_source(self):
        self.assertEqual(len(self.t),3107)
        self.assertTrue(all(map(lab.trusted,self.rows)))
        self.assertEqual(self.rows[-1]['frameId']-self.rows[0]['frameId'],3106)

    def test_duplicates_do_not_count(self):
        r=self.rows
        g=lab.Recovery(r[0])
        self.assertEqual([g.observe(r[i]) for i in [0,1,1,1,2,3]],
                         [False,False,False,False,False,True])

    def test_bad_sample_blocks(self):
        r=self.rows
        for delta in (dict(frameId=0),dict(currentFrame=None),dict(isRunning=False),
                      dict(cursorBlocked=True),dict(captureTimestampNs=0),
                      dict(totalElapsedFrames=0),dict(battleState="1x_paused")):
            with self.subTest(delta=delta):
                g=lab.Recovery(r[0])
                self.assertFalse(g.observe(dict(r[1],**delta)))
                self.assertFalse(any(g.observe(s) for s in r[2:7]))
                self.assertTrue(g.blocked)

    def test_ws(self):
        c,s=lab.pair()
        try:
            c.settimeout(.5)
            c.send(lab.QUERY)
            self.assertEqual(s.recv(),'{"type":"getSnapshot"}')
            lab.send(s,json.dumps(self.rows[0]))
            self.assertEqual(json.loads(c.recv()),self.rows[0])
        finally:
            c.sock.close()
            s.sock.close()

if __name__=='__main__':
    unittest.main()

