"""Offline v1.3 regression tests. No live adapter."""
from unittest import TestCase
from f06c_v13_audit import recorded,synthetic,history,counts
from f06_metrics import Point,PAUSE,RUN
from f06c_core import Controller

def example(delta=1,cycle=23,width=5,runs=3,ack=True,ms=17,move=4,pending=False):
    c=Controller()
    c.last=Point(0,0,0,PAUSE,143,True,cycle,124 if cycle else 0)
    c.pending=pending
    c.propose('R')
    if ack:c.ack('R')
    for i in range(1,80):
        moved=int(i>=move)
        p=Point(ms*i,i,round(ms*i*1e6),RUN if 2<=i<2+runs else PAUSE,
                143+moved*delta,True,(cycle+moved*delta)%30,
                (124 if cycle else 0)+width*moved)
        if c.feed(p) or c.terminal:break
    return c

class V13(TestCase):
    def test_recorded_until_first_unobserved_action(self):
        c=recorded()
        self.assertEqual([(e['ref'],e['key']) for e in c.events if e['kind']=='proposal'],
            [(140,'F'),(141,'R'),(142,'R'),(143,'R'),(144,'R')])
        self.assertEqual([e['n'] for e in c.events if e['kind']=='sampled_step_accepted'],[3])
        self.assertEqual(synthetic(c),'target')

    def test_archive(self):
        self.assertEqual(counts(history()),dict(
            logged={'1 continue':96,'0 bounded':3,'2 continue':3,'0 short_zero':2,'0 ambiguous_zero':1},
            silent={'1 continue':90,'1 confirmation_timeout':6,'0 confirmation_timeout':6,'2 confirmation_timeout':3}))

    def test_normal(self):
        c=example()
        self.assertEqual(c.count,2)
        self.assertTrue(c.sent>=420)

    def test_reject_unsafe(self):
        for args in [dict(delta=0,width=0),dict(delta=2,width=10),dict(cycle=0),
                     dict(cycle=1),dict(cycle=29),dict(width=0),dict(width=10),
                     dict(ack=False),dict(ms=19),dict(move=5),dict(move=2),
                     dict(runs=4),dict(pending=True)]:
            with self.subTest(args=args):
                c=example(**args)
                self.assertEqual(c.count,1)
                self.assertTrue(c.terminal)
                self.assertNotEqual(c.reason,'target')
                self.assertFalse(any(e['kind']=='sampled_step_accepted' for e in c.events))

