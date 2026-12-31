"""F04 causal hybrid clock. Pure Python, no I/O, game inputs or wall-clock fallback.
Use one instance per battle. The caller may omit all cost fields after handoff.
"""
from collections import deque
from dataclasses import dataclass
from statistics import median
from math import floor

FPS = 30
NS = 1_000_000_000
GAP = 150_000_000
RATES = {'1x_running':1.,'2x_running':2.,'0.2x_running':.2,
         '1x_paused':0.,'2x_paused':0.,'0.2x_paused':0.}

@dataclass(frozen=True)
class Tick:
    fid: int
    cap: int
    rx: int
    state: str

    @classmethod
    def from_snapshot(cls, rx, s):
        return cls(s['frameId'],s['captureTimestampNs'],rx,s.get('battleState'))

def cost(s):
    ref=s.get('totalElapsedFrames')
    if (type(ref) is int and ref>=0 and s.get('isRunning') is True
            and s.get('cursorBlocked') is False and type(s.get('currentFrame')) is int
            and 0<=s['currentFrame']<30):
        return ref
    return None

@dataclass(frozen=True)
class Estimate:
    value: float
    grade: str
    reason: str
    switch_halfwidth: float
    sample_offset: float

    @property
    def observed_frame(self):
        # Offset is calibrated to first sightings, which lag transitions by
        # about half one capture interval. Only for stable 1x comparisons.
        return floor(self.value+self.sample_offset)
    @property
    def frame(self):
        return floor(self.value+.5)

class Hybrid:
    """Calibrate a nominal 30-Hz clock with recent first sightings of new logical frames.
    Do not convert estimates into commands. Confidence is a health flag, not a bound.
    """
    def __init__(self,cut=3900):
        self.cut=cut
        self.marks=deque(maxlen=45)
        self.intervals=deque(maxlen=60)
        self.prev=self.anchor=self.ref=self.value=None
        self.bias=None
        self.fault=''
        self.reason='warmup'
        self.transition=0.
        self.changed=False
        self.missing=0
        self.last_mark=None

    def reset_window(self,reason):
        self.marks.clear()
        self.intervals.clear()
        self.ref=self.last_mark=None
        self.reason=reason

    def fail(self,reason):
        self.fault=self.fault or reason
        self.reason=self.fault

    def check(self,rx):
        """Heartbeat for an external timer, including periods with no messages."""
        if self.anchor and rx-self.prev.rx>GAP:
            self.fail('no_update')
        return not self.fault

    def add(self,x,ref=None):
        if self.fault:
            return None
        p=self.prev
        if p:
            if x.fid<p.fid or x.rx<p.rx or x.cap<p.cap:
                return self.fail('session_regression')
            if x.fid==p.fid:
                if x.cap!=p.cap:
                    return self.fail('id_reused')
                self.check(x.rx)
                return None
            dc=x.cap-p.cap
            dr=x.rx-p.rx
            if dc<=0 or dc>GAP or dr>GAP:
                if self.anchor:
                    return self.fail('clock_gap')
                self.reset_window('clock_gap')
        self.prev=x
        if p and 0<dc<=GAP and x.state==p.state=='1x_running' and x.fid==p.fid+1:
            self.intervals.append(dc)
        if self.anchor:
            # No reference, cycle, width, or timingDebug access on this branch.
            if x.state not in RATES:
                return self.fail('unknown_state')
            if abs((x.cap-self.anchor.cap)-(x.rx-self.anchor.rx))>GAP:
                return self.fail('clock_divergence')
            self.missing+=x.fid-p.fid-1
            u,v=RATES[p.state],RATES[x.state]
            self.value+=dc*FPS/NS*(u+v)/2
            self.transition+=dc*FPS/NS*abs(u-v)/2
            self.changed |= x.state!=p.state
        else:
            if x.state!='1x_running' or type(ref) is not int or ref<0:
                self.reset_window('no_clean_reference')
                return None
            if self.ref is not None:
                delta=ref-self.ref
                if delta<0 or delta>2 or (delta==0 and x.cap-self.last_mark>GAP):
                    if ref>=self.cut or delta<0:
                        return self.fail('suspect_reference')
                    self.reset_window('reference_jump')
            if self.ref is None:
                self.ref=ref
                self.last_mark=x.cap
                return None
            if ref==self.ref:
                return None
            self.last_mark=x.cap
            self.ref=ref
            self.marks.append((x.cap,ref))
            if ref<self.cut:
                return None
            if ref>self.cut+1 or len(self.marks)<30:
                return self.fail('missed_handoff')
            offsets=[f-ref+(x.cap-t)*FPS/NS for t,f in self.marks]
            center=median(offsets)
            if max(abs(q-center) for q in offsets)>1.5 or abs(center)>1:
                return self.fail('unstable_reference')
            self.bias=center
            self.anchor=x
            self.value=ref+center
        self.reason=('speed_or_pause' if self.changed else
                     'beyond_horizon' if self.value>self.cut+1024 else
                     'missing_id' if self.missing else 'continuous')
        return Estimate(self.value,'estimate' if self.reason=='continuous' else 'review',
                        self.reason,self.transition,
                        min(.5,median(self.intervals)*FPS/(2*NS)) if self.intervals else 0.)

    def feed(self,rx,s):
        return self.add(Tick.from_snapshot(rx,s),None if self.anchor or self.fault else cost(s))
