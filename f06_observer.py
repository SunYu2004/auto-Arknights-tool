"""F06. Passive ruler WebSocket and AFA's existing action log only. No keyboard or game API."""
import ctypes,os,sys,time,json,threading,queue,datetime as dt,html,csv
from pathlib import Path
from collections import Counter
from dataclasses import asdict, fields
import f06_v2
from f06_metrics import Point,point,action,analyze,summarize,save_json,save_csv
from observer import websocket,URL,decode,valid_sample
ROOT=Path(__file__).resolve().parent
AFA=Path(os.environ.get('APPDATA',''))/'ArknightsFrameAssistant/PC'
BINDINGS={'33ms':'r','PressPause':'f','ReleasePause':'space','FrameSkip33msDelay':'30'}

def now_ms():
    ft=ctypes.c_uint64()
    ctypes.windll.kernel32.GetSystemTimePreciseAsFileTime(ctypes.byref(ft))
    return (ft.value-116444736000000000)/10000

def config():
    out={}
    raw=(AFA/'Settings.ini').read_bytes()
    enc='utf-16' if raw.startswith((b'\xff\xfe',b'\xfe\xff')) else 'utf-8-sig'
    for line in raw.decode(enc,errors='replace').splitlines():
        k,sep,v=line.partition('=')
        if sep and k.strip() in BINDINGS:out[k.strip()]=v.strip().lower()
    return out

class Tail:
    def __init__(self,path):
        self.path=path
        self.buf=b''
        self.pos=path.stat().st_size
        self.acts=[]
        self.warnings=0
    def update(self):
        with self.path.open('rb') as f:
            if f.seek(0,2)<self.pos:raise ValueError('AFA 日志已截断，请分局')
            f.seek(self.pos)
            buf=self.buf+f.read()
            self.pos=f.tell()
        *lines,self.buf=buf.split(b'\n')
        for raw in lines:
            line=raw.decode('utf8',errors='replace')
            a=action(line)
            if a:self.acts.append(a)
            if '[WARN]' in line and '[HookMonitor]' in line:self.warnings+=1

def latest():
    files=list((AFA/'logs').glob('afa-*.log'))
    if not files:raise ValueError('找不到 AFA 日志。请先启动 AFA 并开启日志。')
    return max(files,key=lambda p:p.name)

def report(folder,points,acts,meta):
    events=analyze(points,acts)
    result=summarize(events)
    result['v2'],detail=f06_v2.write(folder,points,events,meta)
    save_json(folder/'summary.json',result)
    save_csv(folder/'actions.csv',events)
    issues=list(meta.get('issues',[]))
    if meta.get('hook_warnings'):issues.append('AFA 出现钩子告警，核对实际按键次数')
    pulse=result['pulses']
    if not pulse['n']:issues.append('没有可用逐帧记录')
    if not result['pause']['first_ms']['n']:issues.append('没有可用暂停记录')
    def val(v):return '—' if v is None else str(v)
    def cell(x):return '<td>'+html.escape(val(x))+'</td>'
    def row(*values):return '<tr>'+''.join(map(cell,values))+'</tr>'
    txt='<meta charset="utf-8"><title>F06 逐帧实验</title><style>body{font:16px Microsoft YaHei;background:#102136;color:#ebf4fb;margin:4%}h1,h2{color:#63eddb}td{padding:7px 13px;border-bottom:1px solid #345067}tr:first-child{color:#81deff}b{color:#ffc66b}</style>'
    txt+='<h1>F06　暂停与逐帧观测</h1>'+html.escape(folder.name)
    txt+='<p><b>'+html.escape('　'.join(issues) or '已完成离线匹配，仍需核对实际按键次数')+'</b></p>'
    txt+=detail+'<h2>费用尺原始读数与时延</h2>'
    total=sum(e['key']=='R' for e in events)
    txt+=f"<p>R 日志 {total} 次　有效 {pulse['n']} 次　零帧读数 {pulse['zero']} 次　单帧 {pulse['one']} 次　多帧 {pulse['multi']} 次　未确认 {result['unconfirmed']} 次</p>"
    if pulse['n']:
        ci=pulse['wilson95']
        txt+=f"<p>有效样本中的多帧读数比例 {pulse['rate']:.2%}　Wilson 95% 区间 {ci[0]:.2%} 至 {ci[1]:.2%}。同局动作可能相关。</p>"
    txt+='<p>延迟为 AFA 日志到收到费用尺样本的毫秒数，包含采集、识别、传输及日志时钟误差。零推进需要看到运行态，完全无变化单独列为未确认。</p>'
    txt+='<table>'+row('动作','有效次数','最终状态首样本中位数','P95','稳定确认中位数','稳定确认 P95')
    labels={'pause':'暂停','pulse':'逐帧','resume':'恢复'}
    for op,name in labels.items():
        a,b=result[op]['first_ms'],result[op]['stable_ms']
        txt+=row(name,a['n'],a['median'],a['p95'],b['median'],b['p95'])
    txt+='</table><h2>确认策略回放</h2><p>有推进或运行证据后要求连续三张暂停读数一致。仅为历史读数回放，未向游戏发送按键。</p>'
    txt+='<table>'+row('最短等待 ms','可判定','结果不一致','未判定','中位数 ms','P95 ms')
    for name,r in result['gates'].items():txt+=row(name,r['n'],r['wrong'],r['no_decision'],r['median'],r['p95'])
    names={'ok':'有效','gap':'采集缺口','precondition':'起始状态不符','coverage':'覆盖不足','overlap':'操作过密',
           'invalid_state_or_cost':'状态或费用无效','reference_jump':'参考异常','no_expected_state':'未进入目标状态',
           'unstable_tail':'未稳定','unconfirmed':'无变化，未确认'}
    txt+='</table><h2>动作明细</h2><table>'+row('时刻','动作','前','后','推进','首样本 ms','确认 ms','周期边界','判读')
    for e in events:
        txt+=row(dt.datetime.fromtimestamp(e['ms']/1000).strftime('%H:%M:%S.%f')[:-3],
                 labels[e['op']],e['before'],e['final'],e['delta'],e['first_ms'],e['stable_ms'],
                 '是' if e['edge'] else '',names.get(e['status'],e['status']))
    (folder/'report.html').write_text(txt+'</table>',encoding='utf8')
    return result

def capture(folder,stop,updates,connect=None,logpath=None):
    settings=config()
    if settings!=BINDINGS:raise ValueError('AFA 配置与本轮 F / R / Space / 30ms 不一致，请先核对')
    tail=Tail(logpath or latest())
    folder.mkdir(parents=True,exist_ok=False)
    meta=dict(algorithm='F06-v2',settings=settings,log=tail.path.name,mode='passive',issues=[],start=dt.datetime.now().astimezone().isoformat())
    save_json(folder/'meta.json',meta)
    pts=[]
    ws=None
    last=None
    begin=time.perf_counter_ns()
    epoch=now_ms()
    last_note=last_new=begin
    max_skew=0.
    try:
        ws=(connect or websocket.create_connection)(URL,timeout=2,http_no_proxy=['127.0.0.1'])
        ws.settimeout(.15)
        with (folder/'frames.csv').open('w',encoding='ascii',newline='') as f:
            writer=csv.writer(f)
            writer.writerow([field.name for field in fields(Point)])
            while not stop.is_set():
                try:
                    msg=ws.recv()
                except websocket.WebSocketTimeoutException:msg=None
                rx=time.perf_counter_ns()
                if msg=='' or msg==b'':raise ConnectionError('费用尺连接关闭')
                if msg:
                    kind,s=decode(msg)
                    if kind=='live' and valid_sample(s):
                        if s.get('apiVersion')!=2:raise ValueError('费用尺 API 版本不匹配')
                        cur=point(round(epoch+(rx-begin)/1e6,3),s)
                        if last and (cur.fid<last.fid or cur.cap<last.cap):
                            raise ValueError('截图编号或时钟回退')
                        if last is None or cur.fid!=last.fid:
                            pts.append(cur)
                            writer.writerow(asdict(cur).values())
                            last=cur
                            last_new=rx
                if rx-last_note>250_000_000:
                    tail.update()
                    skew=abs(now_ms()-(epoch+(time.perf_counter_ns()-begin)/1e6))
                    max_skew=max(max_skew,skew)
                    if skew>12:raise ValueError('系统时钟发生跳变，停止对齐')
                    if not logpath and latest()!=tail.path:raise ValueError('AFA 更换日志，请分局')
                    counts=Counter(k for _,k in tail.acts)
                    updates.put(('state',last,len(pts),counts,(rx-last_new)/1e6))
                    f.flush()
                    last_note=rx
                if rx-last_new>8_000_000_000:raise ValueError('连续 8 秒无新截图')
                if rx-begin>900_000_000_000:raise ValueError('已达 15 分钟记录上限')
    except Exception as exc:
        meta['issues'].append(str(exc))
    finally:
        if ws:ws.shutdown()
        try:tail.update()
        except (OSError,ValueError) as exc:meta['issues'].append(str(exc))
        meta.update(end=dt.datetime.now().astimezone().isoformat(),frames=len(pts),
                    hook_warnings=tail.warnings,max_skew_ms=round(max_skew,3))
        if not tail.acts:meta['issues'].append('未读取到 AFA 动作日志')
        save_json(folder/'keys.json',tail.acts)
        save_json(folder/'meta.json',meta)
    return report(folder,pts,tail.acts,meta),meta

def gui():
    import tkinter as tk
    from tkinter import ttk
    root=tk.Tk()
    root.title('Frame Observer   /   F06 v2')
    root.configure(bg='#102136')
    root.resizable(False,False)
    q=queue.Queue()
    worker=None
    stop=threading.Event()
    path=None
    closing=False
    def label(title,size=11,color='#eff6ff',pad=6):
        w=tk.Label(root,text=title,bg='#102136',fg=color,font=('Microsoft YaHei UI',size),
                   anchor='w',justify='left',wraplength=480)
        w.pack(fill='x',padx=22,pady=pad)
        return w
    label('F06 v2   /   暂停响应与逐帧测试     ·     只读',13,'#69ecde',14)
    headline=label('准备记录',19)
    status=label('先打开费用尺和 AFA，再点开始记录。')
    count=label('AFA 日志     F   0      R   0      Space   0',12,'#87dcff')
    label('每局 50 次。1 倍速下按 F 暂停，首组 R 点按 35 次，\n再做 3 组各 5 次。间隔约 1 秒，每组后用 Space 恢复。')
    label('按键只在游戏窗口操作。若 R 使游戏持续运行，请停止测试。',10,'#ffca78')
    note=label('仅使用费用尺推送和 AFA 动作日志。',10)
    bar=tk.Frame(root,bg='#102136')
    bar.pack(fill='x',padx=20,pady=16)
    def run(folder):
        try:q.put(('done',*capture(folder,stop,q)))
        except Exception as e:q.put(('error',str(e)))
    def toggle():
        nonlocal worker,path
        if worker:
            stop.set()
            button.configure(state='disabled')
            headline.configure(text='正在保存')
            return
        path=ROOT/'experiments'/dt.datetime.now().strftime('F06-live-%Y%m%d-%H%M%S-%f')
        stop.clear()
        button.configure(text='停止并分析')
        view.configure(state='disabled')
        headline.configure(text='正在连接')
        note.configure(text=path.name)
        worker=threading.Thread(target=run,args=(path,))
        worker.start()
    def close():
        nonlocal closing
        if worker:
            closing=True
            stop.set()
        else:root.destroy()
    def tick():
        nonlocal worker
        while not q.empty():
            op,*info=q.get()
            if op=='state':
                x,n,counts,gap=info
                headline.configure(text='等待新截图' if gap>200 or not x else f'F{x.ref}    {x.state}')
                status.configure(text=f'记录中   {n} 张   '+('费用有效' if x and x.ok else '等待读数'))
                count.configure(text=f"AFA 日志     F   {counts['F']}      R   {counts['R']} / 50      Space   {counts['Space']}")
            else:
                worker.join()
                worker=None
                if closing:
                    root.destroy()
                    return
                button.configure(text='开始记录',state='normal')
                if op=='done':
                    data,meta=info
                    p=data['pulses']
                    headline.configure(text='已保存，需复核' if meta['issues'] or not p['n'] else '报告已生成')
                    v=data['v2']
                    status.configure(text=f"R {v['logged']} 次，疑似边界配对 {v['pairs']} 组，疑似空脉冲 {v['labels']['short_zero']} 次")
                    note.configure(text=(' '.join(meta['issues'])+' '+path.name).strip())
                    view.configure(state='normal')
                else:
                    headline.configure(text='未完成')
                    note.configure(text=info[0])
        root.after(120,tick)
    button=ttk.Button(bar,text='开始记录',command=toggle)
    button.pack(side='left')
    view=ttk.Button(bar,text='打开报告',state='disabled',command=lambda:os.startfile(path/'report.html'))
    view.pack(side='left',padx=8)
    ttk.Button(bar,text='保存并退出',command=close).pack(side='right')
    root.protocol('WM_DELETE_WINDOW',close)
    root.after(120,tick)
    root.mainloop()
if __name__=='__main__':
    gui()
