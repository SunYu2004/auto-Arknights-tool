"""One-shot preflight. No game inputs, API commands, changes or process control."""
import ctypes
import json
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT/"vendor"))
import websocket

def processes():
    command = ("Get-Process -Name ruler-app,repl-app,AFA,Arknights -ErrorAction SilentlyContinue | "
               "Select-Object ProcessName,Id,@{n='window';e={$_.MainWindowHandle.ToInt64()}} | "
               "ConvertTo-Json -Compress")
    result = subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",command],
                            capture_output=True, timeout=12)
    raw=result.stdout.strip()
    records=json.loads(raw) if raw else []
    return records if isinstance(records,list) else [records]

def tcp(lines):
    target="127.0.0.1:2606"
    owners=set()
    peers=set()
    clients={}
    for line in lines.splitlines():
        x=line.split()
        if len(x)!=5 or x[0]!="TCP":
            continue
        if x[1]==target and x[3]=="LISTENING":
            owners.add(int(x[4]))
        if x[1]==target and x[3]=="ESTABLISHED":
            peers.add((x[2],int(x[4])))
        if x[2]==target and x[3]=="ESTABLISHED":
            clients[x[1]]=int(x[4])
    return owners,{clients[addr] for addr,pid in peers if pid in owners and addr in clients}

def snapshot():
    sock=websocket.create_connection("ws://127.0.0.1:2606/",timeout=1.5,http_no_proxy=["127.0.0.1"])
    start=time.monotonic()
    rows=[]
    try:
        while time.monotonic()-start<1.25:
            try:
                r=json.loads(sock.recv())
            except websocket.WebSocketTimeoutException:
                break
            if "frameId" in r:
                rows.append(r)
    finally:
        sock.close(timeout=.25)
    return rows

def run():
    ps=processes()
    def ids(name):
        return {p["Id"] for p in ps if p["ProcessName"].lower()==name}
    rulers=ids("ruler-app")
    replicas=ids("repl-app")
    out=subprocess.check_output(["netstat.exe","-ano","-p","tcp"],timeout=10)
    owners,clients=tcp(out.decode("ascii",errors="replace"))
    user=ctypes.windll.user32
    user.FindWindowW.restype=ctypes.c_void_p
    hwnd=user.FindWindowW("UnityWndClass","明日方舟")
    print("游戏窗口",hwnd," | AFA",sorted(ids("afa")))
    print("费用尺",sorted(rulers)," | 2606 监听进程",sorted(owners))
    print("复刻器",sorted(replicas)," | 连接 2606 的复刻器",sorted(clients & replicas))
    if replicas-clients:
        print("未连接当前尺的复刻器",sorted(replicas-clients),"（可能包含退出未完成的旧实例）")
    if len(rulers)>1:
        print("警告：多份费用尺可能争用端口。不要重复启动。")
    if len(owners)!=1 or not owners.issubset(rulers):
        print("未找到可确认的费用尺监听端口，本次不连接。")
        return
    owner=next(iter(owners))
    logs=ROOT.parent/"CostBarRuler"/"ArknightsCostBarRuler"/"log"
    for pid in sorted(rulers):
        path=next(iter(sorted(logs.glob(f"*_{pid}/app.log"),reverse=True)),None)
        if path:
            text=path.read_text(encoding="utf-8",errors="replace")
            handles=re.findall(r"pipeline connected:.*?hwnd:\s*(\d+)",text)
            if "failed to bind local API listener" in text:
                print(f"PID {pid} 的日志报告端口绑定失败。")
            if handles:
                print(f"PID {pid} 最近捕获窗口 {handles[-1]}")
                if pid==owner and int(handles[-1])!=hwnd:
                    print("警告：提供数据的尺子绑定了其他窗口。仅重置帧数无法修复。")
    if not replicas & clients:
        print("当前没有复刻器连接本地费用尺。")
    rows=snapshot()
    if not rows:
        print("未收到快照。")
        return
    r=rows[-1]
    print(f"收到 {len(rows)} 条快照，截图编号 {rows[0].get('frameId')} → {r.get('frameId')}")
    print("状态",r.get("battleState"),"累计",r.get("totalElapsedFrames"),
          "周期帧",r.get("currentFrame"),"遮挡",r.get("cursorBlocked"))
    print("费用条宽度",r.get("rawPixelWidth"),"校准",r.get("activeProfile"),
          "分辨率",r.get("captureWidth"),r.get("captureHeight"))
    if rows[0].get("frameId")==r.get("frameId"):
        print("没有观测到新截图。先还原游戏窗口，确认画面有变化，再复查。")
    elif r.get("battleState")=="not_in_battle":
        print("采集在更新。编队或主界面出现 not_in_battle 属于正常现象。")
    elif r.get("cursorBlocked"):
        print("请先将鼠标移离费用条。")
    elif r.get("currentFrame") is None or not r.get("isRunning"):
        print("有新截图，但费用帧无效。请检查费用条、暂停菜单或满费状态。")
    elif r.get("battleState")=="1x_paused" and r.get("totalElapsedFrames")==0:
        print("检测到有效的 1 倍速 F0 暂停。")
    else:
        print("采集在更新。严格复刻请从新战斗 F0 暂停开始。")

if __name__=="__main__":
    print("AFO 连接检查  ·  只读，完成后断开检测连接")
    try:
        run()
    except Exception as error:
        print("检测未完成：",error)
        sys.exit(1)
