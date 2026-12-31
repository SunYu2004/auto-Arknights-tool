"""F07 v3.0 Native In-Process Frame Replicator Engine.

Replaces OperationReplicator (repl-app.exe) completely:
- Consumes frames directly in memory from f07.ProxyServer (zero loopback TCP, zero SO_RCVTIMEO=2ms,
  zero kernel-mode '分析已停滞' deadlocks, zero unkillable 0.1MB Task Manager ghosts).
- Anti-overshoot stepping pulse logic: waits >=180ms before treating an unmoved pause as delta=0,
  eliminating repl-app's premature two_paused_samples double-pulse overshoot bug.
- Native support for standard OperationReplicator JSON jobs (Deploy / Skill / Retreat / Output,
  deferred_targets like 棋子, after_last_action=resume).
"""
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from f07_input import (
    AFTER_DIRECTION_MS,
    AFTER_DROP_MS,
    AfaHotkeys,
    ArknightsInput,
    ClientGeometry,
    build_deploy_gesture,
    precise_sleep,
)
from f07_tile import (
    LevelPack,
    Point,
    TileProjection,
    Viewport,
    is_on_screen,
    read_arknights_ui_scaler,
    resolve_maa_resource_dir,
)
from f07_vision import (
    AvatarStore,
    Card,
    DeploymentVision,
    capture_window_client_bgra,
    resample_to_reference,
)

PAUSED_STATES = {"1x_paused", "2x_paused", "0.2x_paused"}
RUNNING_STATES = {"1x_running", "2x_running", "0.2x_running"}


@dataclass
class JobAction:
    index: int
    kind: str  # "Deploy" | "Skill" | "Retreat" | "Output"
    frame: int
    name: str
    location: tuple[int, int] | None = None
    direction: str = "None"
    doc: str = ""
    status: str = "pending"  # "pending" | "active" | "done" | "skipped" | "failed"


@dataclass
class JobSpec:
    path: Path
    stage_name: str
    title: str
    details: str
    after_last_action: str
    deferred_targets: set[str]
    opers: list[dict]
    actions: list[JobAction]

    @classmethod
    def load(cls, path: Path) -> "JobSpec":
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        stage_name = str(data.get("stage_name") or "").strip()
        if not stage_name:
            raise ValueError(f"作业文件缺少 stage_name: {p.name}")
        doc = data.get("doc") or {}
        fr = data.get("frame_replicator") or {}
        deferred = {str(x).strip() for x in (fr.get("deferred_targets") or []) if str(x).strip()}
        after_last = str(fr.get("after_last_action") or "resume").strip().lower()

        raw_actions = data.get("actions") or []
        actions: list[JobAction] = []
        for idx, a in enumerate(raw_actions):
            atype = str(a.get("type") or "").strip()
            if atype in ("UseSkill", "Skill"):
                kind = "Skill"
            elif atype == "Deploy":
                kind = "Deploy"
            elif atype == "Retreat":
                kind = "Retreat"
            elif atype == "Output":
                kind = "Output"
            else:
                raise ValueError(f"不支持的动作类型: {atype!r} (index={idx})")
            loc_raw = a.get("location")
            loc = (int(loc_raw[0]), int(loc_raw[1])) if isinstance(loc_raw, (list, tuple)) and len(loc_raw) == 2 else None
            actions.append(
                JobAction(
                    index=idx,
                    kind=kind,
                    frame=int(a["frame"]),
                    name=str(a.get("name") or "").strip(),
                    location=loc,
                    direction=str(a.get("direction") or "None").strip(),
                    doc=str(a.get("doc") or "").strip(),
                )
            )
        actions.sort(key=lambda x: (x.frame, x.index))
        return cls(
            path=p,
            stage_name=stage_name,
            title=str(doc.get("title") or p.stem),
            details=str(doc.get("details") or ""),
            after_last_action=after_last,
            deferred_targets=deferred,
            opers=list(data.get("opers") or []),
            actions=actions,
        )


@dataclass
class ExecStatus:
    phase: str = "IDLE"  # IDLE | WAIT_FG | RUNNING | STEPPING | ACTING | WAIT_BIND | DONE | ABORTED | ERROR
    job_title: str = ""
    stage_name: str = ""
    action_idx: int = 0
    total_actions: int = 0
    target_frame: int | None = None
    live_frame: int | None = None
    message: str = "未开始"
    action_statuses: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)


class NativeExecutor:
    """In-process memory-direct frame replicator engine.

    Dependencies (input_adapter, vision, capture_fn, sleep_fn) are injectable for deterministic testing.
    """

    STEP_LEAD_FRAMES = 6
    PAUSE_SETTLE_S = 0.35           # Cooldown after PressPause(f) so AFA macro finishes before first step_1x(r)!
    STEP_MIN_DELTA0_WAIT_S = 0.18   # Never misjudge delta=0 before AFA's ~50ms key dispatch lands!
    STEP_MAX_WAIT_S = 0.45
    STEP_RUNAWAY_S = 0.14           # Emergency re-pause if a 30ms step stays in 1x_running >140ms
    STEP_COOLDOWN_S = 0.25          # Calm cooldown between AFA step pulses (prevents AHK hotkey collisions)
    FRAME_STALL_TIMEOUT_S = 3.0
    POST_DEPLOY_WAIT_S = 1.8
    POST_AFA_SKILL_WAIT_S = 0.38

    def __init__(
        self,
        bindings_path: Path | None = None,
        maa_resource_dir: Path | None = None,
        input_adapter: ArknightsInput | None = None,
        vision: DeploymentVision | None = None,
        capture_fn: Callable[[int], object] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        on_need_binding: Callable[[str, list[Card]], Card | None] | None = None,
        overshoot_tolerance: int = 1,
        auto_resume: bool = True,
    ):
        root = Path(__file__).resolve().parent
        self.bindings_path = Path(bindings_path) if bindings_path else (root / "F07" / "bindings.json")
        self.maa_resource_dir = Path(maa_resource_dir) if maa_resource_dir else None
        self.input = input_adapter or ArknightsInput()
        self.vision = vision
        self.capture_fn = capture_fn or capture_window_client_bgra
        self.sleep_fn = sleep_fn or precise_sleep
        self.on_need_binding = on_need_binding
        self.overshoot_tolerance = max(0, int(overshoot_tolerance))
        self.auto_resume = auto_resume
        self.auto_begin_pause = True
        self._saw_battle_begin_ns = 0
        self._auto_paused_begin_ns = 0
        self._f0_catcher_active = False
        self._exec_log_path = root / "F07" / "f07_exec.log"

        self.store = AvatarStore(self.bindings_path)
        self.job: JobSpec | None = None
        self.level_pack: LevelPack | None = None
        self.projection: TileProjection | None = None
        self.viewport: Viewport | None = None
        self.geom: ClientGeometry | None = None
        self.hwnd: int = 0
        self.battlefield: dict[str, tuple[int, int]] = {}

        # Live frame mailbox (updated directly in memory by f07.ProxyServer)
        self._cond = threading.Condition()
        self._latest_snap: dict | None = None
        self._latest_rx_ns: int = 0
        self._snap_seq: int = 0

        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._status_lock = threading.Lock()
        self._status = ExecStatus()
        self._log_ring: list[str] = []

    def _log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self._status_lock:
            self._log_ring.append(line)
            if len(self._log_ring) > 120:
                self._log_ring = self._log_ring[-120:]
            self._status.message = msg
            self._status.logs = list(self._log_ring[-30:])
        try:
            self._exec_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._exec_log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _set_phase(self, phase: str, msg: str | None = None, action_idx: int | None = None, target_frame: int | None = None):
        with self._status_lock:
            self._status.phase = phase
            if msg is not None:
                self._status.message = msg
            if action_idx is not None:
                self._status.action_idx = action_idx
            if target_frame is not None or phase in ("IDLE", "DONE", "ABORTED", "ERROR"):
                self._status.target_frame = target_frame
            if self.job is not None:
                self._status.action_statuses = [a.status for a in self.job.actions]

    def status(self) -> ExecStatus:
        with self._status_lock:
            return ExecStatus(
                phase=self._status.phase,
                job_title=self._status.job_title,
                stage_name=self._status.stage_name,
                action_idx=self._status.action_idx,
                total_actions=self._status.total_actions,
                target_frame=self._status.target_frame,
                live_frame=self._status.live_frame,
                message=self._status.message,
                action_statuses=list(self._status.action_statuses),
                logs=list(self._status.logs),
            )

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def load_job(self, path: Path) -> JobSpec:
        if self.is_running:
            raise RuntimeError("请先中止当前复刻再切换作业")
        job = JobSpec.load(path)
        self.job = job
        self.store.load()
        with self._status_lock:
            self._status = ExecStatus(
                phase="IDLE",
                job_title=job.title,
                stage_name=job.stage_name,
                action_idx=0,
                total_actions=len(job.actions),
                target_frame=job.actions[0].frame if job.actions else None,
                message=f"已加载作业: {job.title} ({len(job.actions)} 个动作)",
                action_statuses=[a.status for a in job.actions],
                logs=list(self._log_ring[-30:]),
            )
        self._log(f"加载作业: {job.title} | 关卡 {job.stage_name} | {len(job.actions)} 个动作")
        return job

    def on_snapshot(self, snap: dict, rx_ns: int):
        """Memory-direct frame callback invoked by f07.ProxyServer on every frame."""
        with self._cond:
            self._latest_snap = snap
            self._latest_rx_ns = rx_ns
            self._snap_seq += 1
            self._cond.notify_all()
        f = snap.get("totalElapsedFrames")
        st = snap.get("battleState")
        if type(f) is int:
            with self._status_lock:
                self._status.live_frame = f

        # Built-in exact F0 auto-pause on battle start!
        # Fires during BOTH idle AND WAIT_FG (so user can click Start in squad screen, then click 开始行动).
        in_wait_fg = self.is_running and self._status.phase == "WAIT_FG"
        can_auto_begin = self.auto_begin_pause and (not self.is_running or in_wait_fg)
        if st == "battle_begin":
            self._saw_battle_begin_ns = rx_ns
        elif st == "before_or_after_battle" and can_auto_begin and not self._f0_catcher_active:
            if (rx_ns - self._auto_paused_begin_ns) >= 5_000_000_000:
                self._saw_battle_begin_ns = rx_ns
                self._f0_catcher_active = True
                threading.Thread(target=self._run_f0_begin_catcher, daemon=True).start()
        elif (
            can_auto_begin
            and not self._f0_catcher_active
            and st == "1x_running"
            and type(f) is int
            and f <= 3
            and snap.get("isRunning") is True
            and self._saw_battle_begin_ns > 0
            and (rx_ns - self._saw_battle_begin_ns) <= 6_000_000_000
            and (rx_ns - self._auto_paused_begin_ns) >= 5_000_000_000
        ):
            self._auto_paused_begin_ns = rx_ns
            self._saw_battle_begin_ns = 0
            threading.Thread(target=self._dispatch_auto_begin_pause, daemon=True).start()

    def _run_f0_begin_catcher(self):
        """Catch exact F0 pause right as BattleOfficiallyBegin HUD icon appears (~1.3-1.5s after before_or_after_battle)."""
        try:
            if not self.input.is_elevated():
                return
            hwnd = self.hwnd or self.input.find_game_window()
            if not hwnd:
                return
            # Ensure vision template + viewport are ready for fast HUD check
            if self.vision is None:
                try:
                    if self.maa_resource_dir is None:
                        self.maa_resource_dir = resolve_maa_resource_dir()
                    self.vision = DeploymentVision(self.maa_resource_dir)
                except Exception:
                    pass
            try:
                geom = self.input.get_client_geometry(hwnd)
                vp = Viewport(geom.width, geom.height, read_arknights_ui_scaler())
            except Exception:
                vp = None

            t0 = time.monotonic()
            # Intro animation after before_or_after_battle takes ~1.55s; start polling HUD at 0.7s
            while time.monotonic() - t0 < 2.8:
                if self.is_running and self._status.phase != "WAIT_FG":
                    return
                snap, _, _ = self._get_snap()
                st = snap.get("battleState") if snap else None
                if st in PAUSED_STATES:
                    # Already paused (e.g. by AFA) -> done!
                    self._auto_paused_begin_ns = time.perf_counter_ns()
                    return
                if not self.input.is_game_foreground(hwnd):
                    self.sleep_fn(0.05)
                    continue

                elapsed = time.monotonic() - t0
                hud_ready = False
                if st == "1x_running":
                    hud_ready = True
                elif elapsed >= 0.75 and self.vision is not None and vp is not None:
                    try:
                        bgra = self.capture_fn(hwnd)
                        ref = resample_to_reference(bgra, vp)
                        hud_ready = self.vision.battle_hud_visible(ref, vp)
                    except Exception:
                        hud_ready = False

                if hud_ready:
                    self._auto_paused_begin_ns = time.perf_counter_ns()
                    self.input.pause_battle()
                    self._log(f"开局精准 F0 暂停：HUD 就绪 (+{elapsed:.2f}s)，已发送 {self.input.hotkeys.press_pause.label}")
                    # Verify it actually paused within 220ms; retry once if still running
                    self.sleep_fn(0.22)
                    snap2, _, _ = self._get_snap()
                    if snap2 and snap2.get("battleState") == "1x_running" and self.input.is_game_foreground(hwnd):
                        self.input.pause_battle()
                        self._log("开局自动暂停补发确认")
                    return
                self.sleep_fn(0.025)
        except Exception as exc:
            self._log(f"开局精准暂停异常: {exc}")
        finally:
            self._f0_catcher_active = False

    def _dispatch_auto_begin_pause(self):
        try:
            if not self.input.is_elevated():
                return
            hwnd = self.hwnd or self.input.find_game_window()
            if not hwnd or not self.input.is_game_foreground(hwnd):
                return
            self.input.pause_battle()
            self._log(f"开局自动暂停：检测到进入战斗 F0，已发送 {self.input.hotkeys.press_pause.label}")
        except Exception as exc:
            self._log(f"开局自动暂停失败: {exc}")

    def _get_snap(self) -> tuple[dict | None, int, int]:
        with self._cond:
            return self._latest_snap, self._latest_rx_ns, self._snap_seq

    def _wait_next_snap(self, after_seq: int, timeout_s: float) -> tuple[dict | None, int]:
        deadline = time.monotonic() + timeout_s
        with self._cond:
            while self._snap_seq <= after_seq and not self._stop_evt.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None, self._snap_seq
                self._cond.wait(timeout=min(rem, 0.05))
            if self._stop_evt.is_set():
                return None, self._snap_seq
            return self._latest_snap, self._snap_seq

    @staticmethod
    def _is_trustworthy(snap: dict | None) -> bool:
        if not isinstance(snap, dict):
            return False
        return (
            snap.get("isRunning") is True
            and snap.get("cursorBlocked") is False
            and type(snap.get("totalElapsedFrames")) is int
            and type(snap.get("currentFrame")) is int
        )

    def _ensure_resources(self, stage_name: str):
        if self.maa_resource_dir is None:
            self.maa_resource_dir = resolve_maa_resource_dir()
        if self.level_pack is None:
            self.level_pack = LevelPack(self.maa_resource_dir / "Arknights-Tile-Pos")
        if self.vision is None:
            self.vision = DeploymentVision(self.maa_resource_dir)
        lvl = self.level_pack.load_level(stage_name)
        self.projection = TileProjection(lvl)

    def start(self, job: JobSpec | None = None):
        if self.is_running:
            raise RuntimeError("执行器已在运行中")
        if job is not None:
            self.job = job
        if self.job is None:
            raise RuntimeError("请先加载作业 JSON 文件")
        for a in self.job.actions:
            a.status = "pending"
        self.battlefield.clear()
        self.store.load()
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_worker, daemon=True)
        self._thread.start()

    def abort(self):
        self._stop_evt.set()
        with self._cond:
            self._cond.notify_all()
        self.input.release_touch_if_down()

    def _check_abort(self):
        if self._stop_evt.is_set():
            raise InterruptedError("用户手动中止")

    def _ensure_fg_or_raise(self):
        if not self.input.is_game_foreground(self.hwnd):
            raise RuntimeError("明日方舟窗口已切出前台，已安全中止（防止向其他窗口误发按键）")

    def scan_current_cards(self) -> list[Card]:
        """Capture current Arknights client window and scan deployment bar cards."""
        if self.hwnd == 0:
            self.hwnd = self.input.find_game_window()
        if self.hwnd == 0:
            raise RuntimeError("找不到明日方舟窗口，请先启动游戏")
        if self.geom is None or self.viewport is None:
            self.geom = self.input.get_client_geometry(self.hwnd)
            ui_scaler = read_arknights_ui_scaler()
            self.viewport = Viewport(self.geom.width, self.geom.height, ui_scaler)
        if self.vision is None:
            if self.maa_resource_dir is None:
                self.maa_resource_dir = resolve_maa_resource_dir()
            self.vision = DeploymentVision(self.maa_resource_dir)
        bgra = self.capture_fn(self.hwnd)
        ref = resample_to_reference(bgra, self.viewport)
        return self.vision.analyze(ref, self.viewport)

    def _run_worker(self):
        assert self.job is not None
        job = self.job
        try:
            if not self.input.is_elevated():
                raise RuntimeError("需要管理员权限才能向明日方舟与 AFA 发送输入，请通过 F07_Hub.cmd 启动")

            self.hwnd = self.input.find_game_window()
            if not self.hwnd:
                raise RuntimeError("找不到明日方舟游戏窗口（UnityWndClass / 明日方舟）")
            self.geom = self.input.get_client_geometry(self.hwnd)
            if self.geom.width < 640 or self.geom.height < 360:
                raise RuntimeError(f"游戏窗口尺寸异常: {self.geom.width}x{self.geom.height}")
            ui_scaler = read_arknights_ui_scaler()
            self.viewport = Viewport(self.geom.width, self.geom.height, ui_scaler)
            self._ensure_resources(job.stage_name)
            self.input.ensure_touch_initialized()
            self._log(
                f"准备就绪: {self.geom.width}x{self.geom.height} ui_scaler={ui_scaler:.2f} | "
                f"AFA热键: 停={self.input.hotkeys.press_pause.label} 续={self.input.hotkeys.release_pause.label} "
                f"步={self.input.hotkeys.step_1x.label} 技={self.input.hotkeys.pause_skill.label} 撤={self.input.hotkeys.pause_retreat.label}"
            )

            # Phase 1: Wait for user to bring Arknights to foreground (accepts BOTH 1x_paused and early 1x_running!)
            first_frame = job.actions[0].frame if job.actions else 0
            self._set_phase("WAIT_FG", "请切回明日方舟并进入关卡（选人界面点开始行动后自动停 F0 接管）...", 0, first_frame)
            self._log("等待切回明日方舟前台并接管战斗（支持 F0 自动暂停或直接开跑）...")
            init_snap = self._wait_for_foreground_ready(max_running_frame=first_frame)
            self.input.park_cursor(self.geom)
            # If our F0 auto-begin catcher just fired PressPause, wait for AFA cooldown before sending ReleasePause
            wait_catcher = time.monotonic() + 0.5
            while self._f0_catcher_active and time.monotonic() < wait_catcher:
                self.sleep_fn(0.03)
            if init_snap.get("battleState") in PAUSED_STATES and (time.perf_counter_ns() - self._auto_paused_begin_ns) < 600_000_000:
                self.sleep_fn(self.PAUSE_SETTLE_S)
            self._log(
                f"已接管战斗: state={init_snap.get('battleState')} F{init_snap.get('totalElapsedFrames')}，光标已停靠安全区！"
            )

            # Execute all actions in order
            for i, act in enumerate(job.actions):
                self._check_abort()
                act.status = "active"
                self._set_phase("RUNNING", f"前往动作 {i+1}/{len(job.actions)}: F{act.frame} {act.kind} {act.name}", i, act.frame)

                if act.kind == "Output":
                    act.status = "done"
                    self._log(f"[F{act.frame}] 提示: {act.doc or act.name}")
                    continue

                # Reach target frame (cruise + anti-overshoot stepping)
                landed = self._reach_frame(act.frame)
                self._check_abort()

                # Execute action while paused at landed frame
                self._set_phase("ACTING", f"执行 F{landed} {act.kind} {act.name}", i, act.frame)
                self._execute_action(act, landed)
                act.status = "done"
                self._set_phase("ACTING", f"已完成 {i+1}/{len(job.actions)}: F{landed} {act.kind} {act.name}", i + 1, act.frame)

            # All actions done!
            last_f = job.actions[-1].frame if job.actions else 0
            self._log(f"全部 {len(job.actions)} 个动作执行完毕（最后目标帧 F{last_f}）！")
            if self.auto_resume and job.after_last_action == "resume":
                self._auto_resume_after_done()
            self._set_phase("DONE", f"执行完成（{len(job.actions)}/{len(job.actions)} 动作）", len(job.actions), None)

        except InterruptedError as exc:
            self._log(f"已中止: {exc}")
            self._set_phase("ABORTED", str(exc))
        except Exception as exc:
            if self.job:
                for a in self.job.actions:
                    if a.status == "active":
                        a.status = "failed"
            self._log(f"执行失败: {exc}")
            self._set_phase("ERROR", f"失败: {exc}")
        finally:
            self.input.release_touch_if_down()

    def _wait_for_foreground_ready(self, max_running_frame: int = 0) -> dict:
        """Wait for Arknights foreground + trustworthy battle snapshot.

        Accepts either:
        - paused (*_paused), OR
        - running (*_running) with frame <= max_running_frame (seamless takeover if user clicked Start
          before entering the stage or AFA didn't auto-pause at F0).
        """
        while not self._stop_evt.is_set():
            if self.input.is_game_foreground(self.hwnd):
                snap, _rx, seq = self._get_snap()
                if snap is None or not self._is_trustworthy(snap):
                    snap, seq = self._wait_next_snap(seq, 0.3)
                if snap is not None and self._is_trustworthy(snap):
                    st = snap.get("battleState")
                    cur_f = int(snap["totalElapsedFrames"])
                    if st in PAUSED_STATES:
                        return snap
                    if st in RUNNING_STATES and cur_f <= max_running_frame:
                        return snap
            self.sleep_fn(0.04)
        self._check_abort()
        return {}

    def _wait_for_foreground_paused(self, require_paused: bool = True):
        while not self._stop_evt.is_set():
            if self.input.is_game_foreground(self.hwnd):
                snap, _rx, seq = self._get_snap()
                if snap is None or not self._is_trustworthy(snap):
                    snap, seq = self._wait_next_snap(seq, 0.3)
                if snap is not None and self._is_trustworthy(snap):
                    st = snap.get("battleState")
                    if not require_paused or st in PAUSED_STATES:
                        return snap
            self.sleep_fn(0.05)
        self._check_abort()

    def _wait_for_state(self, wanted_states: set[str], timeout_s: float, check_fg: bool = True) -> dict:
        deadline = time.monotonic() + timeout_s
        snap, _rx, seq = self._get_snap()
        if snap is not None and snap.get("battleState") in wanted_states and self._is_trustworthy(snap):
            return snap
        while time.monotonic() < deadline:
            self._check_abort()
            if check_fg:
                self._ensure_fg_or_raise()
            snap, seq = self._wait_next_snap(seq, min(0.15, max(0.02, deadline - time.monotonic())))
            if snap is not None and snap.get("battleState") in wanted_states and self._is_trustworthy(snap):
                return snap
        cur = self._latest_snap or {}
        raise TimeoutError(
            f"等待状态 {sorted(wanted_states)} 超时（最新状态={cur.get('battleState')} "
            f"isRunning={cur.get('isRunning')} blocked={cur.get('cursorBlocked')} F={cur.get('totalElapsedFrames')}）"
        )

    def _reach_frame(self, target_frame: int) -> int:
        snap, _rx, seq = self._get_snap()
        if snap is None or not self._is_trustworthy(snap):
            snap, seq = self._wait_next_snap(seq, self.FRAME_STALL_TIMEOUT_S)
        if snap is None or not self._is_trustworthy(snap):
            raise RuntimeError("收不到有效的费用尺/F07 帧快照，请检查费用尺是否运行且光标未遮挡费用条")

        cur_f = int(snap["totalElapsedFrames"])
        cur_st = snap.get("battleState")

        # Already at or within tolerance of target while paused? (e.g. same-frame actions!)
        if cur_st in PAUSED_STATES and target_frame <= cur_f <= target_frame + self.overshoot_tolerance:
            return cur_f
        if cur_f > target_frame + self.overshoot_tolerance:
            raise RuntimeError(f"当前帧 F{cur_f} 已超过目标帧 F{target_frame}（容差 +{self.overshoot_tolerance}）")

        # 1. Cruise phase: resume to 1x_running until target_frame - STEP_LEAD_FRAMES
        pause_trigger = target_frame - self.STEP_LEAD_FRAMES
        if cur_f < pause_trigger:
            if cur_st in PAUSED_STATES:
                self._ensure_fg_or_raise()
                self._log(f"恢复运行 F{cur_f} -> 目标 F{target_frame} (提前 {self.STEP_LEAD_FRAMES} 帧刹车)")
                self.input.resume_battle()
                try:
                    snap = self._wait_for_state(RUNNING_STATES, 0.7)
                except TimeoutError:
                    # Single safe retry if game was still finishing prior pause animation
                    self._ensure_fg_or_raise()
                    self.input.resume_battle()
                    snap = self._wait_for_state(RUNNING_STATES, 1.0)
                _, _, seq = self._get_snap()

            # Wait in memory for frame >= pause_trigger
            last_new_t = time.monotonic()
            blocked_since = 0.0
            while True:
                self._check_abort()
                self._ensure_fg_or_raise()
                snap, seq = self._wait_next_snap(seq, 0.25)
                now = time.monotonic()
                if snap is None:
                    if now - last_new_t > self.FRAME_STALL_TIMEOUT_S:
                        raise RuntimeError(f"超过 {self.FRAME_STALL_TIMEOUT_S:.1f}s 未收到新帧（当前 F{cur_f}）")
                    continue
                last_new_t = now
                if snap.get("cursorBlocked"):
                    if blocked_since == 0.0:
                        blocked_since = now
                        self.input.park_cursor(self.geom)
                    elif now - blocked_since > 2.0:
                        raise RuntimeError("光标持续遮挡费用条超过 2 秒")
                    continue
                blocked_since = 0.0
                if not self._is_trustworthy(snap):
                    continue
                cur_f = int(snap["totalElapsedFrames"])
                cur_st = snap.get("battleState")
                if cur_f >= pause_trigger:
                    if cur_st in RUNNING_STATES:
                        self.input.pause_battle()
                        snap = self._wait_for_state(PAUSED_STATES, 1.2)
                        cur_f = int(snap["totalElapsedFrames"])
                        cur_st = snap.get("battleState")
                        self._log(f"巡航刹车停在 F{cur_f} -> 等待 AFA 冷却后步进至 F{target_frame}")
                        self.sleep_fn(self.PAUSE_SETTLE_S)
                    break

        # Make sure we are paused before stepping
        if cur_st in RUNNING_STATES:
            self._ensure_fg_or_raise()
            self.input.pause_battle()
            snap = self._wait_for_state(PAUSED_STATES, 1.2)
            cur_f = int(snap["totalElapsedFrames"])
            self.sleep_fn(self.PAUSE_SETTLE_S)

        # 2. Anti-overshoot stepping phase: exact single-frame stepping to target_frame
        self._set_phase("STEPPING", f"逐帧步进 F{cur_f} -> F{target_frame}", target_frame=target_frame)
        consecutive_zero = 0
        while cur_f < target_frame:
            self._check_abort()
            self._ensure_fg_or_raise()
            snap, _, seq = self._get_snap()
            if snap is not None and self._is_trustworthy(snap):
                if snap.get("battleState") in RUNNING_STATES:
                    # Safety brake if game unexpectedly still running
                    self.input.pause_battle()
                    snap = self._wait_for_state(PAUSED_STATES, 1.2)
                    self.sleep_fn(self.PAUSE_SETTLE_S)
                cur_f = int(snap["totalElapsedFrames"])
                if cur_f >= target_frame:
                    break

            pre_f = cur_f
            t_pulse = time.monotonic()
            self.input.step_1x()

            saw_running = False
            running_since = 0.0
            while time.monotonic() - t_pulse < self.STEP_MAX_WAIT_S:
                self._check_abort()
                self._ensure_fg_or_raise()
                s, seq = self._wait_next_snap(seq, 0.04)
                if s is None or not self._is_trustworthy(s):
                    continue
                st = s.get("battleState")
                nf = int(s["totalElapsedFrames"])
                now_m = time.monotonic()
                elapsed = now_m - t_pulse

                if st in RUNNING_STATES:
                    if not saw_running:
                        saw_running = True
                        running_since = now_m
                    elif (now_m - running_since) >= self.STEP_RUNAWAY_S:
                        # Emergency brake: AFA 30ms step dropped its re-pause!
                        self._log(f"警告: 步进脉冲持续运行>{int(self.STEP_RUNAWAY_S*1000)}ms (F{nf})，触发紧急补暂停")
                        self.input.pause_battle()
                        s2 = self._wait_for_state(PAUSED_STATES, 1.0)
                        cur_f = int(s2["totalElapsedFrames"])
                        break
                    continue
                if st in PAUSED_STATES:
                    if saw_running:
                        cur_f = nf
                        break
                    if nf > pre_f:
                        cur_f = nf
                        break
                    if elapsed >= self.STEP_MIN_DELTA0_WAIT_S:
                        cur_f = nf
                        break

            # Cooldown between AFA pulses so AHK ClickDelay/macros never collide
            self.sleep_fn(self.STEP_COOLDOWN_S)
            snap_after, _, _ = self._get_snap()
            if snap_after is not None and self._is_trustworthy(snap_after):
                if snap_after.get("battleState") in RUNNING_STATES:
                    self.input.pause_battle()
                    snap_after = self._wait_for_state(PAUSED_STATES, 1.0)
                    self.sleep_fn(self.PAUSE_SETTLE_S)
                cur_f = int(snap_after["totalElapsedFrames"])

            delta = cur_f - pre_f
            self._log(f"步进 F{pre_f} -> F{cur_f} (delta={delta:+d}, 目标 F{target_frame})")
            if delta == 0:
                consecutive_zero += 1
                if consecutive_zero >= 8:
                    raise RuntimeError(f"连续 {consecutive_zero} 次 AFA 步进无响应（停在 F{cur_f}），请检查 AFA 是否正常运行")
            else:
                consecutive_zero = 0

        if cur_f > target_frame + self.overshoot_tolerance:
            raise RuntimeError(f"步进冲过目标帧：目标 F{target_frame}，实际 F{cur_f}（超过容差 +{self.overshoot_tolerance}）")
        if cur_f > target_frame:
            self._log(f"提示: 步进落点 F{cur_f}（比目标 F{target_frame} 多 +{cur_f - target_frame} 帧，在容差内继续执行）")
        return cur_f

    def _resolve_card_for_deploy(self, name: str) -> Card:
        cards = self.scan_current_cards()
        if not cards:
            raise RuntimeError(f"部署「{name}」时未识别到任何部署栏卡片，请确认游戏未被遮挡")

        avatar = self.store.get(name)
        if avatar is not None:
            card, score = self.vision.track(cards, avatar)
            if card is None and score >= 0.65:
                # Slightly relaxed threshold for summons/tokens or slight lighting shifts
                card, score = self.vision.track(cards, avatar, threshold=0.65)
            if card is not None:
                self._log(f"识别到「{name}」卡片 #{card.index} (匹配度 {score:.2f}, avail={card.available})")
                return card

        # Missing or unrecognized (e.g. brand-new operator or first-time deferred summon like 棋子)
        if self.on_need_binding is None:
            raise RuntimeError(f"未找到干员/召唤物「{name}」的头像绑定（共扫描到 {len(cards)} 张卡）")

        self._set_phase("WAIT_BIND", f"请在总控台点选「{name}」的卡片，然后切回游戏...")
        self._log(f"等待人工绑定「{name}」（扫描到 {len(cards)} 张部署栏卡片）...")
        chosen = self.on_need_binding(name, cards)
        self._check_abort()
        if chosen is None:
            raise InterruptedError(f"取消绑定「{name}」")
        self.store.save_avatar(name, chosen.avatar_bgra)
        self._log(f"已保存「{name}」头像到 bindings.json，请将游戏切回前台继续...")

        self._set_phase("WAIT_FG", f"绑定「{name}」完成，请切回明日方舟窗口继续...")
        self._wait_for_foreground_paused(require_paused=True)
        self.input.park_cursor(self.geom)
        # Re-scan fresh cards after returning to foreground
        fresh = self.scan_current_cards()
        card, score = self.vision.track(fresh, chosen.avatar_bgra, threshold=0.65)
        if card is None:
            raise RuntimeError(f"绑定「{name}」后切回前台未能再次匹配到卡片（最高分 {score:.2f}）")
        return card

    def _execute_action(self, act: JobAction, landed_frame: int):
        assert self.projection is not None and self.viewport is not None and self.geom is not None
        self._ensure_fg_or_raise()

        if act.kind == "Deploy":
            if act.location is None:
                raise ValueError(f"部署动作「{act.name}」缺少格子坐标")
            card = self._resolve_card_for_deploy(act.name)
            tile_ref = self.projection.side_pos(act.location[0], act.location[1])
            if tile_ref is None:
                raise ValueError(f"关卡中不存在格子 {act.location}")
            tile_client = self.viewport.field_to_client(tile_ref)
            origin_client = self.viewport.field_to_client(card.drag_origin)

            drag_pts, dir_pts = build_deploy_gesture(
                origin_client,
                tile_client,
                act.direction,
                (self.geom.width, self.geom.height),
                self.viewport.scale,
            )
            self._ensure_fg_or_raise()
            self._log(
                f"[F{landed_frame}] 部署 {act.name} -> 格{act.location} "
                f"client({tile_client.x},{tile_client.y}) 朝向={act.direction}"
            )
            self.input.swipe_screen_path([self.geom.client_to_screen(p) for p in drag_pts])
            self.sleep_fn(AFTER_DROP_MS / 1000.0)
            if dir_pts is not None:
                self.input.swipe_screen_path([self.geom.client_to_screen(p) for p in dir_pts])
                self.sleep_fn(AFTER_DIRECTION_MS / 1000.0)
            self.battlefield[act.name] = act.location
            self.input.park_cursor(self.geom)
            # Wait for game UI to settle specifically back into 1x_paused (not 0.2x_paused)
            self._wait_for_state({"1x_paused"}, self.POST_DEPLOY_WAIT_S)
            self.sleep_fn(0.15)

        elif act.kind == "Skill":
            loc = act.location or self.battlefield.get(act.name)
            if loc is None:
                raise ValueError(f"技能动作「{act.name}」缺少格子坐标")
            ref = self.projection.normal_pos(loc[0], loc[1])
            if ref is None or not is_on_screen(ref):
                raise ValueError(f"技能目标格子 {loc} 超出屏幕范围")
            cli = self.viewport.field_to_client(ref)
            self._ensure_fg_or_raise()
            self._log(f"[F{landed_frame}] 技能 {act.name} @ 格{loc} client({cli.x},{cli.y})")
            self.input.set_cursor_pos(self.geom.client_to_screen(cli))
            self.sleep_fn(0.030)
            self.input.pause_skill()
            self.sleep_fn(self.POST_AFA_SKILL_WAIT_S)
            self._wait_for_state({"1x_paused"}, 1.5)
            self.input.park_cursor(self.geom)
            self.sleep_fn(0.06)

        elif act.kind == "Retreat":
            loc = act.location or self.battlefield.get(act.name)
            if loc is None:
                raise ValueError(f"撤退动作「{act.name}」缺少格子坐标")
            ref = self.projection.normal_pos(loc[0], loc[1])
            if ref is None or not is_on_screen(ref):
                raise ValueError(f"撤退目标格子 {loc} 超出屏幕范围")
            cli = self.viewport.field_to_client(ref)
            self._ensure_fg_or_raise()
            self._log(f"[F{landed_frame}] 撤退 {act.name} @ 格{loc} client({cli.x},{cli.y})")
            self.input.set_cursor_pos(self.geom.client_to_screen(cli))
            self.sleep_fn(0.030)
            self.input.pause_retreat()
            self.sleep_fn(self.POST_AFA_SKILL_WAIT_S)
            self.battlefield.pop(act.name, None)
            self._wait_for_state({"1x_paused"}, 1.5)
            self.input.park_cursor(self.geom)
            self.sleep_fn(0.06)

    def _auto_resume_after_done(self):
        self.sleep_fn(0.32)
        if not self.input.is_game_foreground(self.hwnd):
            self._log("末动作自动继续已跳过（游戏不在前台）")
            return
        for attempt in (1, 2):
            snap, _, _ = self._get_snap()
            if snap is not None and snap.get("battleState") in RUNNING_STATES:
                self._log("已确认游戏恢复运行！")
                return
            self.input.resume_battle()
            self._log(f"末动作自动恢复运行 (第 {attempt}/2 次发送 {self.input.hotkeys.release_pause.label})")
            try:
                self._wait_for_state(RUNNING_STATES, 0.55, check_fg=False)
                self._log("闭环确认：游戏已恢复 1x_running！")
                return
            except TimeoutError:
                continue
        self._log("末动作自动继续未检测到运行状态，如仍暂停请手动按空格")
