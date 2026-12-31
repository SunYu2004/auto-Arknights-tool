"""F06 v2. Offline evidence labels only. Never alter a ruler frame or request a retry."""
from bisect import bisect_left
from collections import Counter
from datetime import datetime
from html import escape
from statistics import median
from f06_metrics import PAUSE,RUN,save_csv,save_json

LABELS={'single':'读数单帧','boundary_pair':'疑似边界漏显与补显',
        'boundary_wait':'边界零帧待核','short_zero':'疑似空脉冲（短运行）',
        'conflict':'证据冲突','multi':'疑似多帧（长运行）',
        'uncertain':'证据不足','excluded':'剔除或无响应'}
WHY={'single':'稳定读数增加一帧','pair':'两次时长近一帧，周期 0→0→2，像素 0→0→正值，中间持续暂停',
     'wait':'周期起点无法区分相位 0 与 1，不补按','short':'远离边界，像素不变，只见一张短运行样本',
     'long':'非边界读数多帧且运行时长偏长','conflict':'时长与稳定读数不一致，不能仅凭时长纠正',
     'timing':'采集不连续、状态切换异常或采样过稀','meta':'日志告警、异常结束或配置不匹配',
     'shape':'参考相位、宽度或端点不一致','weak':'缺少足够运行证据','source':'原始观测未通过质量检查'}

def evidence(points,events,meta=None):
    # de-duplicate in the same way as v1; v1 analyze checks ordering.
    byid={}
    for x in points:byid.setdefault(x.fid,x)
    pts=list(byid.values())
    times=[p.ms for p in pts]
    idx={x.fid:i for i,x in enumerate(pts)}
    meta=meta or {}
    bad=bool(meta.get('issues') or meta.get('hook_warnings') or
             meta.get('max_skew_ms',0)>12 or
             str(meta.get('settings',{}).get('FrameSkip33msDelay','30'))!='30')
    out=[]
    group=0
    prev=None
    for j,e in enumerate(events):
        if e['op']!='pulse':
            prev=None
            continue
        if prev is None:group+=1
        gap=e['ms']-prev['ms'] if prev else None
        r=dict(number=len(out)+1,group=group,ms=e['ms'],status=e['status'],before=e['before'],
               final=e['final'],delta=e['delta'],pre_id=e['pre_id'],first_id=e['first_id'],
               cycle0=e['cycle0'],cycle1=e['cycle1'],width0=e['width0'],width1=e['width1'],
               spacing=gap,run_count=0,mid=e['midpoint_frames'],lo=None,hi=None,
               initial='excluded',label='excluded',why='source',pair=None,hypothesis=None,
               allow_retry=False)
        out.append(r)
        prev=e
        if e['status']!='ok':continue
        def mark(label,why):
            r.update(initial=label,label=label,why=why)
        if bad:
            mark('uncertain','meta')
            continue
        if e['pre_id'] not in idx or e['final_id'] not in idx:
            mark('uncertain','timing')
            continue
        win=pts[idx[e['pre_id']]:idx[e['final_id']]+1]
        if len(win)<4 or not clean(win):
            mark('uncertain','timing')
            continue
        run=[k for k,p in enumerate(win) if p.state==RUN]
        r['run_count']=len(run)
        if run:
            left,right=run[0],run[-1]
            if left==0 or right==len(win)-1 or right-left+1!=len(run):
                mark('uncertain','timing')
                continue
            # Bounds from state sampling, not a confidence interval on logic frames.
            r['lo']=round((win[right].cap-win[left].cap)*30e-9,4)
            r['hi']=round((win[right+1].cap-win[left-1].cap)*30e-9,4)
        a,b,u,v=r['cycle0'],r['cycle1'],r['width0'],r['width1']
        d=r['delta']
        if (any(type(z)!=int or z<0 for z in (a,b,u,v)) or max(a,b)>29
                or (b-a)%30!=d or win[0].ref!=e['before'] or win[-1].ref!=e['final']
                or any((p.ref,p.cycle,p.width)!=(e['final'],b,v) for p in win if p.fid>=e['first_id'])):
            mark('uncertain','shape')
        elif d==1:
            mark('single','single')
        elif not run:
            mark('uncertain','weak')
        elif d==0 and a==b==u==v==0:
            mark('boundary_wait','wait')
        elif d==0 and not e['edge'] and u==v and u>0 and len(run)==1 and .25<=r['mid']<.75:
            mark('short_zero','short')
        elif d>=2 and not e['edge'] and len(run)>=2 and r['mid']>=1.5 and v>u:
            mark('multi','long')
        else:
            mark('conflict','conflict')
        if (gap is None or not 400<=gap<=4000 or r['label']!='conflict'
                or (d,a,b,u)!=(2,0,2,0) or not 0<v<=10):continue
        old=out[-2]
        if old['label']!='boundary_wait' or old['final']!=r['before']:continue
        if not all(z['run_count']>=2 and .75<=z['mid']<=1.25 for z in (old,r)):continue
        # All intervening captures must be paused, valid and unchanged. A second
        # logged action or an unlogged excursion cancels the hypothesis.
        bridge=pts[idx[events[j-1]['final_id']]:idx[e['pre_id']]+1]
        if not bridge or not clean(bridge):continue
        if not all(p.state==PAUSE and p.ref==old['final'] and p.cycle==p.width==0 for p in bridge):continue
        w1=pts[idx[old['pre_id']]:idx[events[j-1]['final_id']]+1]
        if not all(p.ref==old['final'] and p.cycle==p.width==0 for p in w1):continue
        if not all((p.ref,p.cycle,p.width) in ((r['before'],0,0),(r['final'],2,v)) for p in win):continue
        for z in (old,r):
            z.update(label='boundary_pair',why='pair',pair=old['number'],hypothesis=1)
    return out

def clean(seq):
    return all(p.ok and p.state in (RUN,PAUSE) for p in seq) and all(
        b.fid==a.fid+1 and 0<b.cap-a.cap<=40_000_000 and 0<=b.ms-a.ms<=70
        for a,b in zip(seq,seq[1:]))

def summary(rows):
    counts=Counter(r['label'] for r in rows)
    raw=Counter(str(r['delta']) for r in rows if r['status']=='ok')
    gaps=[r['spacing'] for r in rows if r['spacing'] is not None]
    return dict(version=2,logged=len(rows),valid=sum(raw.values()),raw=dict(raw),
                labels={k:counts[k] for k in LABELS},pairs=counts['boundary_pair']//2,
                flagged_zero_or_multi=sum(r['status']=='ok' and r['delta']!=1 and not r['pair'] for r in rows),
                groups=list(Counter(r['group'] for r in rows).values()),
                median_interval_ms=median(gaps) if gaps else None,
                automatic_retry=False)

def section(rows,s):
    counts=s['labels']
    title='F06 v2　逐帧证据复核'
    txt=f"<h2>{title}</h2><p>R 日志 {s['logged']} 次　有效读数 {s['valid']} 次　疑似边界配对 {s['pairs']} 组</p>"
    txt+='<p>按键分组　'+escape(' / '.join(str(g) for g in s['groups']))+'</p>'
    txt+='<p><b>费用尺显示值原样保留。配对须等下一次独立按键后才能判断，不能据此自动补按。</b></p>'
    txt+='<p>运行积分来自截图状态和采集时间戳，不是独立游戏真值。以下判定只用于实验。</p>'
    txt+='<p>'+'　'.join(f'{LABELS[k]} {n}' for k,n in counts.items() if n)+'</p>'
    txt+='<table><tr><td>序号</td><td>时间</td><td>参考帧</td><td>原始 Δ</td><td>周期</td><td>像素</td><td>运行截图</td><td>积分（帧）</td><td>判定</td><td>依据</td></tr>'
    for r in rows:
        def pair(a,b):return '—' if a is None or b is None else f'{a} → {b}'
        note=LABELS[r['label']]+(f" #{r['pair']}" if r['pair'] else '')
        txt+='<tr>'+''.join('<td>'+escape(str(v) if v is not None else '—')+'</td>' for v in
            (r['number'],datetime.fromtimestamp(r['ms']/1000).strftime('%H:%M:%S.%f')[:-3],
             pair(r['before'],r['final']),r['delta'],pair(r['cycle0'],r['cycle1']),
             pair(r['width0'],r['width1']),r['run_count'],r['mid'],note,WHY[r['why']]))+'</tr>'
    return txt+'</table>'

def write(folder,points,events,meta):
    rows=evidence(points,events,meta)
    s=summary(rows)
    save_csv(folder/'pulses_v2.csv',rows)
    save_json(folder/'summary_v2.json',s)
    return s,section(rows,s)

