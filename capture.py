"""Capture exactly one Unity game window. Only copied HUD patches leave the callback."""
import csv
import ctypes as ct
from ctypes import wintypes as wt
import queue
import threading
import time
from collections import deque

import cv2
import numpy as np
from windows_capture import WindowsCapture

PERF = time.perf_counter_ns
NS = 10**9
# Coordinates in a 1920 x 1080 client. Right HUD, skill marker, cost digits + bar.
BOXES = [(1500, 0, 1920, 144), (887, 106, 1307, 306), (1500, 695, 1920, 919)]


def game():
    u = ct.windll.user32
    u.FindWindowW.restype = wt.HWND
    u.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    hwnd = u.FindWindowW("UnityWndClass", "明日方舟")
    if not hwnd:
        raise RuntimeError("没有找到标题为「明日方舟」的 Unity 游戏窗口")
    client = wt.RECT()
    h = wt.HWND(hwnd)
    if not u.GetClientRect(h, ct.byref(client)) or u.IsIconic(h):
        raise RuntimeError("请还原游戏窗口")
    if (client.right, client.bottom) != (1920, 1080):
        raise RuntimeError(f"客户区为 {client.right}×{client.bottom}，第一版要求 1920×1080")
    p = wt.POINT()
    rect = wt.RECT()
    if not u.ClientToScreen(h, ct.byref(p)):
        raise RuntimeError("无法获取客户区位置")
    if ct.windll.dwmapi.DwmGetWindowAttribute(h, 9, ct.byref(rect), ct.sizeof(rect)):
        raise RuntimeError("无法获取窗口边界")
    return hwnd, (p.x-rect.left, p.y-rect.top, rect.right-rect.left, rect.bottom-rect.top)


def patches(buffer, geometry):
    h, w = buffer.shape[:2]
    x, y, ww, hh = geometry
    if (w, h) == (1920, 1080):
        x = y = 0
    elif (w, h) != (ww, hh) or x < 0 or y < 0 or x+1920 > w or y+1080 > h:
        raise ValueError(f"窗口捕获尺寸 {w}×{h} 与客户区不匹配，请固定窗口后重试")
    # Copy out of the native WGC buffer exactly once for each selected patch.
    result = np.empty((568, 420, 3), np.uint8)
    pos = 0
    for l, a, r, b in BOXES:
        cv2.cvtColor(buffer[y+a:y+b, x+l:x+r], cv2.COLOR_BGRA2BGR,
                     dst=result[pos:pos+b-a])
        pos += b-a
    return result


class Camera:
    def __init__(self):
        self.control = self.target = self.last = self.preview = self.native = None
        self.error = ""
        self.guard = threading.Lock()
        self.count = 0

    def start(self):
        hwnd, geometry = game()
        self.native = WindowsCapture(window_hwnd=hwnd, cursor_capture=False)
        cv2.setNumThreads(1)

        @self.native.event
        def on_frame_arrived(frame, capture_control):
            now = PERF()
            try:
                with self.guard:
                    sink = self.target
                    if sink:
                        if not sink.select(now):
                            return
                    elif self.last and now-self.last < 250_000_000:
                        return
                    img = patches(frame.frame_buffer, geometry)
                    self.last = now
                    self.preview = img
                    self.count += 1
                    if sink:
                        sink.enqueue(now, frame.timespan, img)
            except Exception as exc:
                self.error = str(exc)
                capture_control.stop()

        @self.native.event
        def on_closed():
            self.error = self.error or "游戏窗口捕获已结束"

        self.control = self.native.start_free_threaded()

    def attach(self, sink):
        with self.guard:
            self.target = sink

    def stop(self):
        self.attach(None)
        if self.control:
            self.control.stop()


class Evidence:
    """Sample before copying. Independent bounded encoding and disk workers."""
    def __init__(self, folder):
        self.root = folder/"screenshots"
        self.root.mkdir()
        self.q = queue.Queue(maxsize=64)
        self.disk = queue.Queue(maxsize=128)
        self.dropped = self.saved = self.seen = self.skipped = 0
        self.peak = self.peak_disk = self.black = self.encoded = 0
        self.encode_ns = self.max_lag = 0
        self.error = ""
        self.ref = 0
        self.trigger_ns = 0
        self.next_due = self.interval = 0
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.thread = threading.Thread(target=self._encode, daemon=True)
        self.writer.start()
        self.thread.start()

    def trigger(self, now):
        if not self.trigger_ns:
            self.trigger_ns = now

    def select(self, now):
        self.seen += 1
        age = now-self.trigger_ns if self.trigger_ns else None
        if age is not None:
            hz = 60 if age < NS else 30 if age <= 10*NS else 5
        else:
            hz = 2 if self.ref < 3250 else 30 if self.ref < 3890 else 60
        period = NS//hz
        if self.interval != period:
            self.next_due, self.interval = now, period
        # Accommodate WGC jitter without accumulating a half-rate bias.
        if now + 2_000_000 < self.next_due:
            self.skipped += 1
            return False
        self.next_due = max(self.next_due+period, now+period-5_000_000)
        return True

    def offer(self, now, tick, img, *, offline=False):
        if self.select(now):
            self.enqueue(now, tick, img, offline=offline)

    def enqueue(self, now, tick, img, *, offline=False):
        try:
            self.q.put((now, tick, img, PERF(), self.ref), block=offline,
                       timeout=5 if offline else None)
            self.peak = max(self.peak, self.q.qsize())
        except queue.Full:
            self.dropped += 1

    def close(self):
        self.q.put(None)
        self.thread.join()
        self.writer.join()

    def _encode(self):
        ring = deque()
        sparse = -NS
        def flush_ring():
            if self.trigger_ns and ring:
                self.disk.put(list(ring))
                ring.clear()

        while True:
            item = self.q.get()
            if item is None:
                break
            if self.error:
                continue
            try:
                now, tick, img, queued, ref = item
                start = PERF()
                self.max_lag = max(self.max_lag, start-queued)
                self.black += int(not img[344:].any())
                ok, data = cv2.imencode(".png", img)
                if not ok:
                    raise IOError("局部截图编码失败")
                self.encoded += 1
                self.encode_ns += PERF()-start
                # The trigger may arrive while the encoder is backlogged.
                # The writer handles the pre-trigger batch without blocking WGC.
                while ring and ring[0][0] < now-10*NS:
                    ring.popleft()
                flush_ring()
                if self.trigger_ns or ref < 3250 or now-sparse >= 500_000_000:
                    dense = int(bool(self.trigger_ns and now <= self.trigger_ns+10*NS))
                    self.disk.put([(now, tick, data, dense)])
                    sparse = now
                else:
                    ring.append((now, tick, data, 1))
                self.peak_disk = max(self.peak_disk, self.disk.qsize())
            except Exception as exc:
                self.error = str(exc)
        flush_ring()
        self.disk.put(None)

    def _write(self):
        finished = False
        try:
            with (self.root.parent/"images.csv").open("w", encoding="utf8", newline="") as f:
                out = csv.writer(f)
                out.writerow(["rx_ns","wgc_ticks","file","dense"])
                while True:
                    batch = self.disk.get()
                    if batch is None:
                        finished = True
                        return
                    for now, tick, data, dense in batch:
                        name = f"{now}.png"
                        (self.root/name).write_bytes(data)
                        out.writerow([now, tick, "screenshots/"+name, dense])
                        self.saved += 1
                        if self.saved % 60 == 0:
                            f.flush()
        except Exception as exc:
            self.error = str(exc)
            # Always consume the sentinel, even on disk errors.
            while not finished and self.disk.get() is not None:
                pass
