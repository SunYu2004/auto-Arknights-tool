"""F07 v3.0 Win32 Arknights input adapter: TouchInjector + AFA hotkey dispatch + deploy gesture.

- Uses Windows InitializeTouchInjection + InjectTouchInput for deploy drags & direction swipes
  (never moves the cursor over the cost bar so CostBarRuler never triggers cursorBlocked).
- Reads AFA Settings.ini (UTF-16LE / UTF-8) read-only for PressPause, ReleasePause, 33ms,
  PauseSkill, and PauseRetreat hotkeys (keyboard + XButton1/XButton2 + Wheel).
- Never opens AFA log files.
"""
import ctypes
import math
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from f07_tile import Point

# Deploy gesture constants (aligned with MAA / OperationReplicator)
DURATION_COEFF = 400.0
MIN_DURATION_MS = 300
DIRECTION_DISTANCE_REF = 400.0
DIRECTION_FIX_LIMIT = 100
DIRECTION_DURATION_MS = 150
SLOPE_IN = 2.0
SLOPE_OUT = 0.0
AFTER_DROP_MS = 200
AFTER_DIRECTION_MS = 150
SWIPE_STEP_S = 0.010

# Touch injection constants
PT_TOUCH = 2
TOUCH_FEEDBACK_DEFAULT = 0x1
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
TOUCH_MASK_CONTACTAREA = 0x00000001
TOUCH_MASK_ORIENTATION = 0x00000002
TOUCH_MASK_PRESSURE = 0x00000004
CONTACT_RADIUS = 2
PRESSURE = 32000
ORIENTATION = 90

# SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
XBUTTON1 = 0x0001
XBUTTON2 = 0x0002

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
for _i in range(1, 25):
    VK_MAP[f"F{_i}"] = 0x6F + _i


def precise_sleep(seconds: float):
    """High-precision sleep with short busy-spin tail for 10ms swipe smoothness."""
    if seconds <= 0:
        return
    target = time.perf_counter() + seconds
    rem = seconds - 0.002
    if rem > 0:
        time.sleep(rem)
    while time.perf_counter() < target:
        pass


def ease_hermite(t: float, slope_in: float = SLOPE_IN, slope_out: float = SLOPE_OUT) -> float:
    t = max(0.0, min(1.0, t))
    t2 = t * t
    t3 = t2 * t
    h10 = t3 - 2.0 * t2 + t
    h01 = -2.0 * t3 + 3.0 * t2
    h11 = t3 - t2
    return max(0.0, min(1.0, h01 + h10 * slope_in + h11 * slope_out))


def interpolate_swipe(start: Point, end: Point, duration_ms: int) -> list[Point]:
    steps = max(1, int(round(duration_ms / (SWIPE_STEP_S * 1000.0))))
    pts = []
    for i in range(steps + 1):
        e = ease_hermite(i / steps)
        pts.append(
            Point(
                start.x + int(round((end.x - start.x) * e)),
                start.y + int(round((end.y - start.y) * e)),
            )
        )
    return pts


def build_deploy_gesture(
    card_center: Point,
    tile_pos: Point,
    direction: str,
    client_size: tuple[int, int],
    scale: float,
) -> tuple[list[Point], list[Point] | None]:
    """Generate (drag_points, direction_points_or_None) in client coordinates."""
    dist = card_center.distance_to(tile_pos)
    dur_ms = max(MIN_DURATION_MS, int(round(dist / 1000.0 * DURATION_COEFF)))
    drag = interpolate_swipe(card_center, tile_pos, dur_ms)

    d = (direction or "None").strip().lower()
    unit_map = {
        "up": (0, -1),
        "down": (0, 1),
        "left": (-1, 0),
        "right": (1, 0),
    }
    if d not in unit_map:
        return drag, None

    ux, uy = unit_map[d]
    coeff = int(round(DIRECTION_DISTANCE_REF * scale))
    sx, sy = tile_pos.x, tile_pos.y
    ex, ey = tile_pos.x + ux * coeff, tile_pos.y + uy * coeff
    w, h = client_size

    # MAA fix_swipe_out_of_limit: shift whole segment inward if endpoint overflows
    if ey > h:
        shift = min(ey - h, DIRECTION_FIX_LIMIT)
        sy -= shift
        ey -= shift
    elif ex > w:
        shift = min(ex - w, DIRECTION_FIX_LIMIT)
        sx -= shift
        ex -= shift
    elif ey < 0:
        shift = min(-ey, DIRECTION_FIX_LIMIT)
        sy += shift
        ey += shift
    elif ex < 0:
        shift = min(-ex, DIRECTION_FIX_LIMIT)
        sx += shift
        ex += shift

    # Clamp to valid client pixels so InjectTouchInput never rejects negative coordinates
    max_x, max_y = max(0, w - 1), max(0, h - 1)
    p1 = Point(max(0, min(sx, max_x)), max(0, min(sy, max_y)))
    p2 = Point(max(0, min(ex, max_x)), max(0, min(ey, max_y)))
    return drag, interpolate_swipe(p1, p2, DIRECTION_DURATION_MS)


def read_text_auto_encoding(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if b"\x00" in raw[:64]:
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class Hotkey:
    kind: str  # "key" | "xbutton" | "wheel"
    code: int
    label: str


def parse_afa_hotkey(raw: str) -> Hotkey:
    s = raw.strip()
    su = s.upper()
    if su == "XBUTTON1":
        return Hotkey("xbutton", XBUTTON1, s)
    if su == "XBUTTON2":
        return Hotkey("xbutton", XBUTTON2, s)
    if su == "WHEELUP":
        return Hotkey("wheel", 120, s)
    if su == "WHEELDOWN":
        return Hotkey("wheel", -120, s)
    if su in VK_MAP:
        return Hotkey("key", VK_MAP[su], s)
    raise ValueError(f"不支持的 AFA 热键: {raw!r}")


@dataclass
class AfaHotkeys:
    press_pause: Hotkey
    release_pause: Hotkey
    step_1x: Hotkey
    pause_skill: Hotkey
    pause_retreat: Hotkey
    source: str = ""
    auto_pause: bool = False
    auto_speed: bool = False
    step_delay: int = 30
    disabled: tuple = ()

    def validate(self):
        if self.source == "defaults":
            raise RuntimeError("找不到 AFA 设置，请先打开 AFA 并保存一次设置")
        if self.disabled:
            raise RuntimeError("请在 AFA 里设置这些快捷键：" + "、".join(self.disabled))
        keys = [self.press_pause, self.release_pause, self.step_1x, self.pause_skill, self.pause_retreat]
        if len({(k.kind, k.code) for k in keys}) != len(keys):
            raise RuntimeError("AFA 的暂停、继续、步进、技能或撤退快捷键有重复")
        if any(k.kind == "key" and k.code in (VK_MAP["F8"], VK_MAP["F9"]) for k in keys):
            raise RuntimeError("F8 停止输入，F9 标记问题，请调整与它们冲突的 AFA 快捷键")
        if self.auto_speed:
            raise RuntimeError("请在 AFA 中关闭开局自动二倍速，作业使用 1 倍速")

    @classmethod
    def load(cls, settings_path: Path | None = None) -> "AfaHotkeys":
        if settings_path is None:
            appdata = os.environ.get("APPDATA", "")
            if appdata:
                settings_path = Path(appdata) / "ArknightsFrameAssistant" / "PC" / "Settings.ini"
        vals = {
            "PressPause": "f",
            "ReleasePause": "Space",
            "33ms": "r",
            "PauseSkill": "XButton2",
            "PauseRetreat": "XButton1",
        }
        src = "defaults"
        sections = {}
        if settings_path and Path(settings_path).is_file():
            src = str(settings_path)
            section = ""
            for line in read_text_auto_encoding(Path(src)).splitlines():
                line = line.strip()
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1].lower()
                elif "=" in line and not line.startswith(";"):
                    k, v = line.split("=", 1)
                    sections[section, k.strip().lower()] = v.strip()
        disabled = []
        for key in vals:
            value = sections.get(("hotkeys", key.lower()))
            if value:
                vals[key] = value
            else:
                disabled.append(key)
        delay = sections.get(("custom", "frameskip33msdelay"), "30")
        return cls(
            press_pause=parse_afa_hotkey(vals["PressPause"]),
            release_pause=parse_afa_hotkey(vals["ReleasePause"]),
            step_1x=parse_afa_hotkey(vals["33ms"]),
            pause_skill=parse_afa_hotkey(vals["PauseSkill"]),
            pause_retreat=parse_afa_hotkey(vals["PauseRetreat"]),
            source=src,
            auto_pause=sections.get(("main", "autobeginpause")) == "1",
            auto_speed=sections.get(("main", "autobeginspeed")) == "1",
            step_delay=int(delay) if delay.isdecimal() else 30,
            disabled=tuple(disabled),
        )


# ---- Win32 Structures ----


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerType", ctypes.c_uint32),
        ("pointerId", ctypes.c_uint32),
        ("frameId", ctypes.c_uint32),
        ("pointerFlags", ctypes.c_uint32),
        ("sourceDevice", ctypes.c_void_p),
        ("hwndTarget", ctypes.c_void_p),
        ("ptPixelLocation", _POINT),
        ("ptHimetricLocation", _POINT),
        ("ptPixelLocationRaw", _POINT),
        ("ptHimetricLocationRaw", _POINT),
        ("dwTime", ctypes.c_uint32),
        ("historyCount", ctypes.c_uint32),
        ("InputData", ctypes.c_int32),
        ("dwKeyStates", ctypes.c_uint32),
        ("PerformanceCount", ctypes.c_uint64),
        ("ButtonChangeType", ctypes.c_int32),
    ]


class _POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", _POINTER_INFO),
        ("touchFlags", ctypes.c_uint32),
        ("touchMask", ctypes.c_uint32),
        ("rcContact", _RECT),
        ("rcContactRaw", _RECT),
        ("orientation", ctypes.c_uint32),
        ("pressure", ctypes.c_uint32),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUT_UNION)]


@dataclass(frozen=True)
class ClientGeometry:
    origin_x: int
    origin_y: int
    width: int
    height: int

    def client_to_screen(self, pt: Point) -> Point:
        return Point(self.origin_x + pt.x, self.origin_y + pt.y)


class ArknightsInput:
    """Win32 foreground, cursor, TouchInjector, and AFA hotkey dispatcher for Arknights PC."""

    _touch_initialized = False

    def __init__(self, hotkeys: AfaHotkeys | None = None):
        self.settings_error = ""
        self.guard = None
        self._settings_stamp = None
        try:
            self.hotkeys = hotkeys or AfaHotkeys.load()
        except (OSError, ValueError) as exc:
            self.settings_error = str(exc)
            self.hotkeys = AfaHotkeys.load(Path("__defaults__"))
        self._down = False
        self._last_touch = Point(0, 0)
        if os.name == "nt":
            self._u32 = ctypes.WinDLL("user32", use_last_error=True)
            self._u32.FindWindowW.restype = ctypes.c_void_p
            self._u32.GetForegroundWindow.restype = ctypes.c_void_p
            self._u32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int)
            self._u32.SendInput.restype = ctypes.c_uint
            self._u32.MapVirtualKeyW.argtypes = (ctypes.c_uint, ctypes.c_uint)
            self._u32.MapVirtualKeyW.restype = ctypes.c_uint
            self._u32.InitializeTouchInjection.argtypes = (ctypes.c_uint32, ctypes.c_uint32)
            self._u32.InitializeTouchInjection.restype = ctypes.c_int
            self._u32.InjectTouchInput.argtypes = (ctypes.c_uint32, ctypes.POINTER(_POINTER_TOUCH_INFO))
            self._u32.InjectTouchInput.restype = ctypes.c_int
        else:
            self._u32 = None

    def prepare(self):
        keys = AfaHotkeys.load()
        keys.validate()
        self.hotkeys = keys
        self._settings_stamp = Path(keys.source).stat().st_mtime_ns
        self.settings_error = ""

    def check_settings(self):
        if self._settings_stamp is not None:
            stamp = Path(self.hotkeys.source).stat().st_mtime_ns
            if stamp != self._settings_stamp:
                if AfaHotkeys.load() != self.hotkeys:
                    raise RuntimeError("AFA 设置已修改，请重新开始或从暂停处继续")
                self._settings_stamp = stamp

    def is_elevated(self) -> bool:
        if os.name != "nt":
            return False
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def find_game_window(self) -> int:
        if self._u32 is None:
            return 0
        hwnd = self._u32.FindWindowW("UnityWndClass", "明日方舟")
        if not hwnd:
            hwnd = self._u32.FindWindowW(None, "明日方舟")
        return int(hwnd or 0)

    def is_game_foreground(self, hwnd: int | None = None) -> bool:
        if self._u32 is None:
            return False
        target = hwnd or self.find_game_window()
        if not target:
            return False
        fg = int(self._u32.GetForegroundWindow() or 0)
        return fg == target

    def get_client_geometry(self, hwnd: int) -> ClientGeometry:
        rc = _RECT()
        if not self._u32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
            raise OSError("GetClientRect failed")
        pt = _POINT(0, 0)
        if not self._u32.ClientToScreen(ctypes.c_void_p(hwnd), ctypes.byref(pt)):
            raise OSError("ClientToScreen failed")
        return ClientGeometry(
            origin_x=int(pt.x),
            origin_y=int(pt.y),
            width=int(rc.right - rc.left),
            height=int(rc.bottom - rc.top),
        )

    def set_cursor_pos(self, screen: Point):
        if self._u32 is None:
            return
        if not self._u32.SetCursorPos(int(screen.x), int(screen.y)):
            raise OSError(f"SetCursorPos({screen}) failed: err={ctypes.get_last_error()}")

    def park_cursor(self, geom: ClientGeometry):
        safe = Point(int(geom.width * 0.02), int(geom.height * 0.25))
        self.set_cursor_pos(geom.client_to_screen(safe))

    def ensure_touch_initialized(self):
        if self._u32 is None:
            return
        if not ArknightsInput._touch_initialized:
            ok = self._u32.InitializeTouchInjection(3, TOUCH_FEEDBACK_DEFAULT)
            if not ok:
                err = ctypes.get_last_error()
                raise OSError(f"InitializeTouchInjection failed: err={err}")
            ArknightsInput._touch_initialized = True

    def _inject_touch(self, screen: Point, flags: int):
        self.ensure_touch_initialized()
        info = _POINTER_TOUCH_INFO()
        info.pointerInfo.pointerType = PT_TOUCH
        info.pointerInfo.pointerId = 0
        info.pointerInfo.pointerFlags = flags
        info.pointerInfo.ptPixelLocation = _POINT(int(screen.x), int(screen.y))
        info.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_ORIENTATION | TOUCH_MASK_PRESSURE
        info.rcContact = _RECT(
            int(screen.x) - CONTACT_RADIUS,
            int(screen.y) - CONTACT_RADIUS,
            int(screen.x) + CONTACT_RADIUS,
            int(screen.y) + CONTACT_RADIUS,
        )
        info.orientation = ORIENTATION
        info.pressure = PRESSURE
        ok = self._u32.InjectTouchInput(1, ctypes.byref(info))
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(f"InjectTouchInput({screen}, 0x{flags:x}) failed: err={err}")

    def swipe_screen_path(self, points: list[Point]):
        if not points:
            raise ValueError("Empty swipe path")
        self._last_touch = points[0]
        self._inject_touch(points[0], POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_DOWN)
        self._down = True
        try:
            for pt in points[1:]:
                precise_sleep(SWIPE_STEP_S)
                if self.guard:
                    self.guard()
                self._last_touch = pt
                self._inject_touch(pt, POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_UPDATE)
            # Send UPDATE before UP so Unity never treats drop point as initial press
            self._inject_touch(self._last_touch, POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_UPDATE)
            self._inject_touch(self._last_touch, POINTER_FLAG_UP)
            self._down = False
        except Exception:
            self.release_touch_if_down()
            raise

    def release_touch_if_down(self):
        if self._down and self._u32 is not None:
            try:
                self._inject_touch(self._last_touch, POINTER_FLAG_UP)
            except Exception:
                pass
            self._down = False

    def _send_input(self, event: _INPUT):
        if self._u32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT)) != 1:
            raise OSError(f"Windows 未接受输入事件，SendInput 错误码 {ctypes.get_last_error()}")

    def send_hotkey(self, hk: Hotkey, hold_s: float = 0.03):
        if self._u32 is None:
            return
        self.check_settings()
        if self.guard:
            self.guard()
        if hk.kind == "key":
            scan = self._u32.MapVirtualKeyW(hk.code, 0)
            down = _INPUT(type=INPUT_KEYBOARD)
            down.u.ki = _KEYBDINPUT(wVk=hk.code, wScan=scan, dwFlags=0, time=0, dwExtraInfo=0)
            up = _INPUT(type=INPUT_KEYBOARD)
            up.u.ki = _KEYBDINPUT(wVk=hk.code, wScan=scan, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
        elif hk.kind == "xbutton":
            down = _INPUT(type=INPUT_MOUSE)
            down.u.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=hk.code, dwFlags=MOUSEEVENTF_XDOWN, time=0, dwExtraInfo=0)
            up = _INPUT(type=INPUT_MOUSE)
            up.u.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=hk.code, dwFlags=MOUSEEVENTF_XUP, time=0, dwExtraInfo=0)
        elif hk.kind == "wheel":
            ev = _INPUT(type=INPUT_MOUSE)
            ev.u.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=hk.code & 0xFFFFFFFF, dwFlags=MOUSEEVENTF_WHEEL, time=0, dwExtraInfo=0)
            self._send_input(ev)
            return
        else:
            raise ValueError(f"未知的热键类型 {hk.kind}")
        self._send_input(down)
        try:
            precise_sleep(hold_s)
        finally:
            self._send_input(up)

    def pause_battle(self):
        self.send_hotkey(self.hotkeys.press_pause)

    def resume_battle(self):
        self.send_hotkey(self.hotkeys.release_pause)

    def step_1x(self):
        self.send_hotkey(self.hotkeys.step_1x)

    def pause_skill(self):
        self.send_hotkey(self.hotkeys.pause_skill)

    def pause_retreat(self):
        self.send_hotkey(self.hotkeys.pause_retreat)
