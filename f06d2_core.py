"""F145 single-trial controller. No log acknowledgements, input or network."""
from f06c_core import Controller as Approach, valid, same, RUN, PAUSE
from f06d_shadow import classify

class Controller(Approach):
    def __init__(self,target=145,interval=420):
        if (target,interval)!=(145,420):raise ValueError('D2 仅支持 F145 / 420 ms')
        super().__init__(target,interval)
        self.samples=[]

    def ack(self,key):
        raise RuntimeError('D2 does not accept external acknowledgements')

    def propose(self,key):
        self.samples=[]
        return super().propose(key)

    def evidence(self):
        p=self.last
        return dict(runs=self.runs,blocks=self.blocks,stable_samples=self.streak,
                    stable_ms=round(p.ms-self.stable.ms,2) if self.stable else 0,
                    delta=p.ref-self.base.ref if self.base else None,
                    state=p.state if p else None,width=p.width if p else None,
                    cycle=p.cycle if p else None,integral=round(self.motion,4))

    def feed(self,p):
        if self.terminal:return
        if self.phase=='run':return super().feed(p)
        self.check(p.ms)
        if self.terminal:return
        prev=self.last
        if p.fid==prev.fid and p.cap==prev.cap:return
        if p.fid!=prev.fid+1 or not 0<p.cap-prev.cap<=40000000 or not 0<=p.ms-prev.ms<=60:
            return self.stop('sample_gap')
        self.last=p
        if not valid(p):return self.stop('untrusted')
        if not 0<=p.ref-prev.ref<=2:return self.stop('counter_jump')
        if p.ref>self.target:return self.stop('overshoot')
        b=self.base
        elapsed=p.ms-self.sent
        pulse=self.phase=='pulse'
        if pulse and p.ref-b.ref>1:return self.stop('multi')
        if (p.cycle-b.cycle)%30!=p.ref-b.ref:return self.stop('inconsistent_phase')
        self.samples.append(p)
        if pulse:self.motion+=(p.cap-prev.cap)*15e-9*((prev.state==RUN)+(p.state==RUN))
        if p.state==RUN:
            if self.stable:return self.stop('resumed_again')
            if not self.runs:self.blocks+=1
            self.runs+=1
            if elapsed>300:return self.stop('still_running')
        elif not pulse or self.runs:
            if not self.stable or same(self.stable)!=same(p):
                self.stable=p
                self.streak=0
            self.streak+=1
        elif same(p)!=same(b):return self.stop('early_change')
        if elapsed<self.interval:return
        key='R' if pulse else 'F'
        decision=classify(key,b,self.samples)
        if decision not in ('pause_effect','single_effect'):return self.stop(decision)
        if (not self.stable or self.streak<8 or p.ms-self.stable.ms<160
                or same(p)!=same(self.samples[-2]) or p.state!=PAUSE):
            return self.stop('unconfirmed')
        if p.width<=0 or p.cycle<2:return self.stop('boundary_hold')
        if not pulse:self.pause_ref=p.ref
        self.log('pulse_confirmed' if pulse else 'pause_confirmed',source='ruler_only',
                 delay=round(self.stable.ms-self.sent,3),n=self.count,**self.evidence())
        if p.ref==self.target:return self.stop('target')
        return self.propose('R')
