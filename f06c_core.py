"""F06-C. Pure single-trial controller. No OS, clock, file or network access.
A proposal must be dispatched immediately or discarded and the trial stopped.
"""
from f04_clock import Hybrid, Tick
from f06_metrics import PAUSE, RUN

TARGETS=(145,153,165)
LEAD=5
LIMIT=6

def valid(p):
    return (p.ok and p.state in (RUN,PAUSE) and type(p.cycle) is int
            and 0<=p.cycle<30 and type(p.width) is int and p.width>=0
            and type(p.ref) is int and 0<=p.ref<240)

def same(p):
    return p.ref,p.cycle,p.width

class Controller:
    def __init__(self,target=145,interval=420):
        if target not in TARGETS or interval not in (320,420,600):
            raise ValueError('unsupported preset')
        self.target=target
        self.interval=interval
        self.clock=Hybrid(90)
        self.phase='run'
        self.reason=''
        self.last=self.base=self.sent=self.pause_ref=None
        self.motion=self.runs=self.blocks=self.streak=0
        self.stable=None
        self.acked=False
        self.pending=False
        self.count=0
        self.events=[]
        self.pred=None
        self.zero_since=None
        self.deferred=False
        self.terminal=False
        self.onset=None
        self.clean=True
        self.edges=[]

    def log(self,kind,**extra):
        p=self.last
        self.events.append(dict(kind=kind,ms=p.ms if p else None,fid=p.fid if p else None,
                                ref=p.ref if p else None,phase=self.phase,**extra))

    def stop(self,reason):
        if not self.terminal:
            self.reason=reason
            self.log('finish',reason=reason,**self.evidence())
            self.terminal=True

    def evidence(self):
        p=self.last
        return dict(acked=self.acked,runs=self.runs,blocks=self.blocks,
                    onset_ms=self.onset,integral=round(self.motion,4),stable_samples=self.streak,
                    stable_ms=round(p.ms-self.stable.ms,2) if self.stable else 0,
                    delta=p.ref-self.base.ref if self.base else None,
                    cycle=p.cycle if p else None,width=p.width if p else None,
                    state=p.state if p else None,clean=self.clean)

    def coherent_step(self,p):
        b=self.base
        return (self.phase=='pulse' and not self.pending and self.clean
                and self.blocks==1 and self.runs>=2
                and self.onset is not None and 10<=self.onset<=180
                and 2<=b.cycle<=28 and p.cycle==b.cycle+1 and p.ref==b.ref+1
                and b.width>0 and 3<=p.width-b.width<=8
                and self.stable is not None and self.stable.ms-self.sent<=240)

    def strong_step(self,p):
        return self.coherent_step(p) and .75<=self.motion<=1.25

    def sampled_step(self,p):
        # Three RUN samples can span one tick even though the midpoint
        # estimate includes half of both transition gaps. Never infer
        # this at the ruler rollover or without the matching AFA receipt.
        if not (self.acked and self.coherent_step(p) and self.runs==3
                and 1.45<self.motion<=1.65 and len(self.edges)==4
                and self.streak>=8 and p.ms-self.stable.ms>=160):
            return False
        gaps=[b.cap-a.cap for a,b in self.edges]
        first,last=self.edges[0][1],self.edges[-1][0]
        return (all(12_000_000<=g<=21_000_000 for g in gaps)
                and 28_000_000<=last.cap-first.cap<=37_000_000
                and same(first)==same(self.base) and same(last)==same(p)
                and same(self.edges[-1][1])==same(p))

    def propose(self,key):
        if key=='R':
            if self.count>=LIMIT:return self.stop('pulse_budget')
            self.count+=1
        self.base=self.last
        self.sent=self.base.ms
        self.phase='pause' if key=='F' else 'pulse'
        self.acked=False
        self.motion=self.runs=self.blocks=self.streak=0
        self.stable=None
        self.onset=None
        self.clean=True
        self.edges=[]
        self.log('proposal',key=key,n=self.count,prediction=self.pred if key=='F' else None)
        return key

    def ack(self,key):
        if self.terminal:return
        if self.acked or (self.phase,key) not in (('pause','F'),('pulse','R')):
            return self.stop('unexpected_action')
        self.acked=True
        self.log('afa',key=key)

    def check(self,now):
        if self.terminal:return
        if self.last and now-self.last.ms>100:self.stop('stale')
        if self.sent is not None and now-self.sent>950:self.stop('confirmation_timeout')

    def feed(self,p):
        if self.terminal:return
        prev=self.last
        self.check(p.ms)
        if self.terminal:return
        if prev:
            if p.fid==prev.fid and p.cap==prev.cap:return
            if p.fid!=prev.fid+1 or not 0<p.cap-prev.cap<=60_000_000 or not 0<=p.ms-prev.ms<=85:
                return self.stop('sample_gap')
            if not 0<=p.ref-prev.ref<=2:return self.stop('counter_jump')
        self.last=p
        if not valid(p):return self.stop('untrusted')
        if self.phase=='run':
            if p.state!=RUN:return self.stop('external_pause')
            est=self.clock.add(Tick(p.fid,p.cap,round(p.ms*1e6),p.state),p.ref if not self.clock.anchor else None)
            if self.clock.fault:return self.stop('calibration')
            if p.cycle==0 and p.width==0:
                if self.zero_since is None or not prev or prev.ref!=p.ref:self.zero_since=p.cap
            else:self.zero_since=None
            if est:
                self.pred=est.observed_frame
                diff=self.pred-p.ref
                age=(p.cap-self.zero_since)/1e6 if self.zero_since is not None else None
                if (est.grade=='estimate' and diff==2 and age is not None
                        and age<=75 and p.ref<self.target-LEAD-2):
                    if not self.deferred:self.log('boundary_defer',prediction=self.pred,age_ms=age)
                    self.deferred=True
                    return
                if est.grade!='estimate' or abs(diff)>1 or (self.deferred and age is not None and age>75):
                    self.log('divergence',prediction=self.pred,cycle=p.cycle,width=p.width,age_ms=age)
                    return self.stop('clock_mismatch')
                if self.deferred:
                    if age is not None:return
                    self.log('boundary_resync',prediction=self.pred)
                    self.deferred=False
            if p.ref>=self.target-LEAD:
                if not est or p.ref>self.target-LEAD+1:return self.stop('missed_trigger')
                return self.propose('F')
            return
        elapsed=p.ms-self.sent
        if self.phase=='pause' and not self.acked and p.state==RUN and (p.ref>self.target or elapsed>350):
            return self.stop('pause_no_ack')
        if p.ref>self.target:return self.stop('overshoot')
        if self.phase=='pulse':
            if (p.cycle-self.base.cycle!=p.ref-self.base.ref or
                (p.ref==prev.ref and p.width!=prev.width) or
                (self.runs==0 and p.state==PAUSE and p.ref!=self.base.ref)):
                self.clean=False
            if RUN in (prev.state,p.state):self.edges.append((prev,p))
            self.motion+=(p.cap-prev.cap)*15e-9*((prev.state==RUN)+(p.state==RUN))
            if p.state==RUN:
                if not self.runs:self.onset=round(elapsed,3)
                self.runs+=1
                if prev.state!=RUN:self.blocks+=1
                if self.blocks>1:return self.stop('multiple_run_segments')
        if p.state!=PAUSE:
            self.streak=0
            self.stable=None
            if elapsed>350:return self.stop('still_running')
            return
        if self.stable is None or same(p)!=same(self.stable):
            self.stable=p
            self.streak=1
        else:self.streak+=1
        if self.streak<4 or p.ms-self.stable.ms<80:return
        # Do not count the pre-effect paused frames as a settled zero.
        if elapsed<self.interval:return
        if not self.acked and not self.strong_step(p):return
        b=self.base
        d=p.ref-b.ref
        if self.phase=='pause':
            self.pause_ref=p.ref
            self.log('pause_confirmed',advance=d,delay=round(self.stable.ms-self.sent,3))
        else:
            mid=round(self.motion,4)
            self.log('pulse_confirmed',source='afa+state' if self.acked else 'state_only',n=self.count,**self.evidence(),
                     delay=round(self.stable.ms-self.sent,3))
            if (p.cycle-b.cycle)%30!=d:return self.stop('inconsistent_phase')
            if d==0:
                if self.runs==0:return self.stop('no_motion')
                if self.pending:return self.stop('boundary_unresolved')
                if b.cycle==p.cycle==b.width==p.width==0 and self.runs>=2 and .75<=mid<=1.25:
                    self.pending=True
                    self.log('boundary_interval',low=p.ref,high=p.ref+1)
                elif b.cycle not in (0,1,29) and p.width==b.width>0 and self.runs==1 and .25<=mid<.75:
                    return self.stop('short_zero')
                else:return self.stop('ambiguous_zero')
            elif d==2:
                if not (b.cycle==0 and b.width==0 and p.cycle==2 and 0<p.width<=10
                        and self.runs>=2 and .75<=mid<=1.25):
                    return self.stop('multi')
                self.log('boundary_reanchor',paired=self.pending)
                self.pending=False
            elif d!=1 or self.pending:
                return self.stop('unexpected_step')
            elif self.runs==0 or not .25<=mid<=1.45:
                if not self.sampled_step(p):return self.stop('weak_motion')
                self.log('sampled_step_accepted',n=self.count,integral=mid,
                         run_span_ms=round((self.edges[-1][0].cap-self.edges[0][1].cap)/1e6,3),
                         width_delta=p.width-b.width)
        left=self.target-p.ref
        if p.cycle in (0,1) or p.width==0:
            # [ref,ref+1]. Even if already one ahead, a two-frame
            # pulse must not pass the target. Never send a zero-retry.
            if p.cycle!=0 or p.width!=0 or left<3:return self.stop('blind_too_close')
        elif left==0:
            return self.stop('target')
        if left<=0:return self.stop('unsafe_target')
        return self.propose('R')
