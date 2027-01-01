"""F07 v1.1 optional auto-resume companion after OperationReplicator confirms its last action.

Design rules:
- Zero modifications to OperationReplicator, CostBarRuler, AFA, or Arknights-agent.
- Never opens AFA log files (only reads static Settings.ini once on startup).
- Reads F07/replicator.log incrementally (Rust opens with full share flags) only when size changes.
- Triple-gate before sending ReleasePause (default Space):
  1) New '全部动作已确认（最后目标帧 N），不再发送任何输入' line appended after watcher init.
  2) Live F07 proxy stream is fresh, paused (*_paused), and within +/-3 frames of N.
  3) Foreground window is Arknights (UnityWndClass / '明日方舟'), running elevated, no user keys held.
- Closed-loop verification: confirms transition to *_running, retries at most once, never spams.
"""
import asyncio
import ctypes
import os
import re
import time
from pathlib import Path

DONE_RE = re.compile(r"全部动作已确认（最后目标帧\s*(\d+)），不再发送任何输入")
PAUSED_STATES = {"1x_paused", "2x_paused", "0.2x_paused"}
RUNNING_STATES = {"1x_running", "2x_running", "0.2x_running"}

VK_MAP = {
    "SPACE": 0x20,
    "RETURN": 0x0D,
    "ENTER": 0x0D,
    "TAB": 0x09,
    "ESCAPE": 0x1B,
    "ESC": 0x1B,
}
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
    VK_MAP[_c] = ord(_c)
for _i in range(1, 13):
    VK_MAP[f"F{_i}"] = 0x6F + _i


def parse_afa_release_pause_vk(settings_path=None):
    """Read ReleasePause key from AFA Settings.ini (read-only static config). Defaults to Space."""
    if settings_path is None:
        appdata = os.environ.get("APPDATA")
        if appdata:
            settings_path = Path(appdata) / "ArknightsFrameAssistant" / "PC" / "Settings.ini"
    if settings_path is not None:
        p = Path(settings_path)
        if p.is_file():
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"^\s*ReleasePause\s*=\s*([A-Za-z0-9_]+)\s*$", text, re.MULTILINE)
                if m:
                    name = m.group(1).strip().upper()
                    if name in VK_MAP:
                        return VK_MAP[name], m.group(1).strip()
            except OSError:
                pass
    return 0x20, "Space"


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("ki", _KEYBDINPUT),
        ("pad", ctypes.c_byte * (32 if ctypes.sizeof(ctypes.c_void_p) == 8 else 24)),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUT_UNION)]


class WinInputAdapter:
    """Minimal Win32 foreground check + SendInput tap adapter."""

    def __init__(self):
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._u32.GetForegroundWindow.restype = ctypes.c_void_p
        self._u32.FindWindowW.restype = ctypes.c_void_p
        self._u32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int)
        self._u32.GetAsyncKeyState.restype = ctypes.c_short
        self._u32.MapVirtualKeyW.argtypes = (ctypes.c_uint, ctypes.c_uint)
        self._u32.MapVirtualKeyW.restype = ctypes.c_uint

    def is_elevated(self) -> bool:
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def is_arknights_foreground(self) -> bool:
        hwnd = self._u32.FindWindowW("UnityWndClass", "明日方舟")
        if not hwnd:
            return False
        return self._u32.GetForegroundWindow() == hwnd

    def user_keys_held(self) -> bool:
        # Left/Right mouse, Shift, Ctrl, Alt, Win
        for vk in (0x01, 0x02, 0x10, 0x11, 0x12, 0x5B, 0x5C):
            if self._u32.GetAsyncKeyState(vk) & 0x8000:
                return True
        return False

    def tap_vk(self, vk: int, hold_sec: float = 0.05) -> None:
        scan = self._u32.MapVirtualKeyW(vk, 0)
        down = _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(vk, scan, 0, 0, 0)))
        up = _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(vk, scan, 2, 0, 0)))
        if self._u32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INPUT)) != 1:
            raise OSError("SendInput key-down failed")
        try:
            time.sleep(hold_sec)
        finally:
            self._u32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INPUT))


class ReplicatorDoneWatcher:
    """Incrementally tails F07/replicator.log for the final-action confirmation line."""

    def __init__(self, log_path: Path):
        self.log_path = Path(log_path)
        self.offset = 0
        self.partial = ""
        try:
            if self.log_path.is_file():
                self.offset = self.log_path.stat().st_size
        except OSError:
            self.offset = 0

    def poll(self):
        """Return confirmed final target frame (int) if newly logged, else None."""
        try:
            if not self.log_path.is_file():
                self.offset = 0
                self.partial = ""
                return None
            size = self.log_path.stat().st_size
        except OSError:
            return None

        if size < self.offset:
            # Log was truncated by a new repl-app launch
            self.offset = 0
            self.partial = ""
        if size == self.offset:
            return None

        try:
            with self.log_path.open("rb") as f:
                f.seek(self.offset)
                chunk = f.read(size - self.offset)
            self.offset += len(chunk)
        except OSError:
            return None

        text = self.partial + chunk.decode("utf-8", errors="replace")
        lines = text.splitlines(keepends=True)
        if lines and not lines[-1].endswith(("\n", "\r")):
            self.partial = lines.pop()
        else:
            self.partial = ""

        found = None
        for line in lines:
            m = DONE_RE.search(line)
            if m:
                found = int(m.group(1))
        return found


class AutoResumer:
    """Coordinates log detection, live proxy state checks, and single-shot closed-loop resume."""

    def __init__(
        self,
        log_path: Path,
        win: WinInputAdapter = None,
        vk: int = None,
        key_name: str = None,
        settle_sec: float = 0.35,
        confirm_sec: float = 0.80,
        poll_sec: float = 0.20,
        max_attempts: int = 2,
    ):
        self.watcher = ReplicatorDoneWatcher(log_path)
        self.win = win if win is not None else WinInputAdapter()
        if vk is None:
            vk, parsed_name = parse_afa_release_pause_vk()
            key_name = key_name or parsed_name
        self.vk = vk
        self.key_name = key_name or f"VK_{vk:#x}"
        self.settle_sec = settle_sec
        self.confirm_sec = confirm_sec
        self.poll_sec = poll_sec
        self.max_attempts = max_attempts
        self.enabled = True
        self.resumes_sent = 0
        self.resumes_confirmed = 0

    def startup_banner(self) -> str:
        elev = self.win.is_elevated()
        if elev:
            return f"[F07-AutoResume] Enabled (key={self.key_name}, elevated=True, log={self.watcher.log_path.name})"
        return (
            f"[F07-AutoResume] WARNING: Not running as Administrator (key={self.key_name}). "
            "Windows UIPI will block SendInput to elevated Arknights/AFA! "
            "Use 'F07-一键启动(管理员).cmd' for auto-resume."
        )

    async def handle_done(self, target_frame: int, state_ref: dict, now_fn=time.perf_counter_ns) -> str:
        """Attempt closed-loop resume for one confirmed final action. Returns outcome code."""
        if not self.enabled:
            return "disabled"
        await asyncio.sleep(self.settle_sec)

        for attempt in range(1, self.max_attempts + 1):
            st = state_ref.get("state")
            cur_frame = state_ref.get("sent_frame")
            rx_ns = state_ref.get("rx_ns", 0)

            if st in RUNNING_STATES:
                return "already_running"
            if rx_ns == 0 or (now_fn() - rx_ns) > 1_500_000_000:
                print("[F07-AutoResume] Skipped: live proxy stream stale.", flush=True)
                return "stale_stream"
            if st not in PAUSED_STATES:
                print(f"[F07-AutoResume] Skipped: state is {st!r} (not paused).", flush=True)
                return "not_paused"
            if type(cur_frame) is not int or abs(cur_frame - target_frame) > 3:
                print(
                    f"[F07-AutoResume] Skipped: frame mismatch (live=F{cur_frame}, done=F{target_frame}).",
                    flush=True,
                )
                return "frame_mismatch"
            if not self.win.is_elevated():
                print(
                    "[F07-AutoResume] Skipped: not elevated (Admin required for elevated game/AFA).",
                    flush=True,
                )
                return "not_elevated"
            if not self.win.is_arknights_foreground():
                print("[F07-AutoResume] Skipped: Arknights window is not foreground.", flush=True)
                return "not_foreground"
            if self.win.user_keys_held():
                print("[F07-AutoResume] Skipped: user key/mouse is currently held.", flush=True)
                return "user_key_held"

            try:
                await asyncio.to_thread(self.win.tap_vk, self.vk)
                self.resumes_sent += 1
                print(
                    f"[F07-AutoResume] Sent {self.key_name} (attempt {attempt}/{self.max_attempts}) "
                    f"after final action F{target_frame} (live=F{cur_frame}).",
                    flush=True,
                )
            except OSError as exc:
                print(f"[F07-AutoResume] SendInput failed: {exc}", flush=True)
                return "send_failed"

            deadline = time.monotonic() + self.confirm_sec
            while time.monotonic() < deadline:
                await asyncio.sleep(0.05)
                if state_ref.get("state") in RUNNING_STATES:
                    self.resumes_confirmed += 1
                    print(
                        f"[F07-AutoResume] Confirmed resumed -> {state_ref.get('state')} "
                        f"at F{state_ref.get('sent_frame')}!",
                        flush=True,
                    )
                    return "resumed"

        print(
            f"[F07-AutoResume] Still paused after {self.max_attempts} attempt(s); "
            "please resume manually.",
            flush=True,
        )
        return "unconfirmed"

    async def run(self, state_ref: dict):
        while True:
            done_frame = self.watcher.poll()
            if done_frame is not None:
                await self.handle_done(done_frame, state_ref)
            await asyncio.sleep(self.poll_sec)
