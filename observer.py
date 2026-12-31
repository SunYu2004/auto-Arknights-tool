"""AFO live recorder. Passive after the WebSocket handshake. No polling or history requests."""
import argparse
import ctypes
import datetime as dt
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT/"vendor"))
import websocket
from engine import SPEED, Tracker, NS, valid_sample, usable, replay

URL = "ws://127.0.0.1:2606/"
LOG = ROOT.parent/"OperationReplicator"/"replicator.log"
PERF = time.perf_counter_ns


def stamp():
    return dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


def decode(data):
    obj = json.loads(data)
    if not isinstance(obj, dict):
        return "ignore", {}
    if obj.get("type") == "snapshot":
        return "live", obj["payload"]
    if obj.get("type") == "frame":
        return "history", obj
    if "frameId" in obj:
        return "live", obj
    return "ignore", obj


class Session:
    def __init__(self, root, camera=None, log=LOG):
        self.path = root/dt.datetime.now().strftime("F01-F02-%Y%m%d-%H%M%S-%f")
        self.path.mkdir(parents=True)
        self.tracker = Tracker()
        self.log = log
        self.initial_size = None
        self.meta = dict(start=stamp(), origin_ns=PERF(), source=URL,
                         mode="live", version="0.2", camera=bool(camera),
                         profile="capture" if camera else "stream", protocol="passive", note="6-2 双人，安全参考上限 F3850")
        try:
            self.initial_size = log.stat().st_size
        except OSError:
            pass
        self.save_meta()
        self.out = (self.path/"raw_snapshots.jsonl").open("w", encoding="utf8")
        self.last_flush = self.lines = 0
        self.health = []
        self.last_health = 0
        self.img = None
        if camera:
            from capture import Evidence
            self.img = Evidence(self.path)
            camera.attach(self.img)

    def save_meta(self):
        (self.path/"metadata.json").write_text(json.dumps(
            self.meta, ensure_ascii=False, indent=2), encoding="utf8")

    def feed(self, rx, kind, s):
        self.lines += 1
        self.out.write(json.dumps(dict(kind=kind, rx_ns=rx, snapshot=s),
                                  separators=(",", ":"), ensure_ascii=False)+"\n")
        if rx - self.last_flush >= NS:
            self.out.flush()
            self.last_flush = rx
        if kind == "live":
            r = self.tracker.add(rx, s, self.lines)
            if self.img and r:
                self.img.ref = r["ref"]
                if self.tracker.fault:
                    self.img.trigger(rx)
            if r and rx - self.last_health >= NS:
                self.last_health = rx
                img = self.img
                self.health.append(dict(rx_ns=rx, frame_id=r["frame_id"], ref=r["ref"],
                    missing_ids=r["missing"], transport_gaps=r["transport"],
                    encoder_queue=img.q.qsize() if img else 0, disk_queue=img.disk.qsize() if img else 0,
                    selected=img.seen-img.skipped if img else 0,
                    dropped=img.dropped if img else 0, saved=img.saved if img else 0,
                    process_cpu_s=round(time.process_time(),4)))
            return r

    def finish(self, reason, camera_error=""):
        self.out.close()
        self.meta.update(end=stamp(), reason=reason, camera_error=camera_error)
        if self.health:
            from engine import save_csv
            save_csv(self.path/"health.csv", self.health)
        try:
            if self.initial_size is not None:
                with self.log.open("rb") as f:
                    if f.seek(0, 2) < self.initial_size:
                        self.meta["log_warning"] = "复刻器日志被截断"
                    else:
                        f.seek(self.initial_size)
                        (self.path/"replicator.log").write_bytes(f.read())
        except OSError as exc:
            self.meta["log_warning"] = str(exc)
        if self.img:
            self.img.close()
            self.meta.update(saved=self.img.saved, dropped=self.img.dropped,
                             black_cost_patches=self.img.black, received_images=self.img.seen,
                             skipped_images=self.img.skipped, encoded=self.img.encoded,
                             queue_peak=self.img.peak, disk_queue_peak=self.img.peak_disk,
                             max_queue_ms=round(self.img.max_lag/1e6, 2),
                             encoding_ms=round(self.img.encode_ns/1e6, 2),
                             camera_error=self.img.error or camera_error)
        self.save_meta()
        replay(self.path)


class Monitor:
    def __init__(self, root, camera=None, log=LOG):
        self.root, self.camera, self.log = root, camera, log
        self.stop = threading.Event()
        self.session = self.row = self.latest = self.last_file = None
        self.connected = self.armed = False
        self.error = self.result = ""
        self.info = "正在连接费用尺"
        self.last_live = self.received = 0
        self.last_battle = None
        self.rearm = True
        self.previous = None
        self.jobs = queue.Queue()
        self.saver = threading.Thread(target=self.process, daemon=True)
        self.reader = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.saver.start()
        self.reader.start()

    def process(self):
        while True:
            item = self.jobs.get()
            if item is None:
                return
            session, reason, err = item
            try:
                session.finish(reason, err)
                self.last_file = session.path/"report.html"
                self.result = "报告已生成  " + session.path.name
            except Exception as exc:
                self.error = f"分析未完成 {exc}，请保留原始数据"

    def finish(self, reason):
        if not self.session:
            return
        err = ""
        if self.camera:
            self.camera.attach(None)
            err = self.camera.error
        self.jobs.put((self.session, reason, err))
        self.result = "正在保存并分析 " + self.session.path.name
        self.session = None
        self.rearm = False
        self.info = reason
        self.row = None

    def incoming(self, rx, kind, s):
        if kind != "live":
            if self.session and kind == "history":
                self.session.feed(rx, kind, s)
            return
        self.latest = s
        if s.get("apiVersion") != 2:
            raise ValueError("仅支持费用尺 API v2")
        if not valid_sample(s):
            return
        if self.previous != s["frameId"]:
            self.last_live = rx
            self.received += 1
        self.previous = s["frameId"]
        state, ref = s.get("battleState"), s["totalElapsedFrames"]
        if not self.armed:
            self.finish("已停止记录")
            return
        if state == "battle_begin":
            self.finish("识别到下一局标题")
            self.rearm = True
        if state in SPEED:
            self.last_battle = rx
        if self.session:
            t = self.session.tracker
            if (ref < t.last_ref or s["frameId"] < t.last_id or
                    s["captureTimestampNs"] < t.clock.prev[1]):
                self.finish("时钟或帧号重置，已分段")
                self.rearm = True
            elif rx - self.last_battle > 6*NS:
                self.finish("离开战斗超过 6 秒")
                self.rearm = True
        if not self.session:
            if not (self.rearm and state in SPEED and usable(s) and 0 <= ref <= 120):
                return
            self.session = Session(self.root, self.camera, self.log)
            self.info = "记录中"
        row = self.session.feed(rx, kind, s)
        if row:
            self.row = row

    def read(self, sock):
        self.connected = True
        self.info = "费用尺已连接"
        while not self.stop.is_set():
            if not self.armed:
                self.finish("已停止记录")
            now = PERF()
            if self.session and now-self.last_live > 8*NS:
                self.finish("截图超过 8 秒未更新，已保留此前数据")
            try:
                data = sock.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not data:
                raise ConnectionError("连接关闭")
            rx = PERF()
            kind, s = decode(data)
            self.incoming(rx, kind, s)

    def run(self):
        try:
            while not self.stop.is_set():
                sock = None
                try:
                    sock = websocket.create_connection(URL, timeout=.4, http_no_proxy=["127.0.0.1"])
                    self.read(sock)
                except (OSError, websocket.WebSocketException, ConnectionError) as exc:
                    self.info = f"连接中断，重试中 {exc}"
                    self.finish("连接中断，未跨断点计时")
                    self.rearm = True
                finally:
                    self.connected = False
                    if sock:
                        sock.close(timeout=.2)
                self.stop.wait(1)
        except Exception as exc:
            self.error = f"采集停止 {exc}"
        finally:
            self.finish("已结束本次采集")
            self.jobs.put(None)


def gui(stream_only=False):
    import tkinter as tk
    from tkinter import ttk, messagebox
    if not stream_only:
        from capture import Camera
        import cv2
    ct = ctypes.windll.user32
    ct.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    ui = tk.Tk()
    ui.title("Frame Observer 0.2   /   F01 + F02")
    ui.configure(bg="#102138")
    ui.resizable(False, False)
    camera = None
    if not stream_only:
        camera = Camera()
        try:
            camera.start()
        except Exception as exc:
            camera.error = str(exc)
    monitor = Monitor(ROOT/"experiments", camera)
    monitor.start()
    left = tk.Frame(ui, bg="#102138", padx=24, pady=18)
    left.grid(column=0, row=0, sticky="n")
    def label(size=11, color="#dce7f5", font="Microsoft YaHei UI"):
        obj = tk.Label(left, bg="#102138", fg=color, justify="left", anchor="w",
                       font=(font, size), wraplength=445)
        obj.pack(fill="x", pady=4)
        return obj
    label(10, "#6ddfc7").config(text="6-2    |    仅被动接收 · 无截图" if stream_only else "6-2    |    被动接收 + 局部截图")
    status = label(18, "white")
    title = label()
    reading = label(12, "#e3edff")
    clock = label(12, "#82e3d0")
    extra = label(10)
    preview = label()
    prompt = label(10, "#ffc67e")
    result = label(10, "#9ac3ff")
    bar = tk.Frame(left, bg="#102138")
    bar.pack(fill="x", pady=10)
    def toggle():
        if monitor.armed:
            monitor.armed = False
            return
        if not monitor.connected:
            messagebox.showwarning("暂时无法记录", "请先确认费用尺已启动并连接。")
            return
        if camera and (not camera.last or camera.error or PERF()-camera.last > 2*NS):
            messagebox.showwarning("暂时无法记录", "请检查费用尺连接和局部画面。窗口捕获失败时请恢复游戏窗口后重开观测器。")
            return
        if camera and not camera.preview[344:].any():
            messagebox.showwarning("检查预览", "费用区域全黑，请让游戏客户区完整位于屏幕内。")
            return
        monitor.rearm = True
        monitor.armed = True
    button = ttk.Button(bar, text="开始监听", command=toggle)
    button.pack(side="left")
    report = ttk.Button(bar, text="打开报告", command=lambda: os.startfile(monitor.last_file))
    report.pack(side="left", padx=6)
    def close():
        if monitor.session and not messagebox.askyesno("结束记录", "结束本局并在保存报告后退出？"):
            return
        monitor.stop.set()
        button.configure(state="disabled")
        ui.protocol("WM_DELETE_WINDOW", lambda: None)
        def wait():
            if monitor.reader.is_alive() or monitor.saver.is_alive():
                ui.after(200, wait)
                return
            try:
                if camera:
                    camera.stop()
            finally:
                ui.destroy()
        wait()
    ttk.Button(bar, text="保存并退出", command=close).pack(side="right")
    ui.protocol("WM_DELETE_WINDOW", close)
    prev = [PERF(), 0, 0]
    def update():
        now = PERF()
        s = monitor.latest or {}
        ses, r = monitor.session, monitor.row
        cam_ok = camera and camera.last and now-camera.last < 2*NS and not camera.error
        button.configure(text="停止并分析" if monitor.armed else "开始监听")
        report.configure(state="normal" if monitor.last_file else "disabled")
        status.config(text="正在收尾" if monitor.stop.is_set() else "正在记录" if ses
                      else "等待新战斗 F0–120" if monitor.armed else "准备检查")
        title.config(text=f"费用尺  {'已连接' if monitor.connected else '等待连接'}     " +
                     ("已关闭窗口捕获" if not camera else "窗口有画面" if cam_ok else "无新画面"))
        reading.config(text=f"{s.get('battleState') or '—'}     参考 F{s.get('totalElapsedFrames','—')}   "
                       + ("有效" if usable(s) else "读数无效"))
        if r:
            values = "   ".join(f"{k} {r[k]:.1f}" for k in "ABC")
            near = r["near_C"]
            clock.config(text=values+"  (累计增量)\n"+(f"F3750 附近起算   ≈ F{near:.1f}" +
                         ("  有缺口" if r["uncertain"] else "  未校验") if near is not None else "等待续计锚点"))
        else:
            clock.config(text="A 接收时钟    B 截图时钟    C 切换中点")
        if now-prev[0] >= NS:
            elapsed = (now-prev[0])/NS
            count = camera.count if camera else 0
            tip = (f"  选取 {(count-prev[2])/elapsed:.0f} 张/秒   队列丢弃 {ses.img.dropped if ses and ses.img else 0}"
                   if camera else "    无应用层查询")
            extra.config(text=f"新截图编号 {(monitor.received-prev[1])/elapsed:.0f} 次/秒"+tip)
            prev[:] = [now, monitor.received, count]
        if camera and camera.preview is not None:
            data = cv2.resize(camera.preview, (210, 284))
            pic = tk.PhotoImage(data=cv2.imencode(".ppm", data)[1].tobytes(), format="PPM")
            preview.config(image=pic)
            preview.image = pic
        prompt.config(text=monitor.error or (camera and camera.error) or (ses.img.error if ses and ses.img else "") or
                      ("费用尺超过 1 秒无新截图" if ses and now-monitor.last_live > NS else
                       "窗口没有更新，检查是否最小化" if ses and camera and not cam_ok else
                       "费用区域全黑，请检查游戏窗口位置" if ses and camera and camera.preview is not None and not camera.preview[344:].any() else
                       "疑似满费失效，继续记录" if ses and ses.tracker.fault else
                       monitor.info if not monitor.connected else
                       "本轮只观察通信。进入演习前点开始监听。" if stream_only else
                       "核对预览后开始监听。请保持窗口大小，不要最小化游戏。"))
        result.config(text=monitor.result)
        ui.after(250, update)
    update()
    ui.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay", type=Path, help="重新生成已有实验报告")
    parser.add_argument("--check", action="store_true", help="仅离线检查依赖")
    parser.add_argument("--stream-only", action="store_true", help="仅被动接收 WebSocket，不开启 WGC")
    parser.add_argument("--save-baseline", action="store_true", help="仅归档现有复刻器日志")
    args = parser.parse_args()
    if args.check:
        import capture
        import tkinter
        import inspect
        assert "window_hwnd" in inspect.signature(capture.WindowsCapture).parameters
        print("AFO dependencies OK", sys.version.split()[0], websocket.__version__, capture.cv2.__version__)
    elif args.save_baseline:
        from diagnostics import archive
        print(archive(LOG, ROOT/"experiments"))
    elif args.replay:
        if ROOT not in args.replay.resolve().parents:
            parser.error("只处理本工具目录内的实验")
        replay(args.replay.resolve())
        print(args.replay/"report.html")
    else:
        gui(args.stream_only)
