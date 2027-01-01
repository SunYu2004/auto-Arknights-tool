"""F07 作业执行、暂停续跑和动作复核。"""
from collections import deque
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from f07_paths import APP_DIR
from typing import Callable

from f07_input import (
    AFTER_DIRECTION_MS,
    AFTER_DROP_MS,
    ArknightsInput,
    ClientGeometry,
    build_deploy_gesture,
    precise_sleep,
)
from f07_tile import (
    LevelPack,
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

from f07_jobs import JobAction, JobSpec, update_field
from f07_report import BattleReport
from f07_direct import DirectInput
from f07_recognition import Catalog, NameReader

PAUSED_STATES = {"1x_paused"}
RUNNING_STATES = {"1x_running"}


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
    SNAPSHOT_MAX_AGE_NS = 500_000_000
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
        root = APP_DIR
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

        self.report: BattleReport | None = None
        self.last_report: Path | None = None
        self.run_mode = ""
        self.save_failure_images = True
        self._cutoff = None
        self._start_index = 0
        self._epoch = None
        self._locked_frame = None
        self._action_states = set()
        self._pending_avatar = None
        self.auto_identify = True
        self.recheck_names = False
        self.catalog = self.reader = None
        self._verified = {}
        self._summon_key = None
        self.summons = AvatarStore(self.bindings_path.parent / "recognition" / "summons.json")
        self._mark_thread = None
        self._fault = ""
        self._pause_advances = deque(maxlen=12)
        self._starting = False
        self._stop_reason = ""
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
            if self.report:
                self.report.lines.append(line)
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

    @property
    def abort_requested(self) -> bool:
        return self._stop_evt.is_set() or bool(self._fault)

    def load_job(self, path: Path) -> JobSpec:
        if self.is_running:
            raise RuntimeError("请先中止当前复刻再切换作业")
        job = JobSpec.load(path)
        self.store.load()
        self.job = job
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
            if self._epoch is not None and not self._fault:
                state = snap.get("battleState")
                if self._locked_frame is not None:
                    self._action_states.add(state)
                if snap.get("epoch", 0) != self._epoch or state == "battle_begin":
                    self._fault = "检测到新一局或费用尺重启，本次执行已停止"
                elif snap.get("clockFault"):
                    self._fault = "满费后计时中断，请先核实游戏时间"
                elif state in ("2x_running", "2x_paused"):
                    self._fault = "游戏切到了二倍速，请调回一倍速"
                elif self._locked_frame is not None and state == "1x_paused" and self._is_trustworthy(snap):
                    if snap["totalElapsedFrames"] != self._locked_frame:
                        self._fault = f"操作时帧数发生变化，原来 F{self._locked_frame}，现在 F{snap['totalElapsedFrames']}"
            self._latest_snap = snap
            self._latest_rx_ns = rx_ns
            self._snap_seq += 1
            self._cond.notify_all()
        f = snap.get("totalElapsedFrames")
        st = snap.get("battleState")
        if type(f) is int:
            with self._status_lock:
                self._status.live_frame = f

        can_auto_begin = self._allow_auto_pause()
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

    def _allow_auto_pause(self):
        if not self.auto_begin_pause or self.abort_requested:
            return False
        if isinstance(self.input, ArknightsInput):
            if self.input.hotkeys.auto_pause or self.input.settings_error or not self._starting:
                return False
        return not self.is_running or (self._starting and self._cutoff is None)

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
                if not self._allow_auto_pause():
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

                if hud_ready and self._allow_auto_pause():
                    self._auto_paused_begin_ns = time.perf_counter_ns()
                    self._opening_pause()
                    self._log(f"已尝试开局暂停，等待画面确认 (+{elapsed:.2f}s)")
                    # Verify it actually paused within 220ms; retry once if still running
                    self.sleep_fn(0.22)
                    snap2, _, _ = self._get_snap()
                    if self._allow_auto_pause() and snap2 and snap2.get("battleState") == "1x_running" and self.input.is_game_foreground(hwnd):
                        self._opening_pause()
                        self._log("开局自动暂停补发确认")
                    return
                self.sleep_fn(0.025)
        except Exception as exc:
            self._log(f"开局精准暂停异常: {exc}")
        finally:
            self._f0_catcher_active = False

    def _opening_pause(self):
        if isinstance(self.input, DirectInput):
            self.input.resume_battle()  # PC pause toggle, same key as AFA's opening monitor
        else:
            self.input.pause_battle()

    def _dispatch_auto_begin_pause(self):
        try:
            if not self.input.is_elevated():
                return
            hwnd = self.hwnd or self.input.find_game_window()
            if not hwnd or not self.input.is_game_foreground(hwnd):
                return
            if not self._allow_auto_pause():
                return
            self._opening_pause()
            self._log("已在进入战斗时尝试暂停")
        except Exception as exc:
            self._log(f"开局自动暂停失败: {exc}")

    def _get_snap(self) -> tuple[dict | None, int, int]:
        with self._cond:
            return self._fresh_snapshot(), self._latest_rx_ns, self._snap_seq

    def _fresh_snapshot(self) -> dict | None:
        if time.perf_counter_ns() - self._latest_rx_ns > self.SNAPSHOT_MAX_AGE_NS:
            return None
        return self._latest_snap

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
            return self._fresh_snapshot(), self._snap_seq

    @staticmethod
    def _is_trustworthy(snap: dict | None) -> bool:
        if not isinstance(snap, dict):
            return False
        return (
            not snap.get("clockFault")
            and snap.get("isRunning") is True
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

    def paused_position(self):
        snap, _, _ = self._get_snap()
        if not self._is_trustworthy(snap) or snap.get("battleState") != "1x_paused":
            raise ValueError("请先把游戏停在一倍速暂停状态，等费用尺读数稳定")
        return snap["totalElapsedFrames"], snap.get("epoch", 0)

    def start(self, job: JobSpec | None = None, *, resume_at=None):
        if self.is_running:
            raise RuntimeError("执行器已在运行中")
        job = job or self.job
        if job is None:
            raise RuntimeError("请先加载作业")
        start_index, field = 0, {}
        if resume_at is not None:
            if self.paused_position() != resume_at:
                raise ValueError("确认期间游戏帧数或战局已改变，请重新选择续跑")
            start_index, field = job.continuation(resume_at[0])
        if isinstance(self.input, ArknightsInput):
            self.input.prepare()
            self.input.guard = self._ensure_fg_or_raise
        self.store.load()
        self.job = job
        for action in job.actions:
            action.status = "skipped" if action.index < start_index else "pending"
            action.landed = None
            action.estimated = False
            action.review = ""
        self.battlefield = field
        self._cutoff = resume_at
        self._start_index = start_index
        self._fault = ""
        self._stop_reason = ""
        self._epoch = resume_at[1] if resume_at is not None else None
        self._locked_frame = resume_at[0] if resume_at is not None else None
        self._stop_evt.clear()
        self._starting = False
        self.hwnd = 0
        with self._status_lock:
            self._log_ring.clear()
            self._status = ExecStatus(job_title=job.title, stage_name=job.stage_name, total_actions=len(job.actions))
        self._set_phase("WAIT_FG", "正在检查作业和窗口", start_index, job.actions[start_index].frame)
        self._thread = threading.Thread(target=self._run_worker, daemon=True)
        self._thread.start()

    def abort(self, reason="已手动停止"):
        self._stop_reason = reason
        self._stop_evt.set()
        with self._cond:
            self._cond.notify_all()
        # The worker releases touch in its finally block, including mid-swipe aborts.
        if not self.is_running:
            self.input.release_touch_if_down()

    def _check_abort(self):
        if self._stop_evt.is_set():
            raise InterruptedError(self._stop_reason)
        if self._fault:
            raise RuntimeError(self._fault)

    def _ensure_fg_or_raise(self):
        self._check_abort()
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
        if self.report and self.save_failure_images and self.report.before is None:
            self.report.before = bgra
        ref = resample_to_reference(bgra, self.viewport)
        return self.vision.analyze(ref, self.viewport)

    def _run_worker(self):
        job = self.job
        try:
            self.last_report = None
            try:
                cutoff = self._cutoff[0] if self._cutoff else None
                self.report = BattleReport(self.bindings_path.parent / "runs", job, self.overshoot_tolerance, cutoff)
                if self.run_mode:
                    self.report.header.append(self.run_mode)
                    self._log(self.run_mode)
                self.last_report = self.report.path
            except OSError as exc:
                self._log(f"无法创建本局记录 {exc}")
            self._prepare_run(job)
            for act in job.actions[self._start_index:]:
                self._run_action(act)

            self._check_abort()
            self._locked_frame = None
            if self.auto_resume and job.after_last_action == "resume":
                self._auto_resume_after_done()
            self._check_abort()
            self._log(f"作业完成，共 {len(job.actions)} 步，跳过 {self._start_index} 步")
            self._set_phase("DONE", "作业执行结束", len(job.actions))
        except Exception as exc:
            stopped = isinstance(exc, InterruptedError)
            phase = "ABORTED" if stopped else "ERROR"
            for action in job.actions:
                if action.status == "active":
                    action.status = "aborted" if stopped else "failed"
            self._log(str(exc))
            self._set_phase(phase, str(exc))
        finally:
            self._starting = False
            self._locked_frame = None
            self._epoch = None
            self.input.release_touch_if_down()
            self._finish_report(job)

    def _finish_report(self, job):
        if self.report is None:
            return
        status = self.status()
        result = {"DONE": "执行结束", "ABORTED": "已中止", "ERROR": "执行失败"}.get(status.phase, "停止")
        try:
            if self._mark_thread:
                self._mark_thread.join(timeout=1.0)
            self.report.write(job, result, status.message, status.live_frame)
            if status.phase in ("ERROR", "ABORTED") and self.save_failure_images:
                self.report.save_failure(self._capture_evidence())
        except Exception as exc:
            self._log(f"保存记录时出错 {exc}")
        finally:
            self.report = None

    def mark(self):
        report = self.report
        if not report or not self.is_running:
            return ""
        status = self.status()
        snap, _, _ = self._get_snap()
        number = len(report.marks) + 1
        if snap and snap.get("cursorBlocked"):
            position = "费用条被遮挡，读数暂缺"
        elif snap:
            prefix = "估算" if snap.get("estimated") else "读数"
            position = f"{prefix} F{snap.get('totalElapsedFrames')}，截图序号 {snap.get('frameId')}"
        else:
            position = "当时没有新画面"
        step = min(status.action_idx + 1, status.total_actions)
        label = f"标记 {number} · 第 {step} 步 · {position}"
        report.marks.append(f"{time.strftime('%H:%M:%S')}  {label}")
        self._log(label)
        if self.save_failure_images and not (self._mark_thread and self._mark_thread.is_alive()):
            def capture():
                from PIL import Image
                image = self._capture_evidence()
                if image is not None:
                    try:
                        Image.fromarray(image[:, :, 2::-1]).save(report.path / f"标记{number}.png")
                    except OSError as exc:
                        self._log(f"标记截图保存失败 {exc}")
            self._mark_thread = threading.Thread(target=capture, daemon=True)
            self._mark_thread.start()
        return label

    def _capture_evidence(self):
        if self.capture_fn is capture_window_client_bgra and not isinstance(self.input, ArknightsInput):
            return None
        if self.hwnd and self.save_failure_images and self.input.is_game_foreground(self.hwnd):
            try:
                return self.capture_fn(self.hwnd)
            except Exception as exc:
                self._log(f"未取得游戏截图 {exc}")
        return None

    def _prepare_run(self, job):
        if not self.input.is_elevated():
            raise RuntimeError("请以管理员身份启动 F07")
        self.hwnd = self.input.find_game_window()
        if not self.hwnd:
            raise RuntimeError("找不到明日方舟，请先打开游戏")
        self.geom = self.input.get_client_geometry(self.hwnd)
        if self.geom.width < 640 or self.geom.height < 360:
            raise RuntimeError("请恢复游戏窗口后再开始")
        self.viewport = Viewport(self.geom.width, self.geom.height, read_arknights_ui_scaler())
        self._ensure_resources(job.stage_name)
        self._prepare_recognition(job)
        job.check_map(self.projection)
        self.input.ensure_touch_initialized()
        keys = self.input.hotkeys
        mode = "内置操作" if isinstance(self.input, DirectInput) else "外置 AFA"
        self._log(f"游戏窗口 {self.geom.width}×{self.geom.height}，{mode}，步进 {keys.step_delay} 毫秒")
        first = job.actions[self._start_index].frame
        self._starting = self._cutoff is None
        self._set_phase("WAIT_FG", "请切回游戏，等待一倍速战斗画面", self._start_index, first)
        self._log("请切回游戏，等待接管")
        initial = self._wait_for_foreground_ready(first)
        if initial.get("sourceHwnd", self.hwnd) != self.hwnd:
            raise RuntimeError("识别窗口与操作窗口不同，已停止")
        if "sourceHwnd" in initial and (initial.get("width"), initial.get("height")) != (self.geom.width, self.geom.height):
            raise RuntimeError("画面尺寸与游戏窗口不一致，请重新连接画面")
        self._epoch = initial.get("epoch", 0)
        self._ensure_fg_or_raise()
        self.input.park_cursor(self.geom)
        if self._cutoff:
            if self.paused_position() != self._cutoff:
                raise RuntimeError("切回游戏前帧号已经改变，请重新确认续跑位置")
            self._log(f"从 F{self._cutoff[0]} 继续，已跳过前 {self._start_index} 步")
        elif initial["totalElapsedFrames"] <= 3:
            # Give the active opening-pause owner time to finish its key sequence.
            deadline = time.monotonic() + 0.45
            while time.monotonic() < deadline:
                self._ensure_fg_or_raise()
                snap, _, _ = self._get_snap()
                if snap and snap.get("battleState") == "1x_paused":
                    self.sleep_fn(self.PAUSE_SETTLE_S)
                    break
                just_paused = time.perf_counter_ns() - self._auto_paused_begin_ns < 600_000_000
                if not (self._f0_catcher_active or keys.auto_pause or just_paused):
                    break
                if snap and (snap.get("totalElapsedFrames") or 0) >= max(1, first - self.STEP_LEAD_FRAMES):
                    break
                self.sleep_fn(0.01)
        self._starting = False
        self._locked_frame = None

    def _run_action(self, act):
        self._check_abort()
        act.status = "active"
        self._set_phase("RUNNING", act.label, act.index, act.frame)
        if self.report:
            self.report.before = None
        landed = self._reach_frame(act.frame)
        self._locked_frame = landed
        self._action_states.clear()
        self._pending_avatar = None
        snap = self._confirm_pause(landed)
        act.landed = landed
        act.estimated = bool(snap.get("estimated"))
        self._set_phase("ACTING", act.label, act.index, act.frame)
        if act.kind == "Output":
            self._log(f"[F{landed}] 提示 {act.doc or act.name}")
        else:
            if self.report and self.save_failure_images and act.kind != "Deploy":
                self.report.before = self._capture_evidence()
            self._execute_action(act, landed)
            self._confirm_pause(landed)
            self._review_action(act)
            update_field(self.battlefield, act)
        self._locked_frame = None
        act.status = "done"
        source = "估算" if act.estimated else "费用尺"
        self._log(f"第 {act.index + 1} 步 {act.label}，计划 F{act.frame}，{source} F{landed}")
        self._set_phase("ACTING", act.label, act.index + 1, act.frame)

    def _review_action(self, act):
        # These are supporting observations. A UI transition alone cannot prove a skill fired.
        missing_deploy = False
        if act.kind == "Deploy":
            if not self._action_states.intersection({"deploying_operator", "adjusting_operator_facing"}):
                missing_deploy = True
                self._pending_avatar = None
                act.review = "没有看到部署过程，已停止，请核对部署位置和冷却"
            elif self._pending_avatar is not None:
                self._verified[self._summon_key or act.name] = self._pending_avatar
                if not self.recheck_names:
                    if self._summon_key:
                        self.summons.save_avatar(self._summon_key, self._pending_avatar)
                    else:
                        self.store.save_avatar(act.name, self._pending_avatar)
                    self._log(f"已保存「{self._summon_key or act.name}」头像")
                else:
                    self._log(f"复测模式，仅本局使用「{act.name}」头像")
                self._pending_avatar = None
            if not act.review and act.name not in self.job.deferred_targets and isinstance(self.vision, DeploymentVision):
                try:
                    avatar = self.store.get(act.name)
                    if avatar is not None:
                        card, _ = self.vision.track(self.scan_current_cards(), avatar, threshold=0.90)
                        if card and card.available and not card.cooling:
                            act.review = "部署后仍能看到同一张可用卡片"
                except Exception as exc:
                    self._log(f"未能核实部署栏变化 {exc}")
        elif "0.2x_paused" not in self._action_states:
            act.review = "没有看到选中干员时的画面变化"
        if act.review:
            self._log(f"请核对第 {act.index+1} 步：{act.review}")
            if self.report and self.save_failure_images:
                try:
                    self.report.save_failure(self._capture_evidence(), f"第{act.index+1:02}步-")
                except OSError as exc:
                    self._log(f"未能保存对照截图 {exc}")
            if missing_deploy:
                raise RuntimeError(f"第 {act.index+1} 步「{act.name}」{act.review}")

    def _confirm_pause(self, expected):
        self._ensure_fg_or_raise()
        snap, _, _ = self._get_snap()
        if not self._is_trustworthy(snap) or snap.get("battleState") != "1x_paused":
            raise RuntimeError(f"未能确认游戏暂停在 F{expected}，已停止输入")
        actual = snap["totalElapsedFrames"]
        if actual != expected:
            raise RuntimeError(f"应停在 F{expected}，实际 F{actual}，已停止输入")
        if self.geom and self.input.get_client_geometry(self.hwnd) != self.geom:
            raise RuntimeError("游戏窗口位置或尺寸发生了变化，请暂停后重新续跑")
        return snap

    def _wait_for_foreground_ready(self, max_running_frame):
        while True:
            self._check_abort()
            if self.input.is_game_foreground(self.hwnd):
                snap, _, _ = self._get_snap()
                if self._is_trustworthy(snap):
                    state = snap.get("battleState")
                    if state in ("2x_paused", "2x_running"):
                        raise RuntimeError("请将游戏切回一倍速")
                    if self._cutoff and state != "1x_paused":
                        raise RuntimeError("续跑时游戏已恢复，请重新暂停并确认进度")
                    if state in PAUSED_STATES | RUNNING_STATES:
                        if snap["totalElapsedFrames"] > max_running_frame + self.overshoot_tolerance:
                            raise RuntimeError(f"已超过第一步 F{max_running_frame}。请暂停后选择「从这里继续」")
                        return snap
            self.sleep_fn(0.04)

    def _wait_for_state(self, wanted_states: set[str], timeout_s: float, check_fg: bool = True,
                        *, after_seq: int = -1) -> dict:
        self._check_abort()
        deadline = time.monotonic() + timeout_s
        snap, _rx, seq = self._get_snap()
        if seq > after_seq and self._is_trustworthy(snap) and snap.get("battleState") in wanted_states:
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

    def _resume_if_paused(self) -> bool:
        # AFA toggles pause. A blind retry can undo a successful first press.
        self._ensure_fg_or_raise()
        snap, _, _ = self._get_snap()
        if not self._is_trustworthy(snap) or snap.get("battleState") not in PAUSED_STATES:
            return False
        self.input.resume_battle()
        return True

    def _reach_frame(self, target_frame: int) -> int:
        snap, _rx, seq = self._get_snap()
        if snap is None or not self._is_trustworthy(snap):
            snap, seq = self._wait_next_snap(seq, self.FRAME_STALL_TIMEOUT_S)
        if snap is None or not self._is_trustworthy(snap):
            raise RuntimeError("收不到有效的费用尺/F07 帧快照，请检查费用尺是否运行且光标未遮挡费用条")

        cur_f = int(snap["totalElapsedFrames"])
        cur_st = snap.get("battleState")
        if cur_st not in PAUSED_STATES | RUNNING_STATES:
            raise RuntimeError("只有一倍速战斗画面才能执行作业")

        # Already at or within tolerance of target while paused? (e.g. same-frame actions!)
        if cur_st in PAUSED_STATES and target_frame <= cur_f <= target_frame + self.overshoot_tolerance:
            return cur_f
        if cur_f > target_frame + self.overshoot_tolerance:
            raise RuntimeError(f"当前帧 F{cur_f} 已超过目标帧 F{target_frame}（容差 +{self.overshoot_tolerance}）")

        # 1. Cruise phase: resume to 1x_running until target_frame - STEP_LEAD_FRAMES
        lead = self.STEP_LEAD_FRAMES
        if len(self._pause_advances) >= 3:
            lead = max(5, min(12, max(self._pause_advances) + 3))
        pause_trigger = target_frame - lead
        if cur_f < pause_trigger:
            if cur_st in PAUSED_STATES:
                self._ensure_fg_or_raise()
                self._log(f"恢复运行 F{cur_f} -> 目标 F{target_frame} (提前 {lead} 帧暂停)")
                self._resume_if_paused()
                try:
                    snap = self._wait_for_state(RUNNING_STATES, 0.7)
                except TimeoutError:
                    # Single safe retry if game was still finishing prior pause animation
                    self._resume_if_paused()
                    snap = self._wait_for_state(RUNNING_STATES, 1.0)
                _, _, seq = self._get_snap()

            # Wait in memory for frame >= pause_trigger
            last_progress = time.monotonic()
            furthest_frame = cur_f
            blocked_since = 0.0
            while True:
                self._check_abort()
                self._ensure_fg_or_raise()
                snap, seq = self._wait_next_snap(seq, 0.25)
                now = time.monotonic()
                if self._is_trustworthy(snap) and snap["totalElapsedFrames"] > furthest_frame:
                    furthest_frame = snap["totalElapsedFrames"]
                    last_progress = now
                if now - last_progress > self.FRAME_STALL_TIMEOUT_S:
                    raise RuntimeError(f"巡航超过 {self.FRAME_STALL_TIMEOUT_S:.1f}s 无有效帧进展（F{cur_f}），请检查费用尺和暂停状态")
                if snap is None:
                    continue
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
                        self._ensure_fg_or_raise()
                        self.input.pause_battle()
                        snap = self._wait_for_state(PAUSED_STATES, 1.2)
                        self._pause_advances.append(max(0, snap["totalElapsedFrames"] - pause_trigger))
                        cur_f = int(snap["totalElapsedFrames"])
                        cur_st = snap.get("battleState")
                        self._log(f"已暂停在 F{cur_f}，准备逐帧前进至 F{target_frame}")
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
            snap, _, _ = self._get_snap()
            if not self._is_trustworthy(snap) or snap.get("battleState") not in PAUSED_STATES | RUNNING_STATES:
                snap = self._wait_for_state(PAUSED_STATES | RUNNING_STATES, 1.0)
            if snap.get("battleState") in RUNNING_STATES:
                self.input.pause_battle()
                snap = self._wait_for_state(PAUSED_STATES, 1.2)
                self.sleep_fn(self.PAUSE_SETTLE_S)
            cur_f = int(snap["totalElapsedFrames"])
            if cur_f >= target_frame:
                break

            pre_f = cur_f
            self._ensure_fg_or_raise()
            _, _, seq = self._get_snap()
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

            self._check_abort()
            snap_after = self._confirm_pause(cur_f)
            delta = cur_f - pre_f
            if self.report:
                self.report.steps[delta] += 1
            if delta < 0:
                raise RuntimeError(f"步进时帧号回退，F{pre_f} → F{cur_f}")
            if delta == 0 and snap_after.get("estimated"):
                if (not snap_after.get("zeroPulse") or snap_after["zeroPulse"] == snap.get("zeroPulse")
                        or consecutive_zero):
                    raise RuntimeError("满费后没有看到这次步进是否生效，已停止，避免多走一步")
                self._log("费用尺恢复读数，确认本次步进为 0 帧，等待后复查一次")
            self._log(f"步进 F{pre_f} -> F{cur_f} (delta={delta:+d}, 目标 F{target_frame})")
            if delta == 0:
                consecutive_zero += 1
                # Let a delayed frame arrive before deciding whether to press again.
                self.sleep_fn(0.10)
                if consecutive_zero >= 8:
                    raise RuntimeError(f"连续 {consecutive_zero} 次步进无响应（停在 F{cur_f}），请检查游戏按键和当前模式")
            else:
                consecutive_zero = 0

        if cur_f > target_frame + self.overshoot_tolerance:
            raise RuntimeError(f"步进冲过目标帧：目标 F{target_frame}，实际 F{cur_f}（超过容差 +{self.overshoot_tolerance}）")
        if cur_f > target_frame:
            self._log(f"提示: 步进落点 F{cur_f}（比目标 F{target_frame} 多 +{cur_f - target_frame} 帧，在容差内继续执行）")
        return cur_f

    @staticmethod
    def _require_ready(name, card):
        if card.cooling or not card.available:
            raise RuntimeError(f"「{name}」当前不可部署，请检查冷却、费用和作业帧号，已停止拖动")

    def _prepare_recognition(self, job):
        self._verified = {}
        self.catalog = self.reader = None
        self.summons.load()
        if isinstance(self.vision, DeploymentVision):
            self.vision.roles = {}
        if not (self.auto_identify and isinstance(self.input, DirectInput)
                and isinstance(self.vision, DeploymentVision)):
            return
        try:
            catalog = Catalog(self.maa_resource_dir)
            catalog.configure(job, self.vision)
            self.catalog = catalog
            missing = sorted(catalog.targets - catalog.roles.keys())
            self._log(f"自动读名已启用，资料 {len(catalog.roles)} 个名称，职业模板 {len(catalog.templates)} 种")
            if missing:
                self._log("资料未收录，可在「识别」中更新：" + "、".join(missing))
        except Exception as exc:
            self._log(f"识别资料加载失败，保留头像匹配及手动绑定：{exc}")

    def _check_detail(self, state):
        self._ensure_fg_or_raise()
        snap, _, _ = self._get_snap()
        if not snap or snap.get("battleState") != state or self.input.get_client_geometry(self.hwnd) != self.geom:
            raise RuntimeError("读名时画面状态或窗口发生变化，请确认游戏已暂停后继续")
        if state == "0.2x_paused" and self._is_trustworthy(snap) and snap["totalElapsedFrames"] != self._locked_frame:
            raise RuntimeError("读名时帧数发生变化，已停止")

    def _save_reading(self, card, image):
        if self.report and self.save_failure_images:
            from PIL import Image
            path = self.report.path / f"读名-F{self._locked_frame}-卡{card.index}.png"
            try:
                Image.fromarray(image[:300, :360, 2::-1]).save(path)
            except OSError as exc:
                self._log(f"无法保存读名截图 {exc}")

    def _read_card(self, card):
        frame = self._locked_frame
        point = self.viewport.field_to_client(card.drag_origin)
        self._confirm_pause(frame)
        _, _, seq = self._get_snap()
        self.input.tap_card(self.geom, point)
        # Deployment detail can hide the cost bar. Do not treat that as a valid frame.
        self.sleep_fn(.24)
        snap, _, after = self._get_snap()
        state = (snap or {}).get("battleState")
        self._log(f"读名 F{frame} 卡片 #{card.index} 点击后状态 {state}，采集推进 {after-seq} 张")
        if after <= seq:
            raise RuntimeError("读名时画面未刷新，已停止")
        if state == "1x_paused":
            self._confirm_pause(frame)
            if self.report and self.save_failure_images:
                self._save_reading(card, resample_to_reference(self.capture_fn(self.hwnd), self.viewport))
            self._log("未检测到卡片详情，转人工确认")
            return None
        if state not in ("deploying_operator", "0.2x_paused"):
            raise RuntimeError(f"读名时遇到未知画面 {state}，请核对游戏状态")
        self._check_detail(state)
        images = []
        try:
            for _ in range(2):
                self.sleep_fn(.06)
                self._check_detail(state)
                images.append(resample_to_reference(self.capture_fn(self.hwnd), self.viewport))
        finally:
            self._check_detail(state)
            _, _, seq = self._get_snap()
            self.input.tap_card(self.geom, point)
            self.input.park_cursor(self.geom)
            self._settle_action(frame, 1.2, seq)
            self.sleep_fn(.12)
            self._confirm_pause(frame)
            self._log(f"详情关闭，确认仍暂停在 F{frame}")
        try:
            results = [self.reader.recognize(im, self.catalog.roi, self.viewport) for im in images]
            name, score = results[0]
            if not name or results[1][0] != name or min(score, results[1][1]) < .85:
                name = ""
            self._log(f"F{frame} 卡片 #{card.index} 职业 {card.role or '未知'}，读名 {results}")
            if not name or self.recheck_names:
                self._save_reading(card, images[-1])
            return name
        except Exception as exc:
            self._log(f"读名失败，转人工确认：{exc}")
            return None

    def _reconfirm_card(self, name, reference, threshold):
        # Touch feedback and refocusing the window can briefly cover the avatar.
        # Only accept two consecutive clear views at the original paused frame.
        self.input.park_cursor(self.geom)
        last = None
        scores = []
        for _ in range(10):
            self.sleep_fn(.09)
            self._confirm_pause(self._locked_frame)
            fresh = self.scan_current_cards()
            card, score = self.vision.track(fresh, reference.avatar_bgra, threshold=threshold)
            scores.append(f"{score:.0%}")
            if card is None or (reference.role and card.role and card.role != reference.role):
                last = None
                continue
            if (last is not None and last.drag_origin.distance_to(card.drag_origin) <= 3
                    and DeploymentVision.match_score(card, last.avatar_bgra) >= .94):
                self._confirm_pause(self._locked_frame)
                self._require_ready(name, card)
                self._log(f"「{name}」头像复核通过，匹配 {' / '.join(scores)}")
                return card
            last = card
        self._log(f"「{name}」头像复核未通过，匹配 {' / '.join(scores)}")
        return None

    def _auto_card(self, name, ready):
        candidates = [c for c in ready if self.catalog.allowed(name, c.role, self.battlefield)]
        candidates.sort(key=lambda c: not c.role)
        if not candidates:
            self._log(f"未发现职业相符的「{name}」卡片")
            return None
        if self.reader is None:
            try:
                self.reader = NameReader(self.maa_resource_dir)
            except Exception as exc:
                self._log(f"无法加载读名模型，转人工确认：{exc}")
                self.catalog = None
                return None
        for candidate in candidates:
            self._confirm_pause(self._locked_frame)
            card, _ = self.vision.track(self.scan_current_cards(), candidate.avatar_bgra, threshold=.88)
            if not card or card.cooling or not card.available:
                continue
            if not self.catalog.allowed(name, card.role, self.battlefield):
                continue
            self._log(f"尝试自动识别「{self._summon_key or name}」卡片 #{card.index} "
                      f"职业 {card.role or '未知'} ({card.role_score:.2f})")
            found = self._read_card(card)
            if found is None:
                break
            if found != name:
                continue
            fresh = self._reconfirm_card(name, card, .88)
            if fresh and self.catalog.allowed(name, fresh.role, self.battlefield):
                self._require_ready(name, fresh)
                self._confirm_pause(self._locked_frame)
                self._log(f"自动读名确认「{name}」")
                return fresh
        return None

    def _resolve_card_for_deploy(self, name: str) -> Card:
        cards = self.scan_current_cards()
        if not cards:
            raise RuntimeError(f"部署「{name}」时未识别到任何部署栏卡片，请确认游戏未被遮挡")

        ready = [c for c in cards if c.available and not c.cooling]
        if not ready:
            raise RuntimeError(f"部署「{name}」时没有可用卡片，请检查冷却和费用")
        catalog = getattr(self, "catalog", None)
        self._summon_key = catalog.summon_key(name, self.battlefield) if catalog else None
        avatar = getattr(self, "_verified", {}).get(self._summon_key or name)
        if avatar is None and not getattr(self, "recheck_names", False):
            if self._summon_key:
                avatar = self.summons.get(self._summon_key)
                if (avatar is None and len(catalog.owners[name]) == 1
                        and not any(k.endswith("/"+name) for k in self.summons.avatars)):
                    avatar = self.store.get(name)
            elif not catalog or name not in catalog.owners:
                avatar = self.store.get(name)
        if avatar is not None:
            card, score = self.vision.track(cards, avatar)
            if (card and catalog and card.role and name in catalog.roles
                    and card.role not in catalog.roles[name]):
                self._log(f"「{name}」头像与职业 {card.role} 冲突，放弃本次匹配")
                card = None
            if card is None:
                self._log(f"「{name}」头像无法唯一确认，最高相似度 {score:.0%}")
            if card is not None:
                self._require_ready(name, card)
                self._log(f"识别到「{name}」卡片 #{card.index} (匹配度 {score:.2f}, avail={card.available})")
                return card

        if catalog and catalog.allowed(name, "", self.battlefield):
            card = self._auto_card(name, ready)
            if card is not None:
                self._pending_avatar = card.avatar_bgra.copy()
                return card
            # Present the clean, pre-tap cards. Revalidate the selected one
            # against live frames after the user returns to the game.
            self._confirm_pause(self._locked_frame)
        elif catalog:
            self._log(f"「{name}」未收录或无法确认召唤者，请更新识别资料或手动确认")

        # Manual fallback for unknown or ambiguous cards.
        if self.on_need_binding is None:
            raise RuntimeError(f"未找到干员/召唤物「{name}」的头像绑定（共扫描到 {len(cards)} 张卡）")

        self._set_phase("WAIT_BIND", f"请在总控台点选「{name}」的卡片，然后切回游戏...")
        self._log(f"等待人工绑定「{name}」（扫描到 {len(cards)} 张部署栏卡片）...")
        chosen = self.on_need_binding(name, ready)
        self._check_abort()
        if chosen is None:
            raise InterruptedError(f"取消绑定「{name}」")
        self._require_ready(name, chosen)
        self._log(f"已选择「{name}」，请切回游戏")
        self._set_phase("WAIT_FG", "等待切回游戏")
        while not self.input.is_game_foreground(self.hwnd):
            self._check_abort()
            self.sleep_fn(0.05)
        self._confirm_pause(self._locked_frame)
        card = self._reconfirm_card(name, chosen, .78)
        if card is None:
            raise RuntimeError(f"回到游戏后连续复核仍无法确认「{name}」，已停止，请核对部署栏")
        self._pending_avatar = card.avatar_bgra.copy()
        self._set_phase("ACTING", f"部署 {name}")
        return card

    def _settle_action(self, frame, timeout, seq):
        # Require two distinct post-input pictures, not two reads of the same snapshot.
        self._wait_for_state(PAUSED_STATES, timeout, after_seq=seq)
        self._confirm_pause(frame)
        _, _, seq = self._get_snap()
        self._wait_for_state(PAUSED_STATES, 0.6, after_seq=seq)
        self._confirm_pause(frame)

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
            self._confirm_pause(landed_frame)
            # Opening a card for OCR must never count as the actual deployment.
            self._action_states.clear()
            self.input.swipe_screen_path([self.geom.client_to_screen(p) for p in drag_pts])
            self.sleep_fn(AFTER_DROP_MS / 1000.0)
            if dir_pts is not None:
                self._ensure_fg_or_raise()
                self.input.swipe_screen_path([self.geom.client_to_screen(p) for p in dir_pts])
                self.sleep_fn(AFTER_DIRECTION_MS / 1000.0)
            self.input.park_cursor(self.geom)
            # Wait for game UI to settle specifically back into 1x_paused (not 0.2x_paused)
            _, _, seq = self._get_snap()
            self._settle_action(landed_frame, self.POST_DEPLOY_WAIT_S, seq)
            self.sleep_fn(0.15)

        elif act.kind in ("Skill", "Retreat"):
            loc = act.location or self.battlefield.get(act.name)
            if loc is None:
                raise ValueError(f"{act.label} 缺少格子坐标")
            ref = self.projection.normal_pos(*loc)
            if ref is None or not is_on_screen(ref):
                raise ValueError(f"{act.label} 目标格 {loc} 不在屏幕内")
            cli = self.viewport.field_to_client(ref)
            self._log(f"[F{landed_frame}] {act.label}，位置 {loc}")
            self._confirm_pause(landed_frame)
            self.input.set_cursor_pos(self.geom.client_to_screen(cli))
            self.sleep_fn(0.030)
            self._confirm_pause(landed_frame)
            if isinstance(self.input, DirectInput):
                self.input.select_action(self.geom, cli, act.kind == "Skill")
            elif act.kind == "Skill":
                self.input.pause_skill()
            else:
                self.input.pause_retreat()
            _, _, seq = self._get_snap()
            self.sleep_fn(self.POST_AFA_SKILL_WAIT_S)
            self._settle_action(landed_frame, 1.5, seq)
            self.input.park_cursor(self.geom)
            self.sleep_fn(0.06)

    def _auto_resume_after_done(self):
        self.sleep_fn(0.32)
        for attempt in (1, 2):
            self._check_abort()
            if not self.input.is_game_foreground(self.hwnd):
                self._log("末动作自动继续已跳过（游戏不在前台）")
                return
            snap, _, _ = self._get_snap()
            if snap is not None and snap.get("battleState") in RUNNING_STATES:
                self._log("已确认游戏恢复运行！")
                return
            if not self._resume_if_paused():
                self._log("未确认最新暂停状态，已跳过自动继续")
                return
            self._log(f"末动作自动恢复运行 (第 {attempt}/2 次发送 {self.input.hotkeys.release_pause.label})")
            try:
                self._wait_for_state(RUNNING_STATES, 0.55, check_fg=False)
                self._log("闭环确认：游戏已恢复 1x_running！")
                return
            except TimeoutError:
                continue
        self._log("末动作自动继续未检测到运行状态，如仍暂停请手动按空格")
