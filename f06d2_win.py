"""Windows adapter for an explicitly armed, single F06-D2 rehearsal only."""
import ctypes as C
import re, subprocess, time
from pathlib import Path
from health_check import processes,tcp
from f06_observer import ROOT,config,BINDINGS

class KEY(C.Structure):
    _fields_=[('vk',C.c_ushort),('scan',C.c_ushort),('flags',C.c_uint32),('time',C.c_uint32),('extra',C.c_size_t)]
class Payload(C.Union):
    _fields_=[('keyboard',KEY),('padding',C.c_byte*(32 if C.sizeof(C.c_void_p)==8 else 24))]
class INPUT(C.Structure):
    _fields_=[('kind',C.c_uint32),('data',Payload)]
def packet(key,scan,up):
    if key not in ('F','R'):raise ValueError('非实验按键')
    return INPUT(1,Payload(keyboard=KEY(ord(key),scan,2 if up else 0,0,0)))

def find_setup(ps,owners,clients):
    def ids(n):return [int(p['Id']) for p in ps if p['ProcessName'].lower()==n]
    if len(ids('arknights'))!=1 or len(ids('afa'))!=1 or len(ids('ruler-app'))!=1:
        raise ValueError('需各一份游戏、AFA、费用尺')
    if owners!=set(ids('ruler-app')):raise ValueError('费用尺端口与进程不匹配')
    if clients.intersection(ids('repl-app')):raise ValueError('复刻器仍连着当前费用尺')
    return ids('arknights')[0],ids('afa')[0],ids('ruler-app')[0]

def recent_binding(path):
    content=path.read_text(encoding='utf8',errors='replace')
    matches=re.findall(r'pipeline connected:.*?hwnd:\s*(\d+)',content)
    return int(matches[-1]) if matches else None

def elevated():
    return bool(C.windll.shell32.IsUserAnAdmin())

def alive(pid):
    k=C.WinDLL('kernel32',use_last_error=True)
    k.OpenProcess.restype=C.c_void_p
    k.WaitForSingleObject.argtypes=[C.c_void_p,C.c_uint32]
    k.CloseHandle.argtypes=[C.c_void_p]
    h=k.OpenProcess(0x100000,False,pid) # SYNCHRONIZE only
    if not h:return False
    try:return k.WaitForSingleObject(h,0)==258
    finally:k.CloseHandle(h)

class Windows:
    def __init__(self):
        self.u=C.WinDLL('user32',use_last_error=True)
        self.u.GetForegroundWindow.restype=C.c_void_p
        self.u.FindWindowW.restype=C.c_void_p
        self.u.GetWindowThreadProcessId.argtypes=(C.c_void_p,C.POINTER(C.c_uint32))
        self.u.SendInput.argtypes=(C.c_uint,C.POINTER(INPUT),C.c_int)
        self.u.GetAsyncKeyState.restype=C.c_short
        ps=processes()
        lines=subprocess.check_output(['netstat.exe','-ano','-p','tcp'],timeout=6,
                    creationflags=subprocess.CREATE_NO_WINDOW).decode('ascii','ignore')
        self.pid,self.afa,self.ruler=find_setup(ps,*tcp(lines))
        self.hwnd=self.u.FindWindowW('UnityWndClass','明日方舟')
        if not self.hwnd or self.owner()!=self.pid:raise ValueError('未找到匹配的明日方舟窗口')
        if not elevated():raise ValueError('请右键 F06-D2.cmd 以管理员身份运行，与 AFA 保持一致')
        folder=ROOT.parent/'CostBarRuler'/'ArknightsCostBarRuler'/'log'
        self.rlog=max(folder.glob(f'*_{self.ruler}/app.log'),default=None)
        self.revalidate()

    def owner(self):
        pid=C.c_uint32()
        self.u.GetWindowThreadProcessId(self.hwnd,C.byref(pid))
        return pid.value

    def revalidate(self):
        if not self.rlog or recent_binding(self.rlog)!=self.hwnd:
            raise ValueError('费用尺没有绑定当前游戏窗口')
        if config()!=BINDINGS:
            raise ValueError('请核对 AFA 30ms、F、R、Space 配置')

    def focused(self):
        return self.u.GetForegroundWindow()==self.hwnd and self.owner()==self.pid

    def held(self,k):
        return bool(self.u.GetAsyncKeyState(k)&0x8000)

    def emergency(self):
        return self.held(0x77) # F8

    def ready(self):
        self.revalidate()
        if not self.focused() or not alive(self.afa) or not alive(self.ruler):
            raise ValueError('前台窗口或 AFA、费用尺进程失效')

    def interference(self):
        return any(self.held(v) for v in (1,2,16,17,18,32,70,82,91,92))

    def send(self,key,up):
        item=packet(key,self.u.MapVirtualKeyW(ord(key),0),up)
        if self.u.SendInput(1,C.byref(item),C.sizeof(INPUT))!=1:
            raise OSError('按键发送失败，请手动确认游戏状态和窗口权限')

    def tap(self,key,stop,deadline):
        if key not in ('F','R'):raise ValueError('非实验按键')
        self.ready()
        if any(self.held(k) for k in (1,2,16,17,18,32,70,82,91,92)):
            raise ValueError('操作键或修饰键仍按下')
        if stop.is_set() or self.emergency() or not self.focused() or time.perf_counter()>deadline:
            raise ValueError('已急停、焦点改变或观测过期')
        # Only a corresponding key-up is allowed after loss of focus.
        self.send(key,False)
        try:
            down=time.perf_counter()
            end=down+.050
            while time.perf_counter()<end:
                if stop.is_set() or self.emergency() or not self.focused():
                    stop.set()
                    break
                time.sleep(.002)
        finally:
            self.send(key,True)
        return down

from contextlib import contextmanager
@contextmanager
def single_trial():
    k=C.WinDLL('kernel32',use_last_error=True)
    k.CreateMutexW.restype=C.c_void_p
    k.CreateMutexW.argtypes=[C.c_void_p,C.c_int,C.c_wchar_p]
    k.CloseHandle.argtypes=[C.c_void_p]
    C.set_last_error(0)
    handle=k.CreateMutexW(None,False,'Local\\FrameObserverF06C_Trial')
    code=C.get_last_error()
    if not handle:raise ValueError('无法确认只有一次实验')
    try:
        if code==183:raise ValueError('另一份 F06-C 或 D2 正在运行本轮实验')
        yield
    finally:k.CloseHandle(handle)
