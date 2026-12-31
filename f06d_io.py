"""Windows-only synthetic file experiment. Never open an actual AFA file."""
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime
from collections import Counter
import ctypes as C, os, time, threading, json
from f06_observer import Tail
ROOT=Path(__file__).resolve().parent
k=C.WinDLL('kernel32',use_last_error=True)
H=C.c_void_p
D=C.c_uint32
k.CreateFileW.argtypes=[C.c_wchar_p,D,D,H,D,D,H]
k.CreateFileW.restype=H
k.CloseHandle.argtypes=[H]
k.SetFilePointerEx.argtypes=[H,C.c_longlong,H,D]
k.WriteFile.argtypes=[H,C.c_char_p,D,C.POINTER(D),H]

def append(path):
    # TextIO APPEND, OPEN_ALWAYS, no FILE_SHARE flags.
    h=k.CreateFileW(str(path),0xc0000000,0,None,4,0,None)
    if h==H(-1).value:return C.get_last_error()
    try:
        n=D()
        if not k.SetFilePointerEx(h,0,None,2):raise C.WinError(C.get_last_error())
        if not k.WriteFile(h,b'x\n',2,C.byref(n),None) or n.value!=2:raise C.WinError(C.get_last_error())
    finally:k.CloseHandle(h)
    return 0

def race(root,mode,seconds=5):
    p=root/(mode+'.txt')
    p.write_bytes(b'x'*24000+b'\n')
    tail=Tail(p)
    finished=threading.Event()
    reads=Counter()
    def reader():
        deadline=time.perf_counter()
        while not finished.is_set():
            try:
                if mode=='tail':tail.update()
                if mode=='directory':
                    with os.scandir(root) as it:
                        next(e for e in it if e.name==p.name).stat().st_size
                if mode=='full':p.read_text(encoding='utf8')
                reads['ok']+=1
            except OSError as ex:reads[str(ex.winerror)]+=1
            deadline+=1/60
            finished.wait(max(0,deadline-time.perf_counter()))
    t=threading.Thread(target=reader) if mode!='baseline' else None
    if t:t.start()
    writes=Counter()
    end=time.perf_counter()+seconds
    try:
        while time.perf_counter()<end:
            writes[str(append(p))]+=1
            time.sleep(.00045)
    finally:
        finished.set()
        if t:t.join()
    if p.stat().st_size!=24001+2*writes['0']:raise RuntimeError('size')
    return dict(writer=dict(writes),reader=dict(reads))

def run():
    out=ROOT/'experiments'/datetime.now().strftime('F06D-io-%Y%m%d-%H%M%S-%f')
    out.mkdir()
    with TemporaryDirectory(dir=out) as temp:
        root=Path(temp)
        p=root/'forced.txt'
        p.write_bytes(b'test\n')
        with p.open('rb') as f:
            f.read()
            blocked=[append(p) for _ in range(100)]
        clear=[append(p) for _ in range(100)]
        data=dict(overlap=dict(Counter(blocked)),released=dict(Counter(clear)))
        if set(blocked)!={32} or set(clear)!={0}:raise RuntimeError(data)
        for mode in ('baseline','directory','tail','full'):
            data[mode]=race(root,mode)
    (out/'summary.json').write_text(json.dumps(data,indent=2),encoding='utf8')
    print(out,data)
if __name__=='__main__':run()
