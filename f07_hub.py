"""F07 v2.0 Unified Control Hub + Always-on-Top Floating Frame HUD.

Runs the embedded F07 WebSocket continuation proxy (2606 -> 2607) + AutoResumer
in a background asyncio thread, supervises CostBarRuler / AFA / F07 Replicator,
and renders a live frame HUD that never freezes past 99 cost.
"""
import asyncio
import ctypes
import os
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import f07
from f07_supervisor import ToolSupervisor, inspect_health, load_hub_config


def is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def format_timecode(frame) -> str:
    if type(frame) is not int or frame < 0:
        return "--:--:--"
    return f"{frame // 1800:02d}:{(frame // 30) % 60:02d}:{frame % 30:02d}"


class ProxyThread:
    """Runs f07.ProxyServer on a dedicated asyncio event loop thread."""

    def __init__(self, handoff_frame=0, auto_resume=True, replicator_log=None):
        self.handoff_frame = handoff_frame
        self.auto_resume = auto_resume
        self.replicator_log = replicator_log
        self.server: f07.ProxyServer | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.error = ""
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        self._ready.wait(timeout=4.0)

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.server = f07.ProxyServer(
                listen_port=2607,
                upstream_port=2606,
                handoff_frame=self.handoff_frame,
                auto_resume=self.auto_resume,
                replicator_log=self.replicator_log,
            )
            self.loop.run_until_complete(self.server.start())
            self._ready.set()
            self.loop.run_forever()
        except Exception as exc:
            self.error = str(exc)
            self._ready.set()
        finally:
            try:
                if self.server is not None:
                    self.loop.run_until_complete(self.server.stop())
            except Exception:
                pass
            self.loop.close()

    def set_handoff_frame(self, value: int):
        if self.server is not None and self.loop is not None:
            def _apply():
                self.server.handoff_frame = value
                self.server.bridge.clock.handoff_frame = value
            self.loop.call_soon_threadsafe(_apply)

    def set_auto_resume(self, enabled: bool):
        if self.server is not None and self.loop is not None:
            def _apply():
                self.server.auto_resume = enabled
                if self.server.resumer is not None:
                    self.server.resumer.enabled = enabled
            self.loop.call_soon_threadsafe(_apply)

    def telemetry(self) -> dict:
        if self.server is None:
            return {
                "upstream_connected": False,
                "client_count": 0,
                "battle_state": "offline",
                "raw_frame": None,
                "raw_run": False,
                "sent_frame": None,
                "estimated": False,
                "anchored": False,
                "anchor_mode": "",
                "reason": self.error or "starting",
                "fault": self.error,
                "pulses": 0,
                "minor_gaps": 0,
                "polls_absorbed": 0,
                "bp_drops": 0,
                "rst_recoveries": 0,
                "auto_resume_enabled": self.auto_resume,
                "resumes_confirmed": 0,
                "fps": 0.0,
                "last_event": self.error or "正在启动代理...",
            }
        return self.server.status_snapshot()

    def stop(self):
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=2.0)


class F07HubApp:
    BG = "#0f172a"
    CARD = "#1e293b"
    ACCENT = "#38bdf8"
    FG = "#f1f5f9"
    MUTED = "#94a3b8"
    GREEN = "#34d399"
    AMBER = "#fbbf24"
    RED = "#f87171"

    def __init__(self, auto_launch: bool = True):
        if os.name == "nt":
            try:
                ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except Exception:
                pass

        self.config = load_hub_config()
        self.supervisor = ToolSupervisor(self.config)
        self.elevated = is_admin()

        self.proxy = ProxyThread(
            handoff_frame=0,
            auto_resume=True,
            replicator_log=Path(self.config["replicator_log"]),
        )
        self.proxy.start()

        self.root = tk.Tk()
        self.root.title("F07 v2.0 帧操总控台" + (" [管理员]" if self.elevated else " [非管理员]"))
        self.root.configure(bg=self.BG)
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)

        self.topmost_var = tk.BooleanVar(value=True)
        self.auto_resume_var = tk.BooleanVar(value=True)
        self.handoff_mode_var = tk.StringVar(value="auto")
        self.mini_mode = False
        self._drag_xy = (0, 0)
        self._health = None
        self._health_lock = threading.Lock()
        self._stop_health = threading.Event()
        self._status_msg = "就绪" if not self.proxy.error else f"代理启动失败: {self.proxy.error}"

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        threading.Thread(target=self._health_loop, daemon=True).start()
        if auto_launch and not self.proxy.error:
            self.root.after(400, self._launch_missing_async)

        self._tick_ui()

    def _build_ui(self):
        # ---- Mini HUD container (always-on-top compact frame bar) ----
        self.mini_frame = tk.Frame(self.root, bg="#0b1220", padx=12, pady=8, highlightthickness=1, highlightbackground="#334155")
        self.mini_frame.bind("<Button-1>", self._start_drag)
        self.mini_frame.bind("<B1-Motion>", self._do_drag)

        self.mini_time = tk.Label(self.mini_frame, text="--:--:--", bg="#0b1220", fg="#ffffff", font=("Consolas", 18, "bold"))
        self.mini_time.pack(side="left")
        self.mini_frame_lbl = tk.Label(self.mini_frame, text=" F---- ", bg="#0b1220", fg=self.ACCENT, font=("Consolas", 15, "bold"))
        self.mini_frame_lbl.pack(side="left", padx=(6, 4))
        self.mini_badge = tk.Label(self.mini_frame, text="WAIT", bg="#334155", fg="#ffffff", font=("Microsoft YaHei UI", 9, "bold"), padx=6, pady=2)
        self.mini_badge.pack(side="left", padx=4)
        self.mini_state = tk.Label(self.mini_frame, text="offline", bg="#0b1220", fg=self.MUTED, font=("Consolas", 9))
        self.mini_state.pack(side="left", padx=(4, 8))
        tk.Button(
            self.mini_frame, text="展开", command=self._toggle_mini,
            bg="#334155", fg="#ffffff", relief="flat", font=("Microsoft YaHei UI", 9), padx=8, pady=2, cursor="hand2"
        ).pack(side="right")

        for w in (self.mini_time, self.mini_frame_lbl, self.mini_badge, self.mini_state):
            w.bind("<Button-1>", self._start_drag)
            w.bind("<B1-Motion>", self._do_drag)

        # ---- Full Hub panel ----
        self.full_frame = tk.Frame(self.root, bg=self.BG, padx=16, pady=14)
        self.full_frame.pack(fill="both", expand=True)

        # Header HUD card
        hud = tk.Frame(self.full_frame, bg=self.CARD, padx=14, pady=10, highlightthickness=1, highlightbackground="#334155")
        hud.pack(fill="x", pady=(0, 10))

        top_row = tk.Frame(hud, bg=self.CARD)
        top_row.pack(fill="x")
        self.hud_time = tk.Label(top_row, text="--:--:--", bg=self.CARD, fg="#ffffff", font=("Consolas", 24, "bold"))
        self.hud_time.pack(side="left")
        self.hud_frame = tk.Label(top_row, text="F----", bg=self.CARD, fg=self.ACCENT, font=("Consolas", 20, "bold"))
        self.hud_frame.pack(side="left", padx=(14, 10))
        self.hud_badge = tk.Label(top_row, text="WAIT", bg="#334155", fg="#ffffff", font=("Microsoft YaHei UI", 10, "bold"), padx=8, pady=3)
        self.hud_badge.pack(side="right")

        sub_row = tk.Frame(hud, bg=self.CARD)
        sub_row.pack(fill="x", pady=(4, 0))
        self.hud_detail = tk.Label(sub_row, text="状态: offline  |  原尺: --  |  0.0 fps", bg=self.CARD, fg=self.MUTED, font=("Microsoft YaHei UI", 9))
        self.hud_detail.pack(side="left")

        # Tool health lamps
        lamps_card = tk.Frame(self.full_frame, bg=self.CARD, padx=12, pady=8)
        lamps_card.pack(fill="x", pady=(0, 10))
        tk.Label(lamps_card, text="协同链路状态", bg=self.CARD, fg=self.MUTED, font=("Microsoft YaHei UI", 9)).pack(anchor="w")
        lamps_row = tk.Frame(lamps_card, bg=self.CARD)
        lamps_row.pack(fill="x", pady=(6, 2))
        self.lamps = {}
        for key, label in (
            ("ark", "明日方舟"),
            ("afa", "AFA"),
            ("ruler", "费用尺 2606"),
            ("proxy", "F07代理 2607"),
            ("repl", "复刻器"),
        ):
            box = tk.Frame(lamps_row, bg=self.CARD)
            box.pack(side="left", expand=True)
            dot = tk.Label(box, text="●", bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 11))
            dot.pack(side="left")
            txt = tk.Label(box, text=label, bg=self.CARD, fg=self.FG, font=("Microsoft YaHei UI", 9))
            txt.pack(side="left", padx=(2, 0))
            self.lamps[key] = (dot, txt)

        self.warn_lbl = tk.Label(lamps_card, text="", bg=self.CARD, fg=self.AMBER, font=("Microsoft YaHei UI", 9), justify="left", wraplength=440)
        self.warn_lbl.pack(anchor="w", pady=(4, 0))

        # Action buttons
        btn_row = tk.Frame(self.full_frame, bg=self.BG)
        btn_row.pack(fill="x", pady=(0, 10))
        for text, cmd, bg in (
            ("补齐工具", self._launch_missing_async, "#0284c7"),
            ("清僵尸", self._cleanup_zombies_async, "#b45309"),
            ("重启尺子", self._restart_ruler_async, "#475569"),
            ("重启复刻器", self._restart_repl_async, "#6d28d9"),
            ("隐藏尺子", self._minimize_ruler, "#334155"),
            ("迷你悬浮", self._toggle_mini, "#0f766e"),
        ):
            tk.Button(
                btn_row, text=text, command=cmd, bg=bg, fg="#ffffff",
                relief="flat", font=("Microsoft YaHei UI", 9), padx=8, pady=5, cursor="hand2"
            ).pack(side="left", padx=(0, 5))

        # Options bar
        opt_card = tk.Frame(self.full_frame, bg=self.CARD, padx=12, pady=8)
        opt_card.pack(fill="x", pady=(0, 10))

        opt_row1 = tk.Frame(opt_card, bg=self.CARD)
        opt_row1.pack(fill="x")
        tk.Checkbutton(
            opt_row1, text="窗口置顶", variable=self.topmost_var, command=self._apply_topmost,
            bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
            font=("Microsoft YaHei UI", 9)
        ).pack(side="left")
        tk.Checkbutton(
            opt_row1, text="末动作自动继续" + ("" if self.elevated else " (需管理员)"),
            variable=self.auto_resume_var, command=self._apply_auto_resume,
            bg=self.CARD, fg=self.FG if self.elevated else self.AMBER, selectcolor=self.BG,
            activebackground=self.CARD, activeforeground=self.FG, font=("Microsoft YaHei UI", 9)
        ).pack(side="left", padx=(14, 0))

        opt_row2 = tk.Frame(opt_card, bg=self.CARD)
        opt_row2.pack(fill="x", pady=(4, 0))
        tk.Label(opt_row2, text="满费接管策略:", bg=self.CARD, fg=self.MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        for val, text in (("auto", "全关卡通用 (AUTO)"), ("3900", "6-2 预接管 (F3900)")):
            tk.Radiobutton(
                opt_row2, text=text, value=val, variable=self.handoff_mode_var, command=self._apply_handoff_mode,
                bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
                font=("Microsoft YaHei UI", 9)
            ).pack(side="left", padx=(8, 0))

        # Telemetry + event line
        self.stats_lbl = tk.Label(
            self.full_frame, text="步进: 0  |  轮询吸收: 0  |  RST自愈: 0  |  自动继续: 0",
            bg=self.BG, fg=self.MUTED, font=("Consolas", 9), anchor="w"
        )
        self.stats_lbl.pack(fill="x")
        self.event_lbl = tk.Label(
            self.full_frame, text="", bg=self.BG, fg="#7dd3fc",
            font=("Microsoft YaHei UI", 9), anchor="w", wraplength=460, justify="left"
        )
        self.event_lbl.pack(fill="x", pady=(4, 0))

    def _start_drag(self, event):
        self._drag_xy = (event.x, event.y)

    def _do_drag(self, event):
        x = self.root.winfo_x() + event.x - self._drag_xy[0]
        y = self.root.winfo_y() + event.y - self._drag_xy[1]
        self.root.geometry(f"+{x}+{y}")

    def _toggle_mini(self):
        self.mini_mode = not self.mini_mode
        if self.mini_mode:
            self.full_frame.pack_forget()
            self.root.overrideredirect(True)
            self.mini_frame.pack(fill="both", expand=True)
            self.root.attributes("-topmost", True)
        else:
            self.mini_frame.pack_forget()
            self.root.overrideredirect(False)
            self.full_frame.pack(fill="both", expand=True)
            self._apply_topmost()

    def _apply_topmost(self):
        self.root.attributes("-topmost", bool(self.topmost_var.get()))

    def _apply_auto_resume(self):
        self.proxy.set_auto_resume(bool(self.auto_resume_var.get()))
        self._status_msg = "已切换末动作自动继续: " + ("开启" if self.auto_resume_var.get() else "关闭")

    def _apply_handoff_mode(self):
        val = 0 if self.handoff_mode_var.get() == "auto" else 3900
        self.proxy.set_handoff_frame(val)
        self._status_msg = "满费策略已切换为: " + ("全关卡通用 AUTO" if val == 0 else "6-2 预接管 F3900")

    def _run_bg(self, fn):
        def _worker():
            try:
                msgs = fn()
                if msgs:
                    self._status_msg = "；".join(msgs)
            except Exception as exc:
                self._status_msg = f"操作失败: {exc}"
        threading.Thread(target=_worker, daemon=True).start()

    def _launch_missing_async(self):
        self._status_msg = "正在检查并补齐工具..."
        self._run_bg(self.supervisor.launch_missing)

    def _cleanup_zombies_async(self):
        self._status_msg = "正在清理僵尸/重复进程..."
        self._run_bg(self.supervisor.cleanup_zombies)

    def _restart_ruler_async(self):
        self._status_msg = "正在重启单实例费用尺..."
        self._run_bg(self.supervisor.restart_ruler)

    def _restart_repl_async(self):
        self._status_msg = "正在重启 F07 复刻器..."
        self._run_bg(self.supervisor.restart_repl)

    def _minimize_ruler(self):
        n = self.supervisor.minimize_ruler()
        self._status_msg = f"已最小化原费用尺窗口 ({n} 个)" if n else "未找到可见的原费用尺窗口"

    def _health_loop(self):
        while not self._stop_health.is_set():
            try:
                h = inspect_health()
                with self._health_lock:
                    self._health = h
            except Exception:
                pass
            self._stop_health.wait(1.5)

    def _tick_ui(self):
        t = self.proxy.telemetry()
        sent = t["sent_frame"]
        raw = t["raw_frame"]
        state = t["battle_state"]
        tc = format_timecode(sent)
        f_txt = f"F{sent}" if type(sent) is int else "F----"

        if t["fault"]:
            badge_txt, badge_bg = f"FAULT:{t['fault']}", "#b91c1c"
        elif t["estimated"]:
            badge_txt = f"EST·{t['anchor_mode'] or 'auto'}"
            badge_bg = "#d97706" if "paused" not in state else "#0369a1"
        elif t["upstream_connected"]:
            badge_txt = "PAUSED" if "paused" in state else "RAW"
            badge_bg = "#0369a1" if "paused" in state else "#059669"
        else:
            badge_txt, badge_bg = "OFFLINE", "#475569"

        # Update both HUD views
        self.hud_time.config(text=tc)
        self.hud_frame.config(text=f_txt)
        self.hud_badge.config(text=badge_txt, bg=badge_bg)
        self.hud_detail.config(
            text=f"状态: {state}  |  原尺: F{raw if raw is not None else '--'} ({'有效' if t['raw_run'] else '无效'})  |  {t['fps']:.1f} fps"
        )

        self.mini_time.config(text=tc)
        self.mini_frame_lbl.config(text=f" {f_txt} ")
        self.mini_badge.config(text=badge_txt.split("·")[0], bg=badge_bg)
        self.mini_state.config(text=state)

        self.stats_lbl.config(
            text=f"步进: {t['pulses']}  |  轮询吸收: {t['polls_absorbed']}  |  RST自愈: {t['rst_recoveries']}  |  自动继续: {t['resumes_confirmed']}"
        )
        self.event_lbl.config(text=f"事件: {t['last_event']}   ({self._status_msg})")

        with self._health_lock:
            h = self._health
        if h is not None:
            self.lamps["ark"][0].config(fg=self.GREEN if h.arknights_pids else self.RED)
            self.lamps["afa"][0].config(fg=self.GREEN if h.afa_pids else self.RED)
            if len(h.ruler_pids) == 1 and h.ruler_port_pids:
                self.lamps["ruler"][0].config(fg=self.GREEN)
            elif h.ruler_pids:
                self.lamps["ruler"][0].config(fg=self.AMBER)
            else:
                self.lamps["ruler"][0].config(fg=self.RED)
            self.lamps["proxy"][0].config(fg=self.GREEN if (not self.proxy.error and h.proxy_port_pids) else self.RED)
            if h.repl_visible_pids and t["client_count"] > 0:
                self.lamps["repl"][0].config(fg=self.GREEN)
            elif h.repl_visible_pids:
                self.lamps["repl"][0].config(fg=self.AMBER)
            else:
                self.lamps["repl"][0].config(fg=self.RED)
            self.warn_lbl.config(text="\n".join(h.warnings) if h.warnings else "所有协同进程状态正常。")

        self.root.after(100, self._tick_ui)

    def _on_close(self):
        self._stop_health.set()
        self.proxy.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    no_launch = "--no-launch" in sys.argv
    app = F07HubApp(auto_launch=not no_launch)
    app.run()


if __name__ == "__main__":
    main()
