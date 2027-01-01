"""F07 integrated hub. External readers and controls are opt-in."""
import asyncio
import ctypes
import json
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from f07_paths import APP_DIR
from tkinter import filedialog, messagebox

from PIL import Image, ImageTk

ROOT = APP_DIR

import f07
from f07_exec import NativeExecutor
from f07_capture import CaptureThread
from f07_direct import DirectInput
from f07_jobs import JobSpec
from f07_report import save_json
from f07_supervisor import ToolSupervisor, inspect_health, load_hub_config
from f07_vision import Card
from f07_tile import resolve_maa_resource_dir
from f07_recognition import Catalog, NameReader, update_data


PREFS = ROOT / "F07" / "preferences.json"
STATE_NAMES = {
    "1x_paused": "一倍速暂停", "1x_running": "一倍速运行", "2x_running": "二倍速运行",
    "2x_paused": "二倍速暂停", "0.2x_paused": "选中暂停", "0.2x_running": "慢速",
    "offline": "等待连接", "battle_begin": "正在开局", "not_in_battle": "未进入战斗",
    "before_or_after_battle": "战斗过渡", "deploying_operator": "部署中",
    "adjusting_operator_facing": "选择方向",
}


def load_preferences():
    try:
        data = json.loads(PREFS.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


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


def discover_job_files(f07_dir: Path | None = None) -> list[Path]:
    d = f07_dir or (ROOT / "F07")
    if not d.is_dir():
        return []
    skip = {"config.json", "config.example.json", "bindings.json", "hub_config.json", "calibration.json", PREFS.name}
    jobs = [p for p in d.glob("*.json") if p.name.lower() not in skip]
    jobs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return jobs


class ProxyThread:
    """Runs f07.ProxyServer on a dedicated asyncio event loop thread."""

    def __init__(self, handoff_frame=0, snapshot_listener=None):
        self.handoff_frame = handoff_frame
        self.snapshot_listener = snapshot_listener
        self.server: f07.ProxyServer | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.error = ""
        self._ready = threading.Event()
        self._shutdown = asyncio.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        self._ready.wait(timeout=4.0)

    def _run(self):
        try:
            asyncio.run(self._serve())
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.loop = None
            self._ready.set()

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        try:
            self.server = f07.ProxyServer(
                listen_port=None,
                upstream_port=2606,
                handoff_frame=self.handoff_frame,
                auto_resume=False,  # Handled natively by NativeExecutor in v3.0
            )
            if self.snapshot_listener is not None:
                self.server.add_snapshot_listener(self.snapshot_listener)
            await self.server.start()
            self._ready.set()
            await self._shutdown.wait()
        finally:
            if self.server is not None:
                await self.server.stop()

    def set_handoff_frame(self, value: int):
        if self.server is not None and self.loop is not None:
            def _apply():
                self.server.handoff_frame = value
                self.server.bridge.clock.handoff_frame = value
            self.loop.call_soon_threadsafe(_apply)

    def telemetry(self) -> dict:
        if self.server is None or self.error:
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
                "auto_resume_enabled": True,
                "resumes_confirmed": 0,
                "fps": 0.0,
                "last_event": self.error or "正在启动帧引擎...",
            }
        return self.server.status_snapshot()

    def stop(self):
        loop = self.loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._shutdown.set)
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

    def __init__(self, auto_launch: bool = True, *, external_afa=False, external_ruler=False):
        self.external_afa = external_afa
        self.external_ruler = external_ruler
        self._closing = False
        self._shutdown_done = threading.Event()
        self._hud_frame = None
        self._timer = False
        if os.name == "nt":
            self._timer = ctypes.windll.winmm.timeBeginPeriod(1) == 0
            try:
                ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except Exception:
                pass

        self.prefs = load_preferences()
        self._afa_pid = None
        self._editor = None
        self._last_phase = ""
        self._mark_down = False
        self._mark_until = 0
        self._mark_label = ""
        self._full_position = self.prefs.get("position")
        self._mini_position = self.prefs.get("mini_position")
        self.config = load_hub_config()
        self.supervisor = ToolSupervisor(self.config)
        self.elevated = is_admin()

        self.executor = NativeExecutor(
            input_adapter=None if external_afa else DirectInput(),
            bindings_path=ROOT / "F07" / "bindings.json",
            on_need_binding=self._blocking_bind_prompt,
            overshoot_tolerance=1,
            auto_resume=True,
        )
        self.executor.auto_identify = self.prefs.get("auto_identify", True)
        self._maa_dir = self.prefs.get("maa_dir", "")
        self.executor.maa_resource_dir = resolve_maa_resource_dir(self._maa_dir)
        self._recognition_dialog = None

        self.executor.run_mode = "整合版   " + ("外置 AFA" if external_afa else "内置操作") + "   " + (
            "外置费用尺" if external_ruler else "内置费用尺")
        if external_ruler:
            self.proxy = ProxyThread(snapshot_listener=self.executor.on_snapshot)
        else:
            self.proxy = CaptureThread(self.executor.input, self.executor.on_snapshot, self._lost_capture)
        self.proxy.start()

        self.root = tk.Tk()
        self.root.title("F07 帧操 · 整合版" + (" [管理员]" if self.elevated else " [非管理员]"))
        self.root.configure(bg=self.BG)
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)

        self.topmost_var = tk.BooleanVar(value=self.prefs.get("topmost", True))
        self.auto_begin_pause_var = tk.BooleanVar(value=self.prefs.get("begin_pause", True))
        self.auto_resume_var = tk.BooleanVar(value=self.prefs.get("auto_resume", True))
        self.tolerance_var = tk.BooleanVar(value=self.prefs.get("tolerance", True))
        self.screens_var = tk.BooleanVar(value=self.prefs.get("screens", True))
        self.handoff_mode_var = tk.StringVar(value=self.prefs.get("handoff", "auto"))
        self.job_choice_var = tk.StringVar(value="")
        self.mini_mode = False
        self._drag_xy = (0, 0)
        self._health = None
        self._health_lock = threading.Lock()
        self._tool_lock = threading.Lock()
        self._stop_health = threading.Event()
        self._status_msg = "请选择作业" if not self.proxy.error else f"启动失败: {self.proxy.error}"
        self._job_paths: dict[str, Path] = {}
        self._last_rendered_statuses: list[str] = []
        self._last_rendered_logs: list[str] = []

        self._build_ui()
        self._apply_topmost()
        self._apply_exec_opts()
        self._apply_handoff_mode()
        self._restore_position(self._full_position)
        self._poll_stop()
        self._refresh_job_menu(auto_load_first=True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        threading.Thread(target=self._health_loop, daemon=True).start()
        if auto_launch and not self.proxy.error and (external_afa or external_ruler):
            self.root.after(400, self._launch_missing_async)

        self._tick_ui()

    def _build_ui(self):
        # ---- Mini HUD container ----
        self.mini_frame = tk.Frame(self.root, bg="#0b1220", padx=12, pady=8, highlightthickness=1, highlightbackground="#334155")
        self.mini_frame.bind("<Button-1>", self._start_drag)
        self.mini_frame.bind("<B1-Motion>", self._do_drag)

        self.mini_time = tk.Label(self.mini_frame, text="--:--:--", bg="#0b1220", fg="#ffffff", font=("Consolas", 18, "bold"))
        self.mini_time.pack(side="left")
        self.mini_frame_lbl = tk.Label(self.mini_frame, text=" F---- ", bg="#0b1220", fg=self.ACCENT, font=("Consolas", 15, "bold"))
        self.mini_frame_lbl.pack(side="left", padx=(6, 4))
        self.mini_badge = tk.Label(self.mini_frame, text="WAIT", bg="#334155", fg="#ffffff", font=("Microsoft YaHei UI", 9, "bold"), padx=6, pady=2)
        self.mini_badge.pack(side="left", padx=4)
        self.mini_state = tk.Label(self.mini_frame, text="IDLE", bg="#0b1220", fg=self.MUTED, font=("Consolas", 9))
        self.mini_state.pack(side="left", padx=(4, 8))
        tk.Button(
            self.mini_frame, text="展开", command=self._toggle_mini,
            bg="#334155", fg="#ffffff", relief="flat", font=("Microsoft YaHei UI", 9), padx=8, pady=2, cursor="hand2"
        ).pack(side="right")
        for w in (self.mini_time, self.mini_frame_lbl, self.mini_badge, self.mini_state):
            w.bind("<Button-1>", self._start_drag)
            w.bind("<B1-Motion>", self._do_drag)

        # ---- Full Hub panel ----
        self.full_frame = tk.Frame(self.root, bg=self.BG, padx=14, pady=12)
        self.full_frame.pack(fill="both", expand=True)

        # 1. Header HUD card
        hud = tk.Frame(self.full_frame, bg=self.CARD, padx=12, pady=8, highlightthickness=1, highlightbackground="#334155")
        hud.pack(fill="x", pady=(0, 8))

        top_row = tk.Frame(hud, bg=self.CARD)
        top_row.pack(fill="x")
        self.hud_time = tk.Label(top_row, text="--:--:--", bg=self.CARD, fg="#ffffff", font=("Consolas", 22, "bold"))
        self.hud_time.pack(side="left")
        self.hud_frame = tk.Label(top_row, text="F----", bg=self.CARD, fg=self.ACCENT, font=("Consolas", 18, "bold"))
        self.hud_frame.pack(side="left", padx=(12, 8))
        self.hud_target = tk.Label(top_row, text="", bg=self.CARD, fg=self.AMBER, font=("Consolas", 14, "bold"))
        self.hud_target.pack(side="left")
        self.hud_badge = tk.Label(top_row, text="WAIT", bg="#334155", fg="#ffffff", font=("Microsoft YaHei UI", 9, "bold"), padx=8, pady=2)
        self.hud_badge.pack(side="right")

        sub_row = tk.Frame(hud, bg=self.CARD)
        sub_row.pack(fill="x", pady=(3, 0))
        self.hud_detail = tk.Label(sub_row, text="状态: offline  |  原尺: --  |  0.0 fps", bg=self.CARD, fg=self.MUTED, font=("Microsoft YaHei UI", 9))
        self.hud_detail.pack(side="left")

        # 2. Tool health lamps + compact toolbar
        lamps_card = tk.Frame(self.full_frame, bg=self.CARD, padx=10, pady=7)
        lamps_card.pack(fill="x", pady=(0, 8))
        lamps_row = tk.Frame(lamps_card, bg=self.CARD)
        lamps_row.pack(fill="x")
        self.lamps = {}
        for key, label in (
            ("ark", "明日方舟"),
            ("afa", "外置 AFA" if self.external_afa else "内置操作"),
            ("ruler", "外置费用尺" if self.external_ruler else "内置费用尺"),
            ("exec", "画面更新"),
        ):
            box = tk.Frame(lamps_row, bg=self.CARD)
            box.pack(side="left", expand=True)
            dot = tk.Label(box, text="●", bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 11))
            dot.pack(side="left")
            txt = tk.Label(box, text=label, bg=self.CARD, fg=self.FG, font=("Microsoft YaHei UI", 9))
            txt.pack(side="left", padx=(2, 0))
            self.lamps[key] = (dot, txt)

        self.warn_lbl = tk.Label(lamps_card, text="", bg=self.CARD, fg=self.AMBER, font=("Microsoft YaHei UI", 8), justify="left", wraplength=510)
        self.warn_lbl.pack(anchor="w", pady=(3, 0))

        btn_row = tk.Frame(self.full_frame, bg=self.BG)
        btn_row.pack(fill="x", pady=(0, 8))
        tools = []
        if self.external_afa or self.external_ruler:
            tools.append(("补开外置工具", self._launch_missing_async, "#0284c7"))
        if self.external_ruler:
            tools.append(("隐藏外置尺", self._minimize_ruler, "#334155"))
        else:
            tools.append(("重新连接画面", self._restart_ruler_async, "#475569"))
        for text, cmd, bg in [*tools,
            ("模式说明", self._mode_help, "#334155"),
            ("本局记录", self._open_report, "#334155"),
            ("迷你悬浮", self._toggle_mini, "#0f766e"),
        ]:
            tk.Button(
                btn_row, text=text, command=cmd, bg=bg, fg="#ffffff",
                relief="flat", font=("Microsoft YaHei UI", 9), padx=9, pady=4, cursor="hand2"
            ).pack(side="left", padx=(0, 5))

        # 3. Native Executor Card
        exec_card = tk.Frame(self.full_frame, bg=self.CARD, padx=10, pady=8, highlightthickness=1, highlightbackground="#334155")
        exec_card.pack(fill="x", pady=(0, 8))

        job_row = tk.Frame(exec_card, bg=self.CARD)
        job_row.pack(fill="x", pady=(0, 6))
        tk.Label(job_row, text="作业:", bg=self.CARD, fg=self.MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.job_menu = tk.OptionMenu(job_row, self.job_choice_var, "")
        self.job_menu.config(bg="#0f172a", fg=self.FG, activebackground="#334155", activeforeground="#ffffff", highlightthickness=0, relief="flat", font=("Microsoft YaHei UI", 9), width=32, anchor="w")
        self.job_menu["menu"].config(bg="#0f172a", fg=self.FG)
        self.job_menu.pack(side="left", padx=(4, 6), fill="x", expand=True)
        tk.Button(
            job_row, text="浏览...", command=self._browse_job,
            bg="#334155", fg="#ffffff", relief="flat", font=("Microsoft YaHei UI", 9), padx=8, pady=2, cursor="hand2"
        ).pack(side="left")

        tk.Button(job_row, text="编辑作业", command=self._edit_job, bg="#334155", fg=self.FG,
                  relief="flat", font=("Microsoft YaHei UI", 9), cursor="hand2").pack(side="left", padx=(6, 0))

        ctrl_row = tk.Frame(exec_card, bg=self.CARD)
        ctrl_row.pack(fill="x", pady=(0, 6))
        self.start_btn = tk.Button(
            ctrl_row, text="▶ 开始执行", command=self._toggle_exec,
            bg="#059669", fg="#ffffff", relief="flat", font=("Microsoft YaHei UI", 10, "bold"), padx=14, pady=4, cursor="hand2"
        )
        self.start_btn.pack(side="left")
        self.continue_btn = tk.Button(ctrl_row, text="从这里继续", command=self._continue_run,
                                      bg="#0369a1", fg=self.FG, relief="flat", padx=10, pady=5,
                                      font=("Microsoft YaHei UI", 9), cursor="hand2")
        self.continue_btn.pack(side="left", padx=(8, 0))
        tk.Button(
            ctrl_row, text="手动绑定", command=self._manual_bind_dialog,
            bg="#6d28d9", fg="#ffffff", relief="flat", font=("Microsoft YaHei UI", 9), padx=10, pady=5, cursor="hand2"
        ).pack(side="left", padx=(8, 0))
        tk.Button(ctrl_row, text="识别", command=self._recognition_settings, bg="#155e75",
                  fg="white", relief="flat", padx=9, pady=5, cursor="hand2").pack(side="left", padx=(6,0))
        self.exec_phase_lbl = tk.Label(ctrl_row, text="空闲", bg=self.CARD, fg=self.ACCENT, font=("Microsoft YaHei UI", 9, "bold"))
        self.exec_phase_lbl.pack(side="right")

        self.guide = tk.Label(exec_card, anchor="w", justify="left", wraplength=525, bg=self.CARD,
                              fg=self.FG, font=("Microsoft YaHei UI", 10, "bold"))
        self.guide.pack(fill="x", pady=(0, 5))

        # Action list
        list_frame = tk.Frame(exec_card, bg="#0b1220")
        list_frame.pack(fill="x", pady=(0, 6))
        self.action_list = tk.Listbox(
            list_frame, height=7, width=69, bg="#0b1220", fg=self.FG,
            selectbackground="#1e3a5f", selectforeground="#ffffff",
            font=("Microsoft YaHei UI", 9), relief="flat", highlightthickness=0, activestyle="none"
        )
        sb = tk.Scrollbar(list_frame, orient="vertical", command=self.action_list.yview)
        self.action_list.config(yscrollcommand=sb.set)
        self.action_list.pack(side="left", fill="x", expand=True)
        sb.pack(side="right", fill="y")

        # Options
        opt_row1 = tk.Frame(exec_card, bg=self.CARD)
        opt_row1.pack(fill="x")
        tk.Checkbutton(
            opt_row1, text="窗口置顶", variable=self.topmost_var, command=self._apply_topmost,
            bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
            font=("Microsoft YaHei UI", 8)
        ).pack(side="left")
        tk.Checkbutton(
            opt_row1, text="开局自动暂停" if not self.external_afa else "F07 补开局暂停", variable=self.auto_begin_pause_var, command=self._apply_exec_opts,
            bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
            font=("Microsoft YaHei UI", 8)
        ).pack(side="left", padx=(6, 0))
        tk.Checkbutton(
            opt_row1, text="末动作自动继续", variable=self.auto_resume_var, command=self._apply_exec_opts,
            bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
            font=("Microsoft YaHei UI", 8)
        ).pack(side="left", padx=(6, 0))
        tk.Checkbutton(
            opt_row1, text="允许晚 1 帧", variable=self.tolerance_var, command=self._apply_exec_opts,
            bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
            font=("Microsoft YaHei UI", 8)
        ).pack(side="left", padx=(6, 0))

        opt_row2 = tk.Frame(exec_card, bg=self.CARD)
        opt_row2.pack(fill="x", pady=(2, 0))
        tk.Label(opt_row2, text="满费接管:", bg=self.CARD, fg=self.MUTED, font=("Microsoft YaHei UI", 8)).pack(side="left")
        for val, text in (("auto", "自动"), ("3900", "6-2 提前接管 F3900")):
            tk.Radiobutton(
                opt_row2, text=text, value=val, variable=self.handoff_mode_var, command=self._apply_handoff_mode,
                bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
                font=("Microsoft YaHei UI", 8)
            ).pack(side="left", padx=(6, 0))

        tk.Checkbutton(opt_row2, text="异常或标记时保存游戏截图", variable=self.screens_var,
                       command=self._apply_exec_opts, bg=self.CARD, fg=self.FG, selectcolor=self.BG,
                       activebackground=self.CARD, font=("Microsoft YaHei UI", 8)).pack(side="right")
        # 4. Compact execution log box
        self.log_box = tk.Text(
            self.full_frame, height=3, width=66, bg="#0b1220", fg="#7dd3fc",
            font=("Consolas", 8), relief="flat", highlightthickness=1, highlightbackground="#1e293b", state="disabled"
        )
        self.log_box.pack(fill="x")
        self.event_lbl = tk.Label(
            self.full_frame, text="", bg=self.BG, fg=self.MUTED,
            font=("Microsoft YaHei UI", 8), anchor="w", wraplength=520, justify="left"
        )
        self.event_lbl.pack(fill="x", pady=(3, 0))

    # ---- Job Loading & Binding ----

    def _refresh_job_menu(self, auto_load_first: bool = False):
        files = discover_job_files()
        self._job_paths = {p.name: p for p in files}
        menu = self.job_menu["menu"]
        menu.delete(0, "end")
        for name in self._job_paths:
            menu.add_command(label=name, command=lambda n=name: self._select_job_name(n))
        if auto_load_first:
            recent = Path(self.prefs.get("job", ""))
            if recent.is_file() and recent.suffix.lower() == ".json":
                self._load_job_path(recent)
            elif files:
                self._load_job_path(files[0])

    def _select_job_name(self, name: str):
        if name in self._job_paths:
            self._load_job_path(self._job_paths[name])

    def _browse_job(self):
        if self.executor.is_running:
            return
        fn = filedialog.askopenfilename(
            title="选择作业 JSON",
            initialdir=str(ROOT / "F07"),
            filetypes=[("JSON 作业文件", "*.json"), ("所有文件", "*.*")],
        )
        if not fn:
            return
        self._load_job_path(Path(fn))

    def _load_job_path(self, path):
        if self.executor.is_running:
            self._status_msg = "请先停止当前作业"
            return
        try:
            job = self.executor.load_job(path)
        except Exception as exc:
            self.executor.job = None
            self.job_choice_var.set("")
            self.action_list.delete(0, "end")
            self._status_msg = f"无法加载 {path.name}"
            self.guide.config(text="请重新选择作业", fg=self.RED)
            self.start_btn.config(state="disabled")
            messagebox.showerror("作业检查未通过", str(exc), parent=self.root)
            return
        self._job_paths[path.name] = path
        self.job_choice_var.set(path.name)
        self._last_rendered_statuses = []
        self._render_action_list(job, [a.status for a in job.actions])
        missing = sorted({a.name for a in job.actions if a.kind == "Deploy" and a.name not in self.executor.store.avatars})
        self._status_msg = "需要点选头像：" + "、".join(missing) if missing else f"{job.stage_name} · {len(job.actions)} 步"
        self.guide.config(text=job.title, fg=self.FG)
        self.start_btn.config(state="normal")

    def _render_action_list(self, job, statuses):
        self.action_list.delete(0, "end")
        badges = {"done": "✓", "active": "▶", "failed": "✗", "skipped": "跳", "aborted": "停"}
        colors = {"done": self.GREEN, "active": self.AMBER, "failed": self.RED, "skipped": self.MUTED, "aborted": self.AMBER}
        for i, action in enumerate(job.actions):
            status = statuses[i] if i < len(statuses) else "pending"
            line = f"{badges.get(status, '·')}   {i+1:02}   F{action.frame}   {action.label}"
            if action.landed is not None:
                source = "估算" if action.estimated else "落点"
                line += f"    {source} F{action.landed} ({action.landed - action.frame:+d})"
            if action.review:
                line += "    请核对"
            self.action_list.insert("end", line)
            self.action_list.itemconfig(i, fg=self.AMBER if action.review else colors.get(status, self.FG))
            if status in ("active", "failed", "aborted"):
                self.action_list.see(i)

    def _toggle_exec(self):
        if self.executor.is_running:
            self.executor.abort()
            self._status_msg = "正在停止输入"
        else:
            self._begin_run()

    def _continue_run(self):
        job = self.executor.job
        if not job or self.executor.is_running:
            return
        try:
            position = self.executor.paused_position()
            frame = position[0]
            count, field = job.continuation(frame)
            upcoming = job.actions[count]
        except ValueError as exc:
            messagebox.showinfo("从暂停处继续", str(exc), parent=self.root)
            return
        operators = "、".join(f"{name}{loc}" for name, loc in field.items()) or "无"
        details = (f"{job.title}\n游戏暂停在 F{frame}，将跳过前 {count} 步（包括同帧全部动作）。"
                   f"\n最后跳过：{job.actions[count-1].label}\n按作业推算场上有：{operators}"
                   f"\n下一步：F{upcoming.frame} {upcoming.label}\n\n确认这些动作都已完成，继续执行？")
        if messagebox.askyesno("确认续跑位置", details, parent=self.root):
            self._begin_run(resume_at=position)

    def _begin_run(self, resume_at=None):
        try:
            if self._closing:
                return
            if self._recognition_dialog and self._recognition_dialog.winfo_exists():
                raise RuntimeError("请先关闭识别设置")
            if self.proxy.error:
                raise RuntimeError(self.proxy.error)
            if self._tool_lock.locked():
                raise RuntimeError("工具还在启动或重启，请等状态灯稳定后再开始")
            if self._editor is not None and self._editor.winfo_exists():
                raise RuntimeError("请先保存并关闭编辑窗口")
            health = self._inspect()
            if self.external_afa and len(health.afa_pids) != 1:
                raise RuntimeError("请确认有且只有一个 AFA 正在运行")
            if not self.external_afa and health.afa_pids:
                raise RuntimeError("内置操作与 AFA 快捷键会冲突。请从托盘退出 AFA，或用外置 AFA 入口。")
            if self.external_ruler and (len(health.ruler_pids) != 1 or health.ruler_pids != health.ruler_port_pids):
                raise RuntimeError("费用尺还没有准备好，请检查连接")
            stream = self.proxy.telemetry()
            if stream.get("needs_restart"):
                raise RuntimeError("本局的计时已重置，请重新进入关卡后再开始作业")
            if not stream["upstream_connected"] or (not self.external_ruler and stream["stale"]):
                raise RuntimeError("尚未收到游戏画面，请恢复游戏窗口并等待画面更新")
            self._afa_pid = health.afa_pids[0] if self.external_afa else None
            self._apply_exec_opts()
            self.executor.start(resume_at=resume_at)
            self._status_msg = "请切回游戏。按 F8 随时停止输入"
        except Exception as exc:
            messagebox.showerror("暂时无法开始", str(exc), parent=self.root)

    def _poll_stop(self):
        if self._closing:
            return
        if os.name == "nt" and self.executor.is_running:
            key_state = ctypes.windll.user32.GetAsyncKeyState
            down = bool(key_state(0x78) & 0x8000)
            if down and not self._mark_down:
                self._mark_label = self.executor.mark()
                self._mark_until = time.monotonic() + 2
            self._mark_down = down
            if key_state(0x77) & 0x8000:
                self.executor.abort("按下 F8，已停止输入")
        self.root.after(30, self._poll_stop)

    def _open_report(self):
        folder = ROOT / "F07" / "runs"
        path = self.executor.last_report
        if path is None and folder.is_dir():
            path = max((p for p in folder.iterdir() if p.is_dir()), default=None)
        if self.executor.is_running:
            messagebox.showinfo("本局记录", "作业停止或结束时会生成本局记录。", parent=self.root)
            return
        if not path or not path.is_dir():
            messagebox.showinfo("本局记录", "结束一局后，这里可以打开操作记录和出错截图。", parent=self.root)
            return
        os.startfile(str(path))

    def _edit_job(self):
        if self.executor.is_running:
            return
        if self._editor is not None and self._editor.winfo_exists():
            self._editor.lift()
            return
        from f07_editor import JobEditor
        try:
            self._editor = JobEditor(self, self.executor.job)
        except Exception as exc:
            messagebox.showerror("无法编辑作业", str(exc), parent=self.root)

    def _blocking_bind_prompt(self, target_name: str, cards: list[Card]) -> Card | None:
        """Called from executor worker thread when an operator/summon avatar needs manual selection."""
        done = threading.Event()
        result: dict[str, Card | None] = {"card": None}

        def _show():
            if done.is_set():
                return
            picker = self._open_card_picker(target_name, cards, lambda c: (result.__setitem__("card", c), done.set()))

            def _close_on_abort():
                if done.is_set():
                    if picker.winfo_exists():
                        picker.destroy()
                else:
                    picker.after(100, _close_on_abort)

            picker.after(100, _close_on_abort)

        self.root.after(0, _show)
        while not done.wait(0.1):
            if self.executor.abort_requested:
                done.set()
                return None
        return result["card"]

    def _recognition_settings(self):
        ex = self.executor
        if ex.is_running:
            messagebox.showinfo("识别设置", "请在两局之间设置。", parent=self.root)
            return
        if self._recognition_dialog and self._recognition_dialog.winfo_exists():
            self._recognition_dialog.lift()
            return
        win = self._recognition_dialog = tk.Toplevel(self.root)
        win.title("干员识别与资料更新")
        win.transient(self.root)
        win.attributes("-topmost", True)
        win.configure(padx=18, pady=14)
        auto = tk.BooleanVar(value=ex.auto_identify)
        check = tk.BooleanVar(value=ex.recheck_names)
        def options():
            ex.auto_identify = auto.get()
            if not auto.get():
                check.set(False)
            ex.recheck_names = check.get()
            retry.config(state="normal" if auto.get() else "disabled")
        tk.Checkbutton(win, text="自动读名（内置操作，头像无法确认时点开卡片）",
                       variable=auto, command=options).pack(anchor="w")
        retry = tk.Checkbutton(win, text="复测模式（本次启动期间忽略旧头像，不写入绑定）",
                               variable=check, command=options)
        retry.pack(anchor="w")
        options()
        info = tk.StringVar()
        tk.Label(win, textvariable=info, justify="left", anchor="w", wraplength=435,
                 width=56, height=7).pack(fill="x")
        def refresh():
            try:
                root = ex.maa_resource_dir or resolve_maa_resource_dir()
                cat = Catalog(root)
                missing = sorted({a.name for a in ex.job.actions if a.kind == "Deploy"} - cat.roles.keys()) if ex.job else []
                info.set(f"{root}\n{len(cat.roles)} 个名称 · {len(cat.templates)} 种职业模板 · 补充 {cat.added} 条\n"
                         f"上次联网更新  {cat.date}\n" + ("作业未收录  " + "、".join(missing) if missing else ""))
            except Exception as err:
                info.set(f"无法读取资料，请选择 MAA 目录。{err}")
        def choose():
            path = filedialog.askdirectory(parent=win, title="选择 MAA 安装目录或 resource 文件夹")
            if not path:
                return
            root = Path(path)
            if (root/"resource").is_dir():
                root /= "resource"
            try:
                from f07_vision import DeploymentVision
                cat = Catalog(root)
                if not (root/"Arknights-Tile-Pos/overview.json").is_file() or not cat.templates:
                    raise ValueError("缺少地图或职业模板")
                vision = DeploymentVision(root)
                NameReader(root)
            except Exception as err:
                messagebox.showerror("未切换资源", str(err), parent=win)
                return
            self._maa_dir = str(root)
            ex.maa_resource_dir, ex.vision, ex.level_pack = root, vision, None
            refresh()
        def download():
            btn.config(state="disabled")
            info.set("正在读取 MAA 官方 GitHub 干员资料…")
            result = []
            def worker():
                try:
                    result.append(f"已核对 {update_data()} 条干员及召唤物资料，下局生效。")
                except Exception as err:
                    result.append(f"未更新，保留本地资料。{err}")
            def poll():
                if not result:
                    win.after(150, poll)
                    return
                btn.config(state="normal")
                refresh()
                messagebox.showinfo("资料更新", result[0], parent=win)
            threading.Thread(target=worker, daemon=True).start()
            poll()
        row = tk.Frame(win)
        row.pack(fill="x")
        btn = tk.Button(row, text="联网更新干员资料", command=download)
        btn.pack(side="left")
        tk.Button(row, text="选择 MAA 目录", command=choose).pack(side="left", padx=8)
        tk.Button(row, text="完成", command=win.destroy).pack(side="right")
        tk.Label(win, text="更新只下载名称、职业和召唤关系。模型和模板随本机 MAA 更新。",
                 justify="left", wraplength=430).pack(anchor="w", pady=(10,0))
        refresh()

    def _manual_bind_dialog(self):
        if self.executor.is_running:
            messagebox.showinfo("提示", "执行期间如需绑定会自动弹窗。", parent=self.root)
            return
        if self.executor.job is None:
            messagebox.showinfo("提示", "请先加载一个作业 JSON。", parent=self.root)
            return
        names = sorted({a.name for a in self.executor.job.actions if a.kind == "Deploy"})
        if not names:
            messagebox.showinfo("提示", "当前作业没有部署动作。", parent=self.root)
            return
        try:
            cards = self.executor.scan_current_cards()
        except Exception as exc:
            messagebox.showerror("扫描部署栏失败", f"请确认明日方舟已进入战斗界面且未最小化：\n{exc}", parent=self.root)
            return
        if not cards:
            messagebox.showwarning("未检测到卡片", "未在当前明日方舟画面中识别到部署栏卡片（请进入战斗暂停界面后再试）。", parent=self.root)
            return

        cards = [c for c in cards if c.available and not c.cooling]
        if not cards:
            messagebox.showwarning("无法绑定", "当前没有可用卡片，请等冷却结束且费用足够后再绑定。", parent=self.root)
            return
        # Simple chooser for which operator name to bind
        win = tk.Toplevel(self.root)
        win.title("选择要绑定的干员/召唤物")
        win.configure(bg=self.BG)
        win.attributes("-topmost", True)
        tk.Label(win, text="点击要重新绑定的目标名（绿色表示已有保存头像）：", bg=self.BG, fg=self.FG, font=("Microsoft YaHei UI", 9)).pack(padx=12, pady=8)
        for n in names:
            has = n in self.executor.store.avatars
            tk.Button(
                win,
                text=f"{n}  ({'已保存' if has else '未绑定'})",
                bg="#065f46" if has else "#92400e",
                fg="#ffffff",
                relief="flat",
                font=("Microsoft YaHei UI", 9),
                padx=12,
                pady=4,
                command=lambda target=n: (win.destroy(), self._open_card_picker(target, cards, lambda c: self._save_manual_card(target, c))),
            ).pack(fill="x", padx=12, pady=3)

    def _save_manual_card(self, target_name: str, card: Card | None):
        if card is not None and card.available and not card.cooling:
            if self.executor.recheck_names:
                self._status_msg = "复测模式不写入头像，请先在「识别」中取消复测"
                return
            cat = self.executor.catalog
            key = cat.summon_key(target_name, self.executor.battlefield) if cat else None
            if key:
                self.executor.summons.save_avatar(key, card.avatar_bgra)
                self._status_msg = f"已更新召唤物「{key}」头像"
                return
            self.executor.store.save_avatar(target_name, card.avatar_bgra)
            self._status_msg = f"已更新保存「{target_name}」头像到 bindings.json"

    def _open_card_picker(self, target_name: str, cards: list[Card], on_done):
        win = tk.Toplevel(self.root)
        win.title(f"绑定目标：{target_name}")
        win.configure(bg=self.BG)
        win.attributes("-topmost", True)
        win.lift()
        win.focus_force()

        finished = {"v": False}

        def _finish(card):
            if not finished["v"]:
                finished["v"] = True
                try:
                    win.destroy()
                except Exception:
                    pass
                on_done(card)

        win.protocol("WM_DELETE_WINDOW", lambda: _finish(None))

        tk.Label(
            win,
            text=f"请点击下方部署栏中代表【{target_name}】的卡片：",
            bg=self.BG,
            fg=self.AMBER,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(padx=14, pady=(10, 6))

        grid = tk.Frame(win, bg=self.BG)
        grid.pack(padx=12, pady=6)
        photos = []
        for idx, card in enumerate(cards):
            # BGRA -> RGB for PIL
            rgba = card.avatar_bgra[:, :, [2, 1, 0, 3]]
            pil_img = Image.fromarray(rgba, mode="RGBA").resize((84, 84), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(pil_img)
            photos.append(photo)
            btn = tk.Button(
                grid,
                image=photo,
                text=f"#{idx}",
                compound="top",
                bg=self.CARD,
                fg=self.FG,
                activebackground="#0284c7",
                relief="flat",
                padx=4,
                pady=4,
                cursor="hand2",
                command=lambda c=card: _finish(c),
            )
            btn.grid(row=idx // 6, column=idx % 6, padx=4, pady=4)
        win._photos = photos  # keep references alive

        tk.Button(
            win, text="取消", command=lambda: _finish(None),
            bg="#475569", fg="#ffffff", relief="flat", font=("Microsoft YaHei UI", 9), padx=14, pady=4
        ).pack(pady=(4, 10))
        return win

    # ---- Drag & Window Controls ----

    def _start_drag(self, event):
        self._drag_xy = (event.x, event.y)

    def _do_drag(self, event):
        x = self.root.winfo_x() + event.x - self._drag_xy[0]
        y = self.root.winfo_y() + event.y - self._drag_xy[1]
        self.root.geometry(f"+{x}+{y}")

    def _restore_position(self, position):
        if isinstance(position, list) and len(position) == 2 and all(type(p) is int for p in position):
            x, y = position
            if 0 <= x < self.root.winfo_screenwidth() - 100 and 0 <= y < self.root.winfo_screenheight() - 50:
                self.root.geometry(f"+{x}+{y}")

    def _remember_position(self):
        pos = [self.root.winfo_x(), self.root.winfo_y()]
        if self.mini_mode:
            self._mini_position = pos
        else:
            self._full_position = pos

    def _toggle_mini(self):
        self._remember_position()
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
        self._restore_position(self._mini_position if self.mini_mode else self._full_position)

    def _apply_topmost(self):
        self.root.attributes("-topmost", bool(self.topmost_var.get()))

    def _apply_exec_opts(self):
        if self.executor.is_running:
            self._status_msg = "执行选项将在下一局生效"
            return
        self.executor.save_failure_images = bool(self.screens_var.get())
        self.executor.auto_begin_pause = bool(self.auto_begin_pause_var.get())
        self.executor.auto_resume = bool(self.auto_resume_var.get())
        self.executor.overshoot_tolerance = 1 if self.tolerance_var.get() else 0

    def _apply_handoff_mode(self):
        if self.executor.is_running:
            self.handoff_mode_var.set("auto" if self.proxy.handoff_frame == 0 else "3900")
            self._status_msg = "请在两局之间切换计帧方式"
            return
        val = 0 if self.handoff_mode_var.get() == "auto" else 3900
        self.proxy.handoff_frame = val
        self.proxy.set_handoff_frame(val)
        self._status_msg = "满费策略已切换为: " + ("全关卡通用 AUTO" if val == 0 else "6-2 预接管 F3900")

    def _run_bg(self, fn):
        if self._closing:
            return
        if self.executor.is_running:
            self._status_msg = "请先中止作业再操作外部工具"
            return
        if not self._tool_lock.acquire(blocking=False):
            self._status_msg = "正在处理上一次工具操作，请稍候"
            return

        def _worker():
            try:
                msgs = fn()
                if msgs:
                    self._status_msg = "；".join(msgs)
            except Exception as exc:
                self._status_msg = f"操作失败: {exc}"
            finally:
                self._tool_lock.release()
        threading.Thread(target=_worker, daemon=True).start()

    def _launch_missing_async(self):
        self._status_msg = "检查外置工具..."
        self._run_bg(lambda: self.supervisor.launch_missing(health=self._inspect(),
                     afa=self.external_afa, ruler=self.external_ruler))

    def _mode_help(self):
        messagebox.showinfo("整合版的运行方式",
            "默认使用内置操作和内置费用尺。开始前请从托盘退出旧 AFA。\n\n"
            "需要对照时，关闭总控台，再打开同目录的备用入口。\n"
            "操作不准可选「备用-外置AFA」，读帧异常可选「备用-外置费用尺」。\n"
            "「备用-双外置」同时使用两个原工具。\n\n"
            "兼容模式只关闭本次启动的外置工具，已有的会保留。", parent=self.root)

    def _inspect(self):
        return inspect_health(listeners=None if self.external_ruler else {}, visible_windows={})

    def _lost_capture(self, reason):
        if self.executor.is_running:
            self.executor.abort(reason)

    def _restart_ruler_async(self):
        if self.executor.is_running:
            self._status_msg = "重启费用尺会重置计帧，请先中止当前作业"
            return
        if not self.external_ruler:
            self._status_msg = "正在重新连接游戏窗口，计时已重置"
            self.proxy.restart()

    def _minimize_ruler(self):
        n = self.supervisor.minimize_ruler()
        self._status_msg = f"已最小化原费用尺窗口 ({n} 个)" if n else "未找到可见的原费用尺窗口"

    def _health_loop(self):
        offline_since = None
        while not self._stop_health.is_set():
            try:
                if self.executor.is_running and not self.proxy.telemetry()["upstream_connected"]:
                    offline_since = offline_since or time.monotonic()
                    if time.monotonic() - offline_since > 5:
                        self.executor.abort("费用尺断开超过 5 秒，请等连接恢复后再开始")
                else:
                    offline_since = None
                h = self._inspect()
                if self.executor.is_running and not self.external_afa and h.afa_pids:
                    self.executor.abort("检测到外置 AFA，已停止输入以避免按键冲突")
                if self.executor.is_running and self._afa_pid and h.afa_pids != [self._afa_pid]:
                    self.executor.abort("AFA 已退出或重新启动，请检查后再续跑")
                with self._health_lock:
                    self._health = h
            except Exception:
                pass
            self._stop_health.wait(1.5)

    def _tick_ui(self):
        if self._closing:
            return
        t = self.proxy.telemetry()
        ex = self.executor.status()
        sent = t["sent_frame"]
        raw = t["raw_frame"]
        state = t["battle_state"]
        # A masked or unreadable cost bar may contain an old raw value.
        # Keep that value out of the HUD, never invent an actionable sample.
        held = t.get("anchored") and not t["estimated"] and self._hud_frame is not None
        if held:
            sent = self._hud_frame
        else:
            self._hud_frame = sent
        tc = format_timecode(sent)
        f_txt = f"F{sent}" if type(sent) is int else "F----"

        state_text = STATE_NAMES.get(state, state)
        fresh = t["upstream_connected"] and not t.get("stale")
        if t["fault"]:
            badge_txt, badge_bg = "计时异常", "#b91c1c"
        elif not fresh:
            badge_txt, badge_bg = "等待画面", "#475569"
        elif held:
            badge_txt, badge_bg = "读数暂缺", "#92400e"
        elif t["estimated"]:
            badge_txt, badge_bg = "估算帧", "#b45309"
        elif not t["raw_run"]:
            badge_txt, badge_bg = "等待读数", "#475569"
        else:
            badge_txt, badge_bg = "费用尺", "#047857"

        self.hud_time.config(text=tc)
        self.hud_frame.config(text=f_txt)
        self.hud_target.config(text=f"→ F{ex.target_frame}" if ex.target_frame is not None and self.executor.is_running else "")
        self.hud_badge.config(text=badge_txt, bg=badge_bg)
        self.hud_detail.config(
            text=f"{state_text}    原尺 F{raw if raw is not None else '--'}    每秒 {t['fps']:.0f} 张画面    F8 停止输入    F9 标记问题"
        )

        self.mini_time.config(text=tc)
        self.mini_frame_lbl.config(text=f" {f_txt} ")
        self.mini_badge.config(text=badge_txt.split("·")[0], bg=badge_bg)
        mini_sub = state_text
        if self.executor.is_running:
            mini_sub = f"{min(ex.action_idx+1, ex.total_actions)}/{ex.total_actions} → F{ex.target_frame}  F8 停止  F9 标记"
            if self._mark_label and time.monotonic() < self._mark_until:
                mini_sub = "已记录 " + self._mark_label.split(" · ")[0]
        elif ex.phase == "ERROR":
            mini_sub = "出错，请展开"
        self.mini_state.config(text=mini_sub)

        # Executor controls & list sync
        running = self.executor.is_running
        self.job_menu.config(state="disabled" if running else "normal")
        self.continue_btn.config(state="disabled" if running or not self.executor.job else "normal")
        if running:
            self.start_btn.config(text="■ 中止执行", bg="#dc2626", state="normal")
        else:
            self.start_btn.config(text="▶ 开始执行", bg="#059669", state="normal" if self.executor.job else "disabled")

        phase_cn = {
            "IDLE": "空闲",
            "WAIT_FG": "等待切回游戏",
            "RUNNING": "巡航运行中",
            "STEPPING": "精确逐帧中",
            "ACTING": "执行动作中",
            "WAIT_BIND": "等待绑定卡片",
            "DONE": "全部完成",
            "ABORTED": "已中止",
            "ERROR": "执行出错",
        }.get(ex.phase, ex.phase)
        self.exec_phase_lbl.config(
            text=f"{phase_cn} ({ex.action_idx}/{ex.total_actions})",
            fg=self.GREEN if ex.phase == "DONE" else (self.RED if ex.phase == "ERROR" else self.ACCENT),
        )

        if self.executor.job is not None:
            if ex.phase in ("ERROR", "ABORTED"):
                self.guide.config(text=f"第 {min(ex.action_idx+1, ex.total_actions)} 步 · {ex.message}", fg=self.RED)
                if self._last_phase != ex.phase and self.mini_mode:
                    self._toggle_mini()
            elif running and ex.action_idx < ex.total_actions:
                action = self.executor.job.actions[ex.action_idx]
                detail = f"第 {ex.action_idx+1} 步   F{action.frame}   {action.label}"
                if ex.phase in ("WAIT_FG", "WAIT_BIND"):
                    detail = ex.message
                self.guide.config(text=detail, fg=self.AMBER)
            elif ex.phase == "DONE":
                checks = [str(a.index+1) for a in self.executor.job.actions if a.review]
                if checks:
                    self.guide.config(text=f"已执行完，请核对第 {'、'.join(checks)} 步的画面", fg=self.AMBER)
                else:
                    self.guide.config(text="本局完成。可打开「本局记录」查看每步落点", fg=self.GREEN)
        self._last_phase = ex.phase

        if self.executor.job is not None and ex.action_statuses != self._last_rendered_statuses:
            self._last_rendered_statuses = list(ex.action_statuses)
            self._render_action_list(self.executor.job, ex.action_statuses)

        if ex.logs != self._last_rendered_logs:
            self._last_rendered_logs = list(ex.logs)
            self.log_box.config(state="normal")
            self.log_box.delete("1.0", "end")
            self.log_box.insert("end", "\n".join(ex.logs[-10:]))
            self.log_box.see("end")
            self.log_box.config(state="disabled")

        hint = "按 F8 停止输入" if running else self._status_msg
        if self._mark_label and time.monotonic() < self._mark_until:
            hint = self._mark_label
        if ex.phase in ("ERROR", "ABORTED", "DONE"):
            hint = "可查看本局记录。若战斗还在，暂停后可从这里继续"
        self.event_lbl.config(text=hint)

        with self._health_lock:
            h = self._health
        if h is not None:
            self.lamps["ark"][0].config(fg=self.GREEN if h.arknights_pids else self.RED)
            can_control = len(h.afa_pids) == 1 if self.external_afa else not h.afa_pids
            self.lamps["afa"][0].config(fg=self.GREEN if can_control and not self.executor.input.settings_error else self.RED)
            if not self.external_ruler:
                self.lamps["ruler"][0].config(fg=self.GREEN if fresh else self.AMBER)
            elif len(h.ruler_pids) == 1 and h.ruler_pids[0] in h.ruler_port_pids:
                self.lamps["ruler"][0].config(fg=self.GREEN)
            elif h.ruler_pids:
                self.lamps["ruler"][0].config(fg=self.AMBER)
            else:
                self.lamps["ruler"][0].config(fg=self.RED)
            self.lamps["exec"][0].config(fg=self.GREEN if fresh and not t["fault"] else self.AMBER)
            warns = []
            if not can_control:
                warns.append("请确认仅运行一个 AFA" if self.external_afa else "请先右键托盘图标退出 AFA，避免按键冲突")
            if self.external_ruler:
                warns.extend(w for w in h.warnings if "费用尺" in w)
            elif not fresh and not self.proxy.error:
                warns.append(t["last_event"])
            elif t.get("needs_restart"):
                warns.append("本局计时已重置，请重新进关")
            if not h.arknights_pids:
                warns.append("请启动明日方舟")
            if self.proxy.error:
                warns.append(self.proxy.error)
            if self.executor.input.settings_error:
                warns.append(self.executor.input.settings_error)
            keys = self.executor.input.hotkeys
            owner = "AFA" if keys.auto_pause else ("F07" if self.executor.auto_begin_pause else "手动")
            mode = "允许晚 1 帧" if self.executor.overshoot_tolerance else "严格按帧"
            summary = f"开局暂停由 {owner} 负责    ·    {mode}    ·    步进 {keys.step_delay} 毫秒"
            if not self.external_afa:
                summary += f"    ·    技能 {keys.pause_skill.label}   撤退 {keys.pause_retreat.label}"
            self.warn_lbl.config(text="   ".join(warns) if warns else summary, fg=self.AMBER if warns else self.MUTED)

        self.root.after(100, self._tick_ui)

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        self.executor.abort()
        self._stop_health.set()
        self._remember_position()
        try:
            save_json(PREFS, {
                "job": str(self.executor.job.path) if self.executor.job else "",
                "position": self._full_position, "mini_position": self._mini_position,
                "topmost": self.topmost_var.get(), "begin_pause": self.auto_begin_pause_var.get(),
                "auto_resume": self.auto_resume_var.get(), "tolerance": self.tolerance_var.get(),
                "screens": self.screens_var.get(), "handoff": self.handoff_mode_var.get(),
                "auto_identify": self.executor.auto_identify, "maa_dir": self._maa_dir,
            })
        except OSError:
            pass
        self._finish_close()

    def _finish_close(self):
        if self.executor.is_running:
            self.root.after(50, self._finish_close)
            return
        self.root.withdraw()
        def shutdown():
            try:
                self.proxy.stop()
            finally:
                try:
                    with self._tool_lock:
                        self.supervisor.owned.close()
                finally:
                    self._shutdown_done.set()
        threading.Thread(target=shutdown, daemon=True).start()
        self._await_close()

    def _await_close(self):
        if self._shutdown_done.is_set():
            if self._timer:
                ctypes.windll.winmm.timeEndPeriod(1)
            for timer in self.root.tk.call("after", "info"):
                self.root.after_cancel(timer)
            self.root.destroy()
        else:
            self.root.after(40, self._await_close)

    def run(self):
        self.root.mainloop()


def main():
    from f07_resources import setup
    if "--check" in sys.argv:
        # Offline installation check, no capture session, hotkeys or game input.
        from f07_resources import validate
        from f07_capture import Ruler
        from f07_editor import JobEditor
        from f07_tile import LevelPack, TileProjection
        resource = resolve_maa_resource_dir(load_preferences().get("maa_dir", ""))
        validate(resource)
        window = tk.Tk()
        window.withdraw()
        window.update_idletasks()
        window.destroy()
        reader = Ruler()
        reader.open(0, 1., 1.)
        reader.close()
        levels = LevelPack(resource / "Arknights-Tile-Pos")
        job = JobSpec.load(ROOT / "F07/W01_6-2_Wang_S3_solo_v1.json")
        job.check_map(TileProjection(levels.load_level(job.stage_name)))
        (ROOT / "F07/check.log").write_text(f"OK  {job.title}  {len(job.actions)}", encoding="utf-8")
        return
    if os.name == "nt" and getattr(sys, "frozen", False) and not is_admin():
        launch = ctypes.windll.shell32.ShellExecuteW
        launch.restype = ctypes.c_ssize_t
        if launch(None, "runas", sys.executable, None, str(ROOT), 1) <= 32:
            messagebox.showerror("F07", "请允许管理员权限后重新启动。")
        return
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.restype = ctypes.c_void_p
        mutex = kernel.CreateMutexW(None, False, "Local\\F07NativeHub")
        if mutex and ctypes.get_last_error() == 183:
            messagebox.showinfo("F07", "已有帧操窗口，请先关闭再切换版本或模式。")
            return
    no_launch = "--no-launch" in sys.argv
    if not setup(load_preferences(), PREFS):
        return
    app = F07HubApp(auto_launch=not no_launch, external_afa="--external-afa" in sys.argv,
                    external_ruler="--external-ruler" in sys.argv)
    app.run()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        with (ROOT / "F07/startup.log").open("a", encoding="utf8") as log:
            traceback.print_exc(file=log)
        if "--check" in sys.argv:
            sys.exit(1)
        raise
