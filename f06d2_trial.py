"""Single manual-start trial. The live input adapter is created only by the GUI start handler."""
import datetime as dt, queue, threading, time, json, csv
from dataclasses import asdict
from f06d2_core import Controller,valid
from f06d_check import snapshot,LOGS,verdict
REASONS={
 'resumed_again':'暂停后意外恢复','early_change':'未观察到运行就发生变化',
 'bad_sample':'采样异常','inconsistent':'周期或像素不一致','unconfirmed':'未确认动作效果，不补按',
 'boundary_hold':'周期盲区，停止','zero_or_multi':'疑似空脉冲或跨帧，不补按',
 'uncertain':'运行或像素证据不足','interference':'检测到人工按键或鼠标操作',
 'target':'费用尺连续确认到达目标，保持暂停',
 'missed_trigger':'错过暂停窗口','calibration':'计时校准失败','no_motion':'未观察到推进，不补按',
 'late':'时机已过','clock_divergence':'两路时间偏差过大','clock_mismatch':'计时与参考不符',
 'focus_lost':'游戏失去焦点','cancelled':'已急停','unexpected_action':'出现意外操作',
 'invalid':'无效状态','still_running':'仍在运行，请手动暂停','untrusted':'状态或费用无效',
 'counter_jump':'参考帧跳变','stale':'截图过期','sample_gap':'截图不连续','stream_timeout':'费用尺停更',
 'trial_timeout':'本轮超时','confirmation_timeout':'未取得稳定读数',
 'blind_too_close':'周期盲区距目标过近','boundary_unresolved':'边界未消除',
 'short_zero':'疑似短空脉冲，不补按','ambiguous_zero':'零帧证据冲突，不补按',
 'overshoot':'已越过目标','weak_motion':'运行证据不足','multi':'疑似跨帧',
 'external_pause':'提前暂停','inconsistent_phase':'周期不一致','backlog_or_clock':'数据积压或系统时钟跳变',
 'pulse_budget':'达到脉冲上限','multiple_run_segments':'检测到重复运行','unexpected_step':'推进异常'
}
def describe(meta):
    return meta['error'] or REASONS.get(meta['reason'],meta['reason'])
from f06_metrics import point,PAUSE,RUN,save_json,save_csv
from f06_observer import ROOT,websocket,URL,decode,now_ms

class SampleGate:
    required={'apiVersion':2,'captureWidth':1920,'captureHeight':1080,'totalFramesInCycle':30}
    def __init__(self):
        self.since=None
        self.count=0
        self.events=[]

    def accept(self,s,stage,stamp):
        hard=[]
        bad=[]
        for k,v in self.required.items():
            a=s.get(k)
            if a!=v or type(a)!=int:
                (hard if a is not None and a!=0 else bad).append(f'{k}={a!r} (需 {v})')
        for k in ('frameId','captureTimestampNs','totalElapsedFrames','currentFrame','rawPixelWidth'):
            a=s.get(k)
            if type(a)!=int or a<0 or (k=='currentFrame' and a>=30):
                bad.append(f'{k}={a!r}')
        if s.get('isRunning') is not True:bad.append('isRunning='+repr(s.get('isRunning')))
        if s.get('cursorBlocked') is not False:bad.append('cursorBlocked='+repr(s.get('cursorBlocked')))
        if s.get('battleState') not in (RUN,PAUSE):
            (hard if s.get('battleState') in ('2x_running','2x_paused') else bad).append('battleState='+repr(s.get('battleState')))
        if not hard and not bad:
            if self.count:
                gap=stamp-self.since
                self.events.append(dict(stage=stage,restored_ms=round(gap,2),skipped=self.count))
                if gap>120:raise ValueError('开局数据恢复超过 120 ms')
            self.since=None
            self.count=0
            return True
        if self.since is None:self.since=stamp
        self.count+=1
        skip=(not hard and stage in ('focus','manual','start') and self.count<=5
              and stamp-self.since<=120 and len(self.events)<30)
        self.events.append(dict(stage=stage,ms=stamp,fid=s.get('frameId'),issues=hard+bad,skipped=skip))
        if not skip:
            label='配置不符' if hard else '采样异常'
            raise ValueError(f'{stage} {label}：'+', '.join(hard+bad))
        return False

def receive(ws,inbox,done):
    try:
        while not done.is_set():
            try:msg=ws.recv()
            except websocket.WebSocketTimeoutException:continue
            stamp=time.perf_counter()
            if not msg:raise ConnectionError('费用尺已断开')
            kind,s=decode(msg)
            if kind!='live':continue
            inbox.put((stamp,s))
    except Exception as exc:inbox.put(exc)

def observe(port):
    try:
        row=snapshot(LOGS)
        return row if int(row[0].split('-')[3])==port.afa else None
    except (OSError,ValueError):return None

def run(folder,port,target,interval,stop,notify,connector=None):
    folder.mkdir(exist_ok=False,parents=True)
    ctl=Controller(target,interval)
    inbox=queue.Queue()
    done=threading.Event()
    gate=SampleGate()
    meta=dict(version='F06-D2 v1.0',session=getattr(port,'session',None),afa_pid=port.afa,confirmation='ruler_only',sample_events=gate.events,target=target,lead=5,interval=interval,hold_ms=50,afa_delay=30,
              start=dt.datetime.now().astimezone().isoformat(),error='',keys=[])
    save_json(folder/'setup.json',meta)
    state='focus'
    reader=ws=None
    start_sample=None
    running=0
    before=observe(port)
    first=None
    last_id=None
    locked=False
    run_start=None
    origin=time.perf_counter()
    epoch=now_ms()
    last_rx=origin
    def ms(t):return epoch+(t-origin)*1000
    try:
        ws=(connector or websocket.create_connection)(URL,timeout=2,http_no_proxy=['127.0.0.1'])
        ws.settimeout(.08)
        reader=threading.Thread(target=receive,args=(ws,inbox,done),daemon=True)
        reader.start()
        notify('请切回游戏，保持 1 倍速暂停 2 秒后手动恢复')
        with (folder/'frames.csv').open('x',encoding='ascii',newline='') as f:
            writer=None
            while not ctl.terminal:
                now=time.perf_counter()
                if stop.is_set() or port.emergency():
                    ctl.stop('cancelled');break
                if locked and not port.focused():
                    ctl.stop('focus_lost');break
                if state=='track' and port.interference():
                    ctl.stop('interference');break
                if now-origin>60 or (run_start and now-run_start>15):
                    ctl.stop('trial_timeout');break
                if now-last_rx>(.15 if locked else 3.):
                    ctl.stop('stream_timeout');break
                try:item=inbox.get(timeout=.015)
                except queue.Empty:
                    if state=='track':ctl.check(ms(time.perf_counter()))
                    continue
                if isinstance(item,Exception):raise item
                stamp,s=item
                if not gate.accept(s,state,round(ms(stamp),3)):
                    if state=='focus':first=None
                    continue
                p=point(round(ms(stamp),3),s)
                if last_id==p.fid:continue
                if last_id is not None and p.fid<last_id:raise ValueError('费用尺重启或编号回退')
                last_id=p.fid
                last_rx=stamp
                if writer is None:
                    writer=csv.DictWriter(f,fieldnames=asdict(p).keys())
                    writer.writeheader()
                writer.writerow(asdict(p))
                if state=='focus':
                    if not port.focused() or time.perf_counter()-stamp>.045:
                        first=None
                        continue
                    if not valid(p) or p.state!=PAUSE or p.ref>5:
                        raise ValueError('请从开局 F0–5、1 倍速暂停开始')
                    if first is None:first=stamp
                    if stamp-first<.65:continue
                    port.ready()
                    locked=True
                    state='manual'
                    start_sample=p
                    notify('已就绪，手动恢复一次，之后不要操作')
                    continue
                if state=='manual':
                    if stamp-first>25:raise ValueError('等待手动恢复超时')
                    if p.state==PAUSE and p.ref<=5:
                        if p.ref!=start_sample.ref:raise ValueError('开局暂停帧变化，请重新演习')
                        continue
                    if p.state!=RUN or not start_sample.ref<=p.ref<=start_sample.ref+5:
                        raise ValueError('未观察到正常开局恢复')
                    state='start'
                    run_start=stamp
                if state=='start':
                    if stamp-run_start>2.5:raise ValueError('未正常恢复到 1 倍速')
                    if p.state!=RUN:raise ValueError('开局恢复后发生二次暂停')
                    running+=1
                    if p.ref<15:continue
                    if p.ref>21 or not valid(p) or p.state!=RUN:
                        raise ValueError('接管时不在正常开局区间')
                    if running<8 or stamp-run_start<.15 or p.ref-start_sample.ref<10:
                        raise ValueError('开局连续运行采样不足')
                    port.ready()
                    meta['start_confirmed']=dict(ref=p.ref,samples=running)
                    state='track'
                    anchor=(stamp,p.cap)
                    notify('跟踪中，F8 急停')
                if abs((stamp-anchor[0])*1000-(p.cap-anchor[1])/1e6)>75:
                    ctl.stop('clock_divergence');break
                cmd=ctl.feed(p)
                if cmd:
                    if inbox.qsize() or abs(now_ms()-ms(time.perf_counter()))>12:
                        ctl.stop('backlog_or_clock');break
                    issued=ms(time.perf_counter())
                    down=port.tap(cmd,stop,stamp+.035)
                    if down is not None:issued=ms(down)
                    ctl.sent=issued
                    meta['keys'].append(dict(key=cmd,ms=round(issued,3),ref=p.ref))
                    notify(f'已发 {cmd}   F{p.ref}    逐帧 {ctl.count}/6')
                    f.flush()
    except Exception as exc:
        meta['error']=str(exc)
        ctl.stop('error')
    finally:
        done.set()
        if ws:
            try:ws.shutdown()
            except OSError:pass
        if reader:reader.join(.5)
        last=ctl.last
        after=observe(port)
        health=verdict([before,after]) if before and after else 'unknown'
        meta.update(stage=state,phase=ctl.phase,diagnostic=ctl.evidence(),
                    end=dt.datetime.now().astimezone().isoformat(),reason=ctl.reason,
                    last=last.ref if last else None,paused=bool(last and last.state==PAUSE),
                    settled=ctl.reason=='target',pause_ref=ctl.pause_ref,
                    events=ctl.events,health=health,log_directory_samples=[before,after])
        meta['message']=describe(meta)+' · '+{'growth':'日志有增长','unchanged':'日志未增长',
            'unknown':'日志状态未知','size_reset':'日志大小回退','session_changed':'日志会话改变'}[health]
        save_json(folder/'result.json',meta)
    return meta

def gui():
    import tkinter as tk
    from tkinter import ttk
    from f06d2_win import Windows,elevated
    root=tk.Tk()
    root.title('F06-D2 v1.0  /  '+('管理员' if elevated() else '普通权限'))
    root.configure(bg='#102136')
    root.resizable(False,False)
    stop=threading.Event()
    messages=queue.Queue()
    busy=False
    def label(txt,size=11,color='#eff6ff'):
        w=tk.Label(root,text=txt,font=('Microsoft YaHei UI',size),bg='#102136',fg=color,
                   wraplength=490,anchor='w',justify='left')
        w.pack(padx=20,pady=7,fill='x')
        return w
    label('F06-D2   /   F145 连续演习',15,'#66edde')
    label('限演习，1 倍速开局暂停。请先开 AFA 和费用尺。\\n准备完成后切回游戏，等 2 秒，手动恢复一次。'.replace('\\n','\n'))
    label('只会发一次 F 和最多 6 次 R。完成后不自动恢复。\\n按住 F8 或切出游戏可停止发键，必要时请手动暂停。'.replace('\\n','\n'),11,'#ffd598')
    bar=tk.Frame(root,bg='#102136')
    bar.pack(fill='x',padx=20,pady=5)
    target=tk.StringVar(value='145')
    delay=tk.StringVar(value='420')
    choices=[]
    for title,var,vals in [('目标帧',target,['145']),('最小间隔 ms',delay,['420'])]:
        tk.Label(bar,text=title,bg='#102136',fg='white').pack(side='left')
        sel=ttk.Combobox(bar,textvariable=var,values=vals,state='readonly',width=7)
        sel.pack(side='left',padx=8)
        choices.append(sel)
    authorized=tk.BooleanVar()
    ttk.Checkbutton(root,text='允许本轮在游戏前台发送 F 和 R',variable=authorized).pack(pady=6)
    status=label('等待手动启动，首轮请保留 F145 / 420 ms',11,'#69ecde')
    note=label('仅按费用尺确认 · 日志只查目录 · 每局单独授权',10)
    totals=label('本窗口   0 局完成   /   0 局命中',10,'#66edde')
    runs=hits=0
    session=dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    def worker(t,g):
        folder=ROOT/'experiments'/dt.datetime.now().strftime('F06D2-%Y%m%d-%H%M%S-%f')
        try:
            from f06d2_win import single_trial
            with single_trial():
                port=Windows()
                port.session=session
                if stop.is_set():raise ValueError('已取消')
                result=run(folder,port,t,g,stop,lambda text:messages.put(('info',text,'')))
            title='已稳定停在目标帧' if result['settled'] else '已停止，请核对游戏状态'
            messages.put(('hit' if result['settled'] else 'done',title+'   '+('F'+str(result['last']) if result['last'] is not None else '未接管'),folder.name+'   '+result['message']))
        except Exception as exc:messages.put(('end','未完成',str(exc)))
    def start():
        nonlocal busy
        if busy:return
        if not authorized.get():
            status.configure(text='请先确认本轮输入授权')
            return
        busy=True
        for sel in choices:sel.configure(state='disabled')
        stop.clear()
        authorized.set(False)
        startbutton.configure(state='disabled')
        status.configure(text='正在检查进程与窗口，请保持开局暂停')
        note.configure(text='不要操作复刻器或其他自动化工具。')
        threading.Thread(target=worker,args=(int(target.get()),int(delay.get()))).start()
    def poll():
        nonlocal busy,runs,hits
        while not messages.empty():
            kind,text,extra=messages.get()
            status.configure(text=text)
            if kind in ('hit','done'):
                runs+=1
                hits+=int(kind=='hit')
                totals.configure(text=f'本窗口   {runs} 局完成   /   {hits} 局命中')
            if kind in ('end','hit','done'):
                busy=False
                for sel in choices:sel.configure(state='readonly')
                authorized.set(False)
                note.configure(text=extra)
                startbutton.configure(state='normal')
        root.after(80,poll)
    def close():
        if busy:
            stop.set()
            status.configure(text='正在停止并保存')
        else:root.destroy()
    buttons=tk.Frame(root,bg='#102136')
    buttons.pack(fill='x',padx=20,pady=14)
    startbutton=ttk.Button(buttons,text='准备本轮',command=start)
    startbutton.pack(side='left')
    ttk.Button(buttons,text='停止 / 退出',command=close).pack(side='right')
    root.protocol('WM_DELETE_WINDOW',close)
    root.after(80,poll)
    root.mainloop()

if __name__=='__main__':gui()
