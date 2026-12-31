"""F07 v3.0 Unified Control Hub + Native In-Process Frame Executor + Floating Frame HUD.

Zero dependency on OperationReplicator (repl-app.exe):
- Runs embedded F07 continuation engine (2606 -> memory + optional 2607) in background asyncio thread.
- Runs NativeExecutor in-process directly off the memory frame feed (0 TCP jump, 0 SO_RCVTIMEO=2ms).
- Supervises AFA + CostBarRuler only (no repl-app.exe ghosts).
- Includes interactive 1-click visual avatar card picker (compatible with F07/bindings.json).
"""
import asyncio
import ctypes
import os
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

from PIL import Image, ImageTk

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import f07
from f07_exec import JobSpec, NativeExecutor
from f07_supervisor import ToolSupervisor, inspect_health, load_hub_config
from f07_vision import Card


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
    skip = {"config.json", "config.example.json", "bindings.json", "hub_config.json"}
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
                auto_resume=False,  # Handled natively by NativeExecutor in v3.0
            )
            if self.snapshot_listener is not None:
                self.server.add_snapshot_listener(self.snapshot_listener)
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
                "auto_resume_enabled": True,
                "resumes_confirmed": 0,
                "fps": 0.0,
                "last_event": self.error or "正在启动帧引擎...",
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

        self.executor = NativeExecutor(
            bindings_path=ROOT / "F07" / "bindings.json",
            on_need_binding=self._blocking_bind_prompt,
            overshoot_tolerance=1,
            auto_resume=True,
        )

        self.proxy = ProxyThread(
            handoff_frame=0,
            snapshot_listener=self.executor.on_snapshot,
        )
        self.proxy.start()

        self.root = tk.Tk()
        self.root.title("F07 v3.0 原生帧操总控台" + (" [管理员]" if self.elevated else " [非管理员]"))
        self.root.configure(bg=self.BG)
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)

        self.topmost_var = tk.BooleanVar(value=True)
        self.auto_begin_pause_var = tk.BooleanVar(value=True)
        self.auto_resume_var = tk.BooleanVar(value=True)
        self.tolerance_var = tk.BooleanVar(value=True)
        self.handoff_mode_var = tk.StringVar(value="auto")
        self.job_choice_var = tk.StringVar(value="")
        self.mini_mode = False
        self._drag_xy = (0, 0)
        self._health = None
        self._health_lock = threading.Lock()
        self._stop_health = threading.Event()
        self._status_msg = "就绪（v3.0 内存直连，无需原版复刻器）" if not self.proxy.error else f"启动失败: {self.proxy.error}"
        self._job_paths: dict[str, Path] = {}
        self._last_rendered_statuses: list[str] = []
        self._last_rendered_logs: list[str] = []

        self._build_ui()
        self._refresh_job_menu(auto_load_first=True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        threading.Thread(target=self._health_loop, daemon=True).start()
        if auto_launch and not self.proxy.error:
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
            ("afa", "AFA"),
            ("ruler", "费用尺 2606"),
            ("exec", "原生执行器"),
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
        for text, cmd, bg in (
            ("补齐AFA/尺子", self._launch_missing_async, "#0284c7"),
            ("重启尺子", self._restart_ruler_async, "#475569"),
            ("隐藏尺子", self._minimize_ruler, "#334155"),
            ("清僵尸", self._cleanup_zombies_async, "#92400e"),
            ("迷你悬浮", self._toggle_mini, "#0f766e"),
        ):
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

        ctrl_row = tk.Frame(exec_card, bg=self.CARD)
        ctrl_row.pack(fill="x", pady=(0, 6))
        self.start_btn = tk.Button(
            ctrl_row, text="▶ 开始执行", command=self._toggle_exec,
            bg="#059669", fg="#ffffff", relief="flat", font=("Microsoft YaHei UI", 10, "bold"), padx=14, pady=4, cursor="hand2"
        )
        self.start_btn.pack(side="left")
        tk.Button(
            ctrl_row, text="手动绑定头像", command=self._manual_bind_dialog,
            bg="#6d28d9", fg="#ffffff", relief="flat", font=("Microsoft YaHei UI", 9), padx=10, pady=5, cursor="hand2"
        ).pack(side="left", padx=(8, 0))
        self.exec_phase_lbl = tk.Label(ctrl_row, text="空闲", bg=self.CARD, fg=self.ACCENT, font=("Microsoft YaHei UI", 9, "bold"))
        self.exec_phase_lbl.pack(side="right")

        # Action list
        list_frame = tk.Frame(exec_card, bg="#0b1220")
        list_frame.pack(fill="x", pady=(0, 6))
        self.action_list = tk.Listbox(
            list_frame, height=8, width=64, bg="#0b1220", fg=self.FG,
            selectbackground="#1e3a5f", selectforeground="#ffffff",
            font=("Consolas", 9), relief="flat", highlightthickness=0, activestyle="none"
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
            opt_row1, text="开局自动暂停", variable=self.auto_begin_pause_var, command=self._apply_exec_opts,
            bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
            font=("Microsoft YaHei UI", 8)
        ).pack(side="left", padx=(6, 0))
        tk.Checkbutton(
            opt_row1, text="末动作自动继续", variable=self.auto_resume_var, command=self._apply_exec_opts,
            bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
            font=("Microsoft YaHei UI", 8)
        ).pack(side="left", padx=(6, 0))
        tk.Checkbutton(
            opt_row1, text="步进+1帧容差", variable=self.tolerance_var, command=self._apply_exec_opts,
            bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
            font=("Microsoft YaHei UI", 8)
        ).pack(side="left", padx=(6, 0))

        opt_row2 = tk.Frame(exec_card, bg=self.CARD)
        opt_row2.pack(fill="x", pady=(2, 0))
        tk.Label(opt_row2, text="满费接管:", bg=self.CARD, fg=self.MUTED, font=("Microsoft YaHei UI", 8)).pack(side="left")
        for val, text in (("auto", "全关卡通用(AUTO)"), ("3900", "6-2 预接管(F3900)")):
            tk.Radiobutton(
                opt_row2, text=text, value=val, variable=self.handoff_mode_var, command=self._apply_handoff_mode,
                bg=self.CARD, fg=self.FG, selectcolor=self.BG, activebackground=self.CARD, activeforeground=self.FG,
                font=("Microsoft YaHei UI", 8)
            ).pack(side="left", padx=(6, 0))

        # 4. Compact execution log box
        self.log_box = tk.Text(
            self.full_frame, height=4, width=66, bg="#0b1220", fg="#7dd3fc",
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
        if auto_load_first and files:
            self._select_job_name(files[0].name)

    def _select_job_name(self, name: str):
        p = self._job_paths.get(name)
        if p is None:
            return
        self.job_choice_var.set(name)
        self._load_job_path(p)

    def _browse_job(self):
        fn = filedialog.askopenfilename(
            title="选择作业 JSON",
            initialdir=str(ROOT / "F07"),
            filetypes=[("JSON 作业文件", "*.json"), ("所有文件", "*.*")],
        )
        if not fn:
            return
        p = Path(fn)
        self._job_paths[p.name] = p
        self.job_choice_var.set(p.name)
        self._load_job_path(p)

    def _load_job_path(self, path: Path):
        try:
            job = self.executor.load_job(path)
            self._last_rendered_statuses = []
            self._render_action_list(job, [a.status for a in job.actions])
            av_count = len(self.executor.store.avatars)
            missing = sorted({a.name for a in job.actions if a.kind == "Deploy" and a.name not in self.executor.store.avatars})
            if missing:
                self._status_msg = f"已加载 {job.title}（缺头像: {', '.join(missing)}，运行时自动弹窗绑定）"
            else:
                self._status_msg = f"已加载 {job.title}（已匹配全部 {av_count} 个已保存头像）"
        except Exception as exc:
            self._status_msg = f"加载作业失败: {exc}"
            messagebox.showerror("加载作业失败", str(exc), parent=self.root)

    def _render_action_list(self, job: JobSpec, statuses: list[str]):
        self.action_list.delete(0, "end")
        active_idx = None
        for idx, act in enumerate(job.actions):
            st = statuses[idx] if idx < len(statuses) else "pending"
            icon = {"done": "✓", "active": "▶", "failed": "✗", "skipped": "-"}.get(st, " ")
            loc_s = f"({act.location[0]},{act.location[1]})" if act.location else ""
            dir_s = f" {act.direction}" if act.kind == "Deploy" and act.direction != "None" else ""
            kind_cn = {"Deploy": "部署", "Skill": "技能", "Retreat": "撤退", "Output": "提示"}.get(act.kind, act.kind)
            doc_s = f" · {act.doc}" if act.doc else ""
            line = f"[{icon}] F{act.frame:<4d} {kind_cn} {act.name:<6s} {loc_s}{dir_s}{doc_s}"
            self.action_list.insert("end", line)
            color = {"done": self.GREEN, "active": self.AMBER, "failed": self.RED}.get(st, self.FG)
            self.action_list.itemconfig(idx, fg=color)
            if st == "active":
                active_idx = idx
        if active_idx is not None:
            self.action_list.see(active_idx)

    def _toggle_exec(self):
        if self.executor.is_running:
            self.executor.abort()
            self._status_msg = "正在中止执行..."
            return
        try:
            self._apply_exec_opts()
            self.executor.start()
            self._status_msg = "原生执行器已启动，请切回明日方舟窗口！"
        except Exception as exc:
            self._status_msg = f"启动失败: {exc}"
            messagebox.showerror("启动失败", str(exc), parent=self.root)

    def _blocking_bind_prompt(self, target_name: str, cards: list[Card]) -> Card | None:
        """Called from executor worker thread when an operator/summon avatar needs manual selection."""
        done = threading.Event()
        result: dict[str, Card | None] = {"card": None}

        def _show():
            self._open_card_picker(target_name, cards, lambda c: (result.__setitem__("card", c), done.set()))

        self.root.after(0, _show)
        while not done.is_set() and self.executor.is_running:
            done.wait(0.1)
        return result["card"]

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
        if card is not None:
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

    # ---- Drag & Window Controls ----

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

    def _apply_exec_opts(self):
        self.executor.auto_begin_pause = bool(self.auto_begin_pause_var.get())
        self.executor.auto_resume = bool(self.auto_resume_var.get())
        self.executor.overshoot_tolerance = 1 if self.tolerance_var.get() else 0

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
        self._status_msg = "正在补齐 AFA 与费用尺..."
        self._run_bg(lambda: self.supervisor.launch_missing(include_repl=False))

    def _cleanup_zombies_async(self):
        self._status_msg = "正在清理多余/僵尸进程..."
        self._run_bg(self.supervisor.cleanup_zombies)

    def _restart_ruler_async(self):
        self._status_msg = "正在重启单实例费用尺..."
        self._run_bg(self.supervisor.restart_ruler)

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
        ex = self.executor.status()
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

        self.hud_time.config(text=tc)
        self.hud_frame.config(text=f_txt)
        self.hud_target.config(text=f"→ F{ex.target_frame}" if ex.target_frame is not None and self.executor.is_running else "")
        self.hud_badge.config(text=badge_txt, bg=badge_bg)
        self.hud_detail.config(
            text=f"状态: {state}  |  原尺: F{raw if raw is not None else '--'} ({'有效' if t['raw_run'] else '无效'})  |  {t['fps']:.1f} fps"
        )

        self.mini_time.config(text=tc)
        self.mini_frame_lbl.config(text=f" {f_txt} ")
        self.mini_badge.config(text=badge_txt.split("·")[0], bg=badge_bg)
        mini_sub = f"{ex.action_idx}/{ex.total_actions} {ex.phase}" if self.executor.is_running else state
        self.mini_state.config(text=mini_sub)

        # Executor controls & list sync
        if self.executor.is_running:
            self.start_btn.config(text="■ 中止执行", bg="#dc2626")
        else:
            self.start_btn.config(text="▶ 开始执行", bg="#059669")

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

        self.event_lbl.config(text=f"帧引擎: {t['last_event']}   |   {self._status_msg}")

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
            self.lamps["exec"][0].config(
                fg=self.GREEN if (not self.proxy.error and t["upstream_connected"]) else (self.AMBER if not self.proxy.error else self.RED)
            )
            warns = [w for w in h.warnings if "幽灵复刻器" not in w]
            self.warn_lbl.config(text="\n".join(warns) if warns else "v3.0 链路正常（内存直连模式，无需开启原版复刻器）。")

        self.root.after(100, self._tick_ui)

    def _on_close(self):
        self.executor.abort()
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
