"""F07 v3.0 fast deployment bar vision & avatar binding store.

- Captures Arknights client area via Win32 PrintWindow (never interferes with CostBarRuler WGC).
- Detects deployment bar cards using MAA's BattleOpersFlag.png template + OpenCV TM_CCOEFF_NORMED.
- Directly reuses F07/bindings.json 60x60 BGRA avatars (compatible with existing saved avatars).
"""
import base64
import ctypes
import json
import os
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from f07_tile import REF_HEIGHT, REF_WIDTH, Point, Rect, Viewport

FLAG_ROI = Rect(0, 560, 1280, 80)
FLAG_THRESHOLD = 0.65

CLICK_MOVE = Rect(-45, 6, 75, 120)
AVAILABLE_MOVE = Rect(0, 0, 10, 10)
COOLING_MOVE = Rect(-68, 124, 114, 4)
AVATAR_MOVE = Rect(7, 32, 60, 60)

AVATAR_THRESHOLD = 0.78
AVATAR_COOLING_THRESHOLD = 0.50
AVATAR_DRONE_THRESHOLD = 0.68

PAUSE_BUTTON_ROI = Rect(1165, 20, 75, 65)
HUD_THRESHOLD = 0.60


@dataclass
class Card:
    index: int
    available: bool
    cooling: bool
    click_rect: Rect
    avatar_rect: Rect
    avatar_bgra: np.ndarray  # shape (H, W, 4), uint8 BGRA

    @property
    def drag_origin(self) -> Point:
        return self.click_rect.center

    @property
    def tracking_threshold(self) -> float:
        return AVATAR_COOLING_THRESHOLD if self.cooling else AVATAR_THRESHOLD

    def avatar_bytes(self) -> bytes:
        return np.ascontiguousarray(self.avatar_bgra, dtype=np.uint8).tobytes()


def capture_window_client_bgra(hwnd: int) -> np.ndarray:
    """Capture a window's client area into an (H, W, 4) uint8 BGRA numpy array via Win32 PrintWindow."""
    if os.name != "nt":
        raise RuntimeError("Win32 capture is only supported on Windows")

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint32),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", ctypes.c_uint16),
            ("biBitCount", ctypes.c_uint16),
            ("biCompression", ctypes.c_uint32),
            ("biSizeImage", ctypes.c_uint32),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", ctypes.c_uint32),
            ("biClrImportant", ctypes.c_uint32),
        ]

    u32 = ctypes.windll.user32
    g32 = ctypes.windll.gdi32
    rc = RECT()
    if not u32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
        raise OSError("GetClientRect failed")
    w = int(rc.right - rc.left)
    h = int(rc.bottom - rc.top)
    if w <= 0 or h <= 0:
        raise ValueError(f"游戏窗口客户区尺寸无效: {w}x{h}（可能已最小化）")

    hwnd_dc = u32.GetDC(ctypes.c_void_p(hwnd))
    if not hwnd_dc:
        raise OSError("GetDC failed")
    mem_dc = g32.CreateCompatibleDC(hwnd_dc)
    bmp = g32.CreateCompatibleBitmap(hwnd_dc, w, h)
    old = g32.SelectObject(mem_dc, bmp)
    try:
        # PW_CLIENTONLY (0x1) | PW_RENDERFULLCONTENT (0x2) = 0x3 works reliably for Unity/DirectX windows
        ok = u32.PrintWindow(ctypes.c_void_p(hwnd), mem_dc, 0x3)
        if not ok:
            SRCCOPY = 0x00CC0020
            g32.BitBlt(mem_dc, 0, 0, w, h, hwnd_dc, 0, 0, SRCCOPY)

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = g32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        if lines != h:
            raise OSError(f"GetDIBits failed (lines={lines}/{h})")
        arr = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4)).copy()
        return arr
    finally:
        g32.SelectObject(mem_dc, old)
        g32.DeleteObject(bmp)
        g32.DeleteDC(mem_dc)
        u32.ReleaseDC(ctypes.c_void_p(hwnd), hwnd_dc)


def resample_to_reference(client_bgra: np.ndarray, viewport: Viewport) -> np.ndarray:
    c = viewport.content
    h, w = client_bgra.shape[:2]
    x1 = max(0, min(c.x, w))
    y1 = max(0, min(c.y, h))
    x2 = max(x1 + 1, min(c.right, w))
    y2 = max(y1 + 1, min(c.bottom, h))
    crop = client_bgra[y1:y2, x1:x2]
    if crop.shape[1] == REF_WIDTH and crop.shape[0] == REF_HEIGHT:
        return crop
    return cv2.resize(crop, (REF_WIDTH, REF_HEIGHT), interpolation=cv2.INTER_LINEAR)


class DeploymentVision:
    """Finds deployment cards on 1280x720 reference frames and tracks operator avatars."""

    def __init__(self, maa_resource_dir: Path):
        self.maa_resource_dir = Path(maa_resource_dir)
        flag_path = self._find_template("BattleOpersFlag.png")
        img = cv2.imread(str(flag_path), cv2.IMREAD_UNCHANGED)
        if img is None:
            raise FileNotFoundError(f"无法读取模板图片: {flag_path}")
        if img.ndim == 2:
            bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        elif img.shape[2] == 4:
            bgr = img[:, :, :3].copy()
        else:
            bgr = img.copy()
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        # MAA maskRange [1, 255]: ignore pure black pixels
        self.flag_bgr = bgr
        self.flag_mask = ((gray >= 1).astype(np.uint8) * 255)
        self.flag_h, self.flag_w = bgr.shape[:2]

        # Optional BattleOfficiallyBegin.png for exact F0 battle-start detection
        self.begin_bgr = None
        self.begin_mask = None
        try:
            begin_path = self._find_template("BattleOfficiallyBegin.png")
            bimg = cv2.imread(str(begin_path), cv2.IMREAD_UNCHANGED)
            if bimg is not None:
                bbgr = cv2.cvtColor(bimg, cv2.COLOR_GRAY2BGR) if bimg.ndim == 2 else bimg[:, :, :3].copy()
                bgray = cv2.cvtColor(bbgr, cv2.COLOR_BGR2GRAY)
                self.begin_bgr = bbgr
                self.begin_mask = ((bgray >= 100).astype(np.uint8) * 255)
        except Exception:
            pass

    def battle_hud_visible(self, ref_bgra: np.ndarray, viewport: Viewport) -> bool:
        """Return True if the top-right Arknights battle pause icon is visible (exact F0 trigger)."""
        if self.begin_bgr is None:
            return False
        roi = viewport.hud_rect_ref(PAUSE_BUTTON_ROI, "right", "top").clamped(REF_WIDTH, REF_HEIGHT)
        patch = ref_bgra[roi.y:roi.bottom, roi.x:roi.right, :3]
        bh, bw = self.begin_bgr.shape[:2]
        if patch.shape[0] < bh or patch.shape[1] < bw:
            return False
        res = cv2.matchTemplate(patch, self.begin_bgr, cv2.TM_CCOEFF_NORMED, mask=self.begin_mask)
        res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)
        _minv, maxv, _, _ = cv2.minMaxLoc(res)
        return float(maxv) >= HUD_THRESHOLD

    def _find_template(self, filename: str) -> Path:
        root = self.maa_resource_dir / "template"
        for p in root.rglob(filename):
            if p.is_file():
                return p
        raise FileNotFoundError(f"在 {root} 下找不到模板 {filename}")

    def analyze(self, ref_bgra: np.ndarray, viewport: Viewport) -> list[Card]:
        band = viewport.hud_rect_ref(FLAG_ROI, "left", "bottom")
        roi = Rect(0, band.y, REF_WIDTH, band.h).clamped(REF_WIDTH, REF_HEIGHT)
        patch = ref_bgra[roi.y:roi.bottom, roi.x:roi.right, :3]
        if patch.shape[0] < self.flag_h or patch.shape[1] < self.flag_w:
            return []

        res = cv2.matchTemplate(patch, self.flag_bgr, cv2.TM_CCOEFF_NORMED, mask=self.flag_mask)
        res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)

        # Non-maximum suppression (greedy peaks >= FLAG_THRESHOLD, separated by at least ~35px horizontally)
        peaks: list[tuple[int, int, float]] = []
        work = res.copy()
        while True:
            _minv, maxv, _minl, maxl = cv2.minMaxLoc(work)
            if maxv < FLAG_THRESHOLD:
                break
            px, py = int(maxl[0]), int(maxl[1])
            peaks.append((roi.x + px, roi.y + py, float(maxv)))
            x0 = max(0, px - 25)
            x1 = min(work.shape[1], px + 26)
            y0 = max(0, py - 15)
            y1 = min(work.shape[0], py + 16)
            work[y0:y1, x0:x1] = -1.0

        peaks.sort(key=lambda t: t[0])
        cards: list[Card] = []
        for fx, fy, _score in peaks:
            flag_rect = Rect(fx, fy, self.flag_w, self.flag_h)
            click_rect = flag_rect.moved(CLICK_MOVE).clamped(REF_WIDTH, REF_HEIGHT)
            avail_rect = flag_rect.moved(AVAILABLE_MOVE).clamped(REF_WIDTH, REF_HEIGHT)
            cool_rect = flag_rect.moved(COOLING_MOVE).clamped(REF_WIDTH, REF_HEIGHT)
            avatar_rect = click_rect.moved(AVATAR_MOVE).clamped(REF_WIDTH, REF_HEIGHT)
            if click_rect.is_empty or avatar_rect.is_empty:
                continue

            avail_patch = ref_bgra[avail_rect.y:avail_rect.bottom, avail_rect.x:avail_rect.right, :3]
            available = False
            if avail_patch.size > 0:
                hsv_a = cv2.cvtColor(avail_patch, cv2.COLOR_BGR2HSV)
                available = float(np.mean(hsv_a[:, :, 2])) >= 100.0

            cool_patch = ref_bgra[cool_rect.y:cool_rect.bottom, cool_rect.x:cool_rect.right, :3]
            cooling = False
            if cool_patch.size > 0:
                hsv_c = cv2.cvtColor(cool_patch, cv2.COLOR_BGR2HSV)
                # OpenCV H is [0,180] (half of 0..360), S/V are [0,255]
                in_cool = (
                    (hsv_c[:, :, 0] <= 20)
                    & (hsv_c[:, :, 1] >= 100)
                    & (hsv_c[:, :, 2] <= 150)
                )
                cooling = int(np.count_nonzero(in_cool)) >= 300

            avatar_bgra = ref_bgra[avatar_rect.y:avatar_rect.bottom, avatar_rect.x:avatar_rect.right].copy()
            cards.append(
                Card(
                    index=len(cards),
                    available=available,
                    cooling=cooling,
                    click_rect=click_rect,
                    avatar_rect=avatar_rect,
                    avatar_bgra=avatar_bgra,
                )
            )
        return cards

    @staticmethod
    def match_score(card: Card, avatar_bgra: np.ndarray) -> float:
        a = card.avatar_bgra[:, :, :3]
        b = avatar_bgra[:, :, :3]
        if a.shape != b.shape:
            b = cv2.resize(b, (a.shape[1], a.shape[0]), interpolation=cv2.INTER_LINEAR)
        res = cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)
        val = float(res[0, 0])
        return val if np.isfinite(val) else 0.0

    @classmethod
    def track(cls, cards: list[Card], avatar_bgra: np.ndarray, threshold: float | None = None) -> tuple[Card | None, float]:
        best_card = None
        best_score = -1.0
        for card in cards:
            sc = cls.match_score(card, avatar_bgra)
            if sc > best_score:
                best_score = sc
                best_card = card
        if best_card is None:
            return None, 0.0
        th = threshold if threshold is not None else best_card.tracking_threshold
        return (best_card if best_score >= th else None), best_score


class AvatarStore:
    """Reads & saves 60x60 BGRA operator avatars in F07/bindings.json (compatible with repl-app)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.avatars: dict[str, np.ndarray] = {}
        self._raw_doc: dict = {"profiles": {}, "avatars": {}}
        self.load()

    def load(self):
        self.avatars.clear()
        if not self.path.is_file():
            return
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except Exception:
            return
        if not isinstance(doc, dict):
            return
        self._raw_doc = doc
        av_map = doc.get("avatars") or {}
        for name, entry in av_map.items():
            if not isinstance(entry, dict):
                continue
            b64 = entry.get("bgra_base64") or entry.get("avatar_base64")
            w = int(entry.get("width", 60))
            h = int(entry.get("height", 60))
            if not b64 or w <= 0 or h <= 0:
                continue
            try:
                raw = base64.b64decode(b64)
                if len(raw) == w * h * 4:
                    self.avatars[name] = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 4)).copy()
            except Exception:
                continue

        # Also backfill from profiles if any name wasn't in global avatars
        for prof in (doc.get("profiles") or {}).values():
            if not isinstance(prof, dict):
                continue
            for b in prof.get("bindings") or []:
                name = b.get("name")
                if not name or name in self.avatars:
                    continue
                b64 = b.get("avatar_base64") or b.get("bgra_base64")
                w = int(b.get("width", 60))
                h = int(b.get("height", 60))
                if not b64:
                    continue
                try:
                    raw = base64.b64decode(b64)
                    if len(raw) == w * h * 4:
                        self.avatars[name] = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 4)).copy()
                except Exception:
                    continue

    def get(self, name: str) -> np.ndarray | None:
        return self.avatars.get(name)

    def save_avatar(self, name: str, avatar_bgra: np.ndarray):
        arr = np.ascontiguousarray(avatar_bgra, dtype=np.uint8)
        h, w = arr.shape[:2]
        self.avatars[name] = arr.copy()
        self._raw_doc.setdefault("profiles", {})
        self._raw_doc.setdefault("avatars", {})
        self._raw_doc["avatars"][name] = {
            "width": int(w),
            "height": int(h),
            "bgra_base64": base64.b64encode(arr.tobytes()).decode("ascii"),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._raw_doc, ensure_ascii=False, indent=2), encoding="utf-8")
