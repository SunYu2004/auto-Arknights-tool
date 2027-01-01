"""Edit a working copy of a job. No game input is sent from this window."""
import json
import tkinter as tk
from copy import deepcopy
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from f07_jobs import ACTION_NAMES, DIRECTIONS, JobAction, JobSpec
from f07_report import save_json
from f07_tile import LevelPack, TileProjection, resolve_maa_resource_dir


class JobEditor(tk.Toplevel):
    def __init__(self, hub, job):
        if not job:
            raise ValueError("请先选一份作业作为底稿")
        doc = json.loads(job.path.read_text(encoding="utf-8-sig"))
        pack = LevelPack((hub.executor.maa_resource_dir or resolve_maa_resource_dir()) / "Arknights-Tile-Pos")
        self.level = pack.load_level(job.stage_name)
        self.hub = hub
        self.source = job.path
        self.doc = doc
        self.undo_stack = []
        self.redo_stack = []
        self.index = 0
        super().__init__(hub.root)
        self.title(f"编辑作业   ·   {self.level.code}  {self.level.name}")
        self.configure(bg=hub.BG, padx=14, pady=14)
        self.transient(hub.root)
        self.attributes("-topmost", True)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.caption = tk.StringVar(value=job.title)
        self.original_title = job.title
        self.name_var = tk.StringVar()
        self.kind = tk.StringVar()
        self.frame = tk.StringVar()
        self.direction = tk.StringVar()
        self.location = tk.StringVar()
        self.note = tk.StringVar()
        self._build()
        self._refresh(0)

    def _row(self, parent):
        row = tk.Frame(parent, bg=self.hub.BG)
        row.pack(fill="x", pady=4)
        return row

    def _label(self, parent, text):
        tk.Label(parent, text=text, fg=self.hub.FG, bg=self.hub.BG,
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(0, 6))

    def _button(self, parent, text, fn, color="#334155"):
        tk.Button(parent, text=text, command=fn, bg=color, fg="white", relief="flat",
                  cursor="hand2", padx=8, pady=4, font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(0, 5))

    @property
    def actions(self):
        return self.doc["actions"]

    def _build(self):
        row = self._row(self)
        self._label(row, "作业名称")
        ttk.Entry(row, textvariable=self.caption, width=43).pack(side="left", padx=(0, 16))
        self._button(row, "撤销", lambda: self._restore(self.undo_stack, self.redo_stack))
        self._button(row, "重做", lambda: self._restore(self.redo_stack, self.undo_stack))
        self._button(row, "另存并加载", self._save, "#047857")

        body = self._row(self)
        left = tk.Frame(body, bg=self.hub.BG)
        left.pack(side="left", padx=(0, 12), fill="y")
        self.steps = tk.Listbox(left, width=35, height=18, exportselection=False,
                                bg="#0b1220", fg=self.hub.FG, selectbackground="#0369a1",
                                font=("Microsoft YaHei UI", 9), highlightthickness=0, relief="flat")
        self.steps.pack(fill="both", expand=True)
        self.steps.bind("<<ListboxSelect>>", self._select)
        row = self._row(left)
        self._button(row, "上移", lambda: self._move(-1))
        self._button(row, "下移", lambda: self._move(1))
        self._button(row, "复制", self._duplicate)
        self._button(row, "删除", self._delete)

        right = tk.Frame(body, bg=self.hub.BG)
        right.pack(side="left", anchor="n")
        row = self._row(right)
        self._label(row, "目标帧")
        ttk.Entry(row, textvariable=self.frame, width=9).pack(side="left", padx=(0, 8))
        self._button(row, "取当前帧", self._live_frame)
        ttk.Combobox(row, textvariable=self.kind, values=list(ACTION_NAMES.values()),
                     state="readonly", width=8).pack(side="left")
        row = self._row(right)
        self._label(row, "干员")
        names = sorted(set(self.hub.executor.store.avatars) | {a.get("name") for a in self.actions if a.get("name")})
        ttk.Combobox(row, textvariable=self.name_var, values=names, width=15).pack(side="left", padx=(0, 10))
        self._label(row, "朝向")
        ttk.Combobox(row, textvariable=self.direction, values=["上", "下", "左", "右", "无"],
                     state="readonly", width=5).pack(side="left")
        row = self._row(right)
        self._label(row, "点地图选格子")
        ttk.Entry(row, textvariable=self.location, width=9, state="readonly").pack(side="left", padx=(0, 6))
        self._button(row, "清空格子", lambda: self._loc(None))
        self.board = tk.Canvas(right, width=380, height=225, bg="#0b1220", highlightthickness=0)
        self.board.pack(fill="x")
        self.board.bind("<Button-1>", self._choose_tile)
        row = self._row(right)
        self._label(row, "说明")
        ttk.Entry(row, textvariable=self.note, width=36).pack(side="left")
        row = self._row(right)
        self._button(row, "更新这一步", lambda: self._apply(False), "#0369a1")
        self._button(row, "按帧插入新步骤", lambda: self._apply(True), "#047857")
        self._label(row, "同帧可调顺序")
        self.timeline = tk.Canvas(self, width=680, height=76, bg="#0b1220", highlightthickness=0)
        self.timeline.pack(fill="x")
        self.timeline.bind("<Button-1>", self._seek)
        self._label(self._row(self), "点时间轴定位步骤。编辑后点「更新这一步」或「按帧插入新步骤」，再另存作业。")

    def _loc(self, loc):
        self.location.set("" if loc is None else f"{loc[0]},{loc[1]}")
        self.board.delete("all")
        width, height = self.level.width, self.level.height
        self.cell = min(378 / width, 223 / height)
        for y in range(height):
            for x in range(width):
                tile = self.level.tile(x, y) or {}
                color = "#475569" if tile.get("heightType") else "#1e3347"
                if not tile.get("buildableType"):
                    color = "#182332"
                if loc and tuple(loc) == (x, y):
                    color = "#0284c7"
                left, top = x * self.cell, y * self.cell
                self.board.create_rectangle(left, top, left + self.cell, top + self.cell,
                                            fill=color, outline="#0b1220")
                if self.cell >= 22:
                    self.board.create_text(left + self.cell/2, top + self.cell/2, text=f"{x},{y}",
                                           fill="#f1f5f9", font=("Consolas", 8))

    def _choose_tile(self, event):
        loc = int(event.x // self.cell), int(event.y // self.cell)
        if self.level.tile(*loc) is not None:
            self._loc(loc)

    def _live_frame(self):
        try:
            self.frame.set(self.hub.executor.paused_position()[0])
        except ValueError as exc:
            messagebox.showinfo("取帧", str(exc), parent=self)

    def _refresh(self, index):
        self.steps.delete(0, "end")
        self.parsed = [JobAction.parse(i, row) for i, row in enumerate(self.actions)]
        for a in self.parsed:
            self.steps.insert("end", f"{a.index+1:02}   F{a.frame}   {a.label}")
        self.index = max(0, min(index, len(self.parsed)-1))
        self.steps.selection_set(self.index)
        self.steps.see(self.index)
        self._select()

    def _select(self, event=None):
        if self.steps.curselection():
            self.index = self.steps.curselection()[0]
        a = self.parsed[self.index]
        self.kind.set(ACTION_NAMES[a.kind])
        self.frame.set(a.frame)
        self.name_var.set(a.name)
        self.note.set(a.doc)
        self.direction.set(next(k for k, v in DIRECTIONS.items() if v == a.direction))
        self._loc(a.location)
        self.original_fields = self._fields()
        self.timeline.delete("all")
        self.points = []
        for i, label in enumerate(ACTION_NAMES.values()):
            y = 11 + i * 18
            self.timeline.create_text(22, y, text=label, fill="#94a3b8")
            self.timeline.create_line(50, y, 665, y, fill="#334155")
        for item in self.parsed:
            x = 54 + 606 * item.frame / max(1, self.parsed[-1].frame)
            y = 11 + 18 * list(ACTION_NAMES).index(item.kind)
            self.points.append((x, y))
            self.timeline.create_oval(x-4, y-4, x+4, y+4, fill="#38bdf8", outline="")
        x, y = self.points[self.index]
        self.timeline.create_line(x, 0, x, 76, fill="#fbbf24")
        self.timeline.create_oval(x-5, y-5, x+5, y+5, fill="#fbbf24", outline="")

    def _seek(self, event):
        def distance(i):
            x, y = self.points[i]
            return (event.x-x)**2 + (event.y-y)**2
        self._refresh(min(range(len(self.points)), key=distance))

    def _checkpoint(self):
        self.undo_stack.append((deepcopy(self.actions), self.index))
        self.redo_stack.clear()

    def _restore(self, source, dest):
        if source:
            dest.append((self.actions, self.index))
            self.doc["actions"], index = source.pop()
            self._refresh(index)

    def _move(self, delta):
        target = self.index + delta
        if 0 <= target < len(self.actions):
            if self.parsed[target].frame != self.parsed[self.index].frame:
                messagebox.showinfo("调整顺序", "不同帧的动作请修改目标帧，同帧动作可以直接上移或下移。", parent=self)
                return
            self._checkpoint()
            self.actions.insert(target, self.actions.pop(self.index))
            self._refresh(target)

    def _duplicate(self):
        self._checkpoint()
        self.actions.insert(self.index+1, deepcopy(self.actions[self.index]))
        self._refresh(self.index+1)

    def _delete(self):
        if len(self.actions) > 1:
            self._checkpoint()
            self.actions.pop(self.index)
            self._refresh(self.index)

    def _fields(self):
        return tuple(v.get() for v in (self.kind, self.frame, self.name_var, self.note, self.direction, self.location))

    def _apply(self, append):
        raw = {} if append else dict(self.actions[self.index])
        raw.update(type=self.kind.get(), frame=self.frame.get(), name=self.name_var.get(), doc=self.note.get())
        raw["direction"] = self.direction.get()
        raw["location"] = self.location.get().split(",") if self.location.get() else None
        try:
            action = JobAction.parse(self.index, raw)
        except ValueError as exc:
            messagebox.showerror("检查动作", str(exc), parent=self)
            return False
        raw.update(type=action.kind, frame=action.frame, direction=action.direction)
        if action.location:
            raw["location"] = list(action.location)
        else:
            raw.pop("location")
        self._checkpoint()
        if append:
            self.actions.append(raw)
        else:
            self.actions[self.index] = raw
        self.actions.sort(key=lambda item: int(item["frame"]))
        self._refresh(next(i for i, item in enumerate(self.actions) if item is raw))
        return True

    def _save(self):
        if self._fields() != self.original_fields and not self._apply(False):
            return
        try:
            self.doc["doc"] = dict(self.doc.get("doc") or {}, title=self.caption.get())
            JobSpec.parse(self.source, self.doc).check_map(TileProjection(self.level))
            dest = filedialog.asksaveasfilename(parent=self, title="另存作业", defaultextension=".json",
                     initialdir=str(self.source.parent), initialfile=self.source.stem + "_修改.json",
                     filetypes=[("帧操作业", "*.json")])
            if not dest:
                return
            path = Path(dest)
            if path.name.lower() in ("bindings.json", "config.json", "config.example.json", "preferences.json", "hub_config.json"):
                raise ValueError("这个文件名用于工具设置，请另选名称")
            save_json(path, self.doc)
        except Exception as exc:
            messagebox.showerror("作业未保存", str(exc), parent=self)
            return
        self.destroy()
        self.hub._refresh_job_menu()
        self.hub._load_job_path(path)

    def _close(self):
        changed = self.undo_stack or self._fields() != self.original_fields or self.caption.get() != self.original_title
        if changed and not messagebox.askyesno("退出编辑", "放弃未保存的修改？", parent=self):
            return
        self.destroy()
