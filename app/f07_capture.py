"""Window capture and cost analysis in one local worker. No network client."""
import ctypes as ct
from datetime import datetime
import json
from pathlib import Path
from f07_paths import APP_DIR
import threading
import time

import f07
from f07_direct import game_settings

ROOT = APP_DIR / "F07"


class Ruler:
    def __init__(self):
        self.lib = ct.CDLL(str(ROOT / "f07_ruler.dll"))
        self.out = ct.create_string_buffer(4096)
        self.lib.f07_open.argtypes = [ct.c_ssize_t, ct.c_char_p, ct.c_double, ct.c_double,
                                      ct.c_void_p, ct.c_size_t]
        self.lib.f07_next.argtypes = [ct.c_void_p, ct.c_size_t, ct.c_uint, ct.c_uint,
                                      ct.c_void_p, ct.c_size_t]
        self.lib.f07_close.argtypes = []
        self.lib.f07_close.restype = None

    def _call(self, fn, *args):
        status = fn(*args, self.out, len(self.out))
        if status < 0:
            raise RuntimeError(self.out.value.decode("utf8", "replace"))
        return json.loads(self.out.value) if status else None

    def open(self, hwnd, ui, cursor):
        cal = (ROOT / "calibration.json").read_bytes()
        return self._call(self.lib.f07_open, hwnd, cal, ui, cursor)

    def next(self, bgra=None, width=0, height=0):
        return self._call(self.lib.f07_next, bgra, len(bgra) if bgra else 0, width, height)

    def close(self):
        self.lib.f07_close()


class CaptureThread:
    def __init__(self, adapter, snapshot_listener, on_lost, handoff_frame=0):
        self.adapter = adapter
        self.snapshot_listener = snapshot_listener
        self.on_lost = on_lost
        self.handoff_frame = handoff_frame
        self.server = f07.ProxyServer(listen_port=None)
        self.error = ""
        self.info = "等待明日方舟窗口"
        self.needs_restart = False
        self._menu_since = None
        self.hwnd = 0
        self._stop = threading.Event()
        self._restart = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="F07 Capture")

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.5)

    def restart(self):
        self._restart.set()

    def set_handoff_frame(self, value):
        self.handoff_frame = value
        self.server.bridge.clock.handoff_frame = value

    def telemetry(self):
        result = self.server.status_snapshot()
        result["upstream_connected"] = bool(self.hwnd and not self._restart.is_set())
        result["last_event"] = self.error or self.info
        result["needs_restart"] = self.needs_restart
        return result

    def _publish(self, snapshot, log):
        s = self.server
        rx = time.perf_counter_ns()
        _, rec = s.bridge.process_message(json.dumps(snapshot, separators=(",", ":")), rx)
        if rec is None:
            return
        if rec["state"] == "battle_begin":
            self.needs_restart = False
        if rec["state"] == "not_in_battle":
            self._menu_since = self._menu_since or rx
            if rx - self._menu_since >= f07.NOT_IN_BATTLE_RESET_NS:
                self.needs_restart = False
        else:
            self._menu_since = None
        snap = dict(s.bridge.latest_out_snap, estimated=rec["estimated"], rawFrame=rec["raw_frame"],
                    epoch=s.bridge.epoch, clockFault=rec["fault"], sourceHwnd=self.hwnd)
        s.last_raw_frame = rec["raw_frame"]
        s.last_raw_run = bool(rec["raw_run"])
        s.last_estimated = rec["estimated"]
        s.live_state.update(state=rec["state"], sent_frame=rec["sent_frame"], rx_ns=rx)
        s.recent_frame_times.append(rx)
        self.snapshot_listener(snap, rx)
        log.write(json.dumps(rec, separators=(",", ":")) + "\n")
        if rec["fid"] % 60 == 0 or rec["fault"]:
            log.flush()

    def _run(self):
        try:
            reader = Ruler()
            path = ROOT / datetime.now().strftime("native-%Y%m%d-%H%M%S-%f.jsonl")
            with path.open("w", encoding="utf8") as log:
                self.server._log_file = log
                self._loop(reader, log)
        except Exception as exc:
            self.error = f"内置识别无法启动，可改用外置费用尺。{exc}"
            self.on_lost(self.error)
        finally:
            self.hwnd = 0

    def _loop(self, reader, log):
        while not self._stop.is_set():
            self._restart.clear()
            hwnd = self.adapter.find_game_window()
            if not hwnd:
                self.info = "等待明日方舟窗口"
                self._stop.wait(0.5)
                continue
            try:
                common, _ = game_settings()
                ui = float(common.get("uiScaler", 0.0))
                cursor = float(common.get("cursorSize", 1.0))
                reader.open(hwnd, ui, cursor)
                epoch = self.server.bridge.epoch + 1
                self.server.bridge = f07.Bridge(handoff_frame=self.handoff_frame)
                self.server.bridge.epoch = epoch
                self.server.recent_frame_times.clear()
                self.server._log_event("capture_open", ui=ui, cursor=cursor, epoch=epoch)
                while not (self._stop.is_set() or self._restart.is_set()):
                    snapshot = reader.next()
                    if not snapshot:
                        continue
                    if self.adapter.find_game_window() != hwnd:
                        raise RuntimeError("游戏窗口已变化")
                    self.hwnd = hwnd
                    self.info = f"内置识别 {snapshot['width']}×{snapshot['height']}"
                    self._publish(snapshot, log)
            except Exception as exc:
                self.info = f"画面中断，正在重新连接。{exc}"
                if self.hwnd and not self._stop.is_set():
                    self.on_lost("画面中断，已停止操作。若战斗已经开始，请重新进关")
                self.server._log_event("capture_lost", reason=str(exc))
            finally:
                if self.hwnd and self.server.live_state.get("state") in (*f07.RATES, "deploying_operator", "adjusting_operator_facing"):
                    self.needs_restart = True
                self._menu_since = None
                self.hwnd = 0
                reader.close()
                self.server._log_event("capture_close")
            self._stop.wait(0.5)
