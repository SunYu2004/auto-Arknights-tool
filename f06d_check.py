"""D0: observe only Windows directory entries. No log file opens, input or IPC."""
from pathlib import Path
from datetime import datetime
import os,json,re,time
BASE=Path(__file__).resolve().parent
LOGS=Path(os.environ['APPDATA'])/'ArknightsFrameAssistant'/'PC'/'logs'

def snapshot(path):
    # Windows DirEntry.stat(follow_symlinks=False) uses directory enumeration data.
    rows=[]
    with os.scandir(path) as it:
        for e in it:
            if not re.fullmatch(r'afa-\d{8}-\d{6}-\d+-\d+\.log',e.name):continue
            s=e.stat(follow_symlinks=False)
            if getattr(s,'st_file_attributes',0)&0x400:continue
            rows.append((e.name,s.st_size,s.st_mtime_ns))
    if not rows:raise ValueError('未找到 AFA 普通日志目录项')
    return max(rows)

def verdict(rows):
    if len({r[0] for r in rows})!=1:return 'session_changed'
    if any(b[1]<a[1] for a,b in zip(rows,rows[1:])):return 'size_reset'
    return 'growth' if rows[-1][1]>rows[0][1] else 'unchanged'

def main():
    if os.name!='nt':raise OSError('仅适用于 Windows')
    print('F06-D0  只观察目录信息，不打开日志，不发键。')
    print('无需进入关卡。开始后切到游戏，再切回本窗口，重复两次。')
    input('保持 AFA 当前状态，按回车开始 20 秒观察。')
    start=datetime.now()
    t=time.monotonic()
    rows=[]
    for i in range(81):
        time.sleep(max(0,t+i*.25-time.monotonic()))
        sample=snapshot(LOGS)
        if not rows or sample!=rows[-1][:3]:print(f'{i/4:4.1f}s  {sample[0]}   {sample[1]} 字节',flush=True)
        rows.append((*sample,round(time.monotonic()-t,3)))
    status=verdict(rows)
    folder=BASE/'experiments'/start.strftime('F06D-check-%Y%m%d-%H%M%S-%f')
    folder.mkdir()
    (folder/'summary.json').write_text(json.dumps(dict(status=status,start=start.isoformat(),
           fields=['file','bytes','mtime_ns','elapsed_s'],rows=rows),indent=2),encoding='utf8')
    print({'growth':'检测到日志增长，具体动作未核实','unchanged':'未见增长，仅凭此不能判定故障',
           'session_changed':'日志会话改变，本次无效','size_reset':'文件长度回退，本次无效'}[status])
    print(folder.name)
if __name__=='__main__':main()
