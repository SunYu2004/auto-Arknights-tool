"""F07 v3.0 stage tile-to-screen projection & viewport mapping.

Ports the 4x4 Unity perspective camera projection for Arknights-Tile-Pos
(1280x720 reference space -> client pixel coordinates, with normal vs side view).
"""
import json
import math
from dataclasses import dataclass
from pathlib import Path
from f07_paths import APP_DIR

REF_WIDTH = 1280
REF_HEIGHT = 720
REF_ASPECT = REF_WIDTH / REF_HEIGHT
DEFAULT_UI_SCALER = 1.0

DEG = math.pi / 180.0
REL_POS_X = 1.313_338_684_082_031_2
REL_POS_Y = 1.314_337_134_361_267
REL_POS_Z = -0.396_787_405_014_038_1


@dataclass(frozen=True)
class Point:
    x: int
    y: int

    def distance_to(self, other: "Point") -> float:
        return math.hypot(self.x - other.x, self.y - other.y)


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def center(self) -> Point:
        return Point(self.x + self.w // 2, self.y + self.h // 2)

    @property
    def is_empty(self) -> bool:
        return self.w <= 0 or self.h <= 0

    def moved(self, delta: "Rect") -> "Rect":
        return Rect(self.x + delta.x, self.y + delta.y, delta.w, delta.h)

    def clamped(self, max_w: int, max_h: int) -> "Rect":
        x1 = max(0, min(self.x, max_w))
        y1 = max(0, min(self.y, max_h))
        x2 = max(x1, min(self.right, max_w))
        y2 = max(y1, min(self.bottom, max_h))
        return Rect(x1, y1, x2 - x1, y2 - y1)


def ui_edge_scale(ui_scaler: float = DEFAULT_UI_SCALER) -> float:
    if not math.isfinite(ui_scaler):
        ui_scaler = DEFAULT_UI_SCALER
    s = max(0.0, min(1.0, float(ui_scaler)))
    return 0.9 + 0.1 * s


def read_arknights_ui_scaler() -> float:
    """Read Arknights PC uiScaler from Windows registry if available; default 1.0."""
    try:
        import winreg
        for subkey in (
            r"Software\Hypergryph\Arknights",
            r"Software\Hypergryph\明日方舟",
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                    i = 0
                    while True:
                        try:
                            name, val, _ = winreg.EnumValue(k, i)
                            i += 1
                            if "uiscaler" in name.lower():
                                if isinstance(val, (int, float)):
                                    # Unity PlayerPrefs sometimes stores float bits as int or direct float
                                    fv = float(val)
                                    if 0.0 <= fv <= 1.0:
                                        return fv
                                elif isinstance(val, bytes) and len(val) in (4, 8):
                                    import struct
                                    fv = struct.unpack("<d" if len(val) == 8 else "<f", val)[0]
                                    if math.isfinite(fv) and 0.0 <= fv <= 1.0:
                                        return float(fv)
                        except OSError:
                            break
            except OSError:
                continue
    except Exception:
        pass
    return DEFAULT_UI_SCALER


class Viewport:
    def __init__(self, client_width: int, client_height: int, ui_scaler: float = DEFAULT_UI_SCALER):
        self.client_width = max(1, int(client_width))
        self.client_height = max(1, int(client_height))
        cw, ch = float(self.client_width), float(self.client_height)
        aspect = cw / ch
        if aspect >= REF_ASPECT:
            content_w, content_h = ch * REF_ASPECT, ch
        else:
            content_w, content_h = cw, cw / REF_ASPECT
        self.content = Rect(
            int(round((cw - content_w) / 2.0)),
            int(round((ch - content_h) / 2.0)),
            int(round(content_w)),
            int(round(content_h)),
        )
        self.scale = content_w / float(REF_WIDTH)
        self.edge_scale = ui_edge_scale(ui_scaler)

    def field_to_client(self, ref: Point) -> Point:
        return Point(
            self.content.x + int(round(ref.x * self.scale)),
            self.content.y + int(round(ref.y * self.scale)),
        )

    def client_to_field(self, client: Point) -> Point:
        return Point(
            int(round((client.x - self.content.x) / self.scale)),
            int(round((client.y - self.content.y) / self.scale)),
        )

    def hud_rect_ref(self, ref: Rect, h_anchor: str = "left", v_anchor: str = "bottom") -> Rect:
        e = self.edge_scale
        w = int(round(ref.w * e))
        h = int(round(ref.h * e))
        if h_anchor == "left":
            x = int(round(ref.x * e))
        else:
            from_right = REF_WIDTH - ref.right
            x = REF_WIDTH - int(round(from_right * e)) - w
        if v_anchor == "top":
            y = int(round(ref.y * e))
        else:
            from_bottom = REF_HEIGHT - ref.bottom
            y = REF_HEIGHT - int(round(from_bottom * e)) - h
        return Rect(x, y, w, h)


def _mat4_mul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    out = [[0.0] * 4 for _ in range(4)]
    for i in range(4):
        for j in range(4):
            out[i][j] = sum(a[i][k] * b[k][j] for k in range(4))
    return out


def _mat4_mul_point(m: list[list[float]], p: tuple[float, float, float]) -> list[float]:
    v = (p[0], p[1], p[2], 1.0)
    return [sum(m[i][k] * v[k] for k in range(4)) for i in range(4)]


def _camera_matrix(pos: tuple[float, float, float], side: bool) -> list[list[float]]:
    euler_y = 10.0 * DEG if side else 0.0
    euler_x = 30.0 * DEG
    fov_2_y = 20.0 * DEG
    near, far = 0.3, 1000.0
    ratio = REF_HEIGHT / REF_WIDTH
    cos_y, sin_y = math.cos(euler_y), math.sin(euler_y)
    cos_x, sin_x = math.cos(euler_x), math.sin(euler_x)
    tan_f = math.tan(fov_2_y)

    translate = [
        [1.0, 0.0, 0.0, -pos[0]],
        [0.0, 1.0, 0.0, -pos[1]],
        [0.0, 0.0, 1.0, -pos[2]],
        [0.0, 0.0, 0.0, 1.0],
    ]
    rot_y = [
        [cos_y, 0.0, sin_y, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [-sin_y, 0.0, cos_y, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    # Note: 3rd row intentionally [0, -sin_x, -cos_x, 0] to match Unity left-handed coords
    rot_x = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, cos_x, -sin_x, 0.0],
        [0.0, -sin_x, -cos_x, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    proj = [
        [ratio / tan_f, 0.0, 0.0, 0.0],
        [0.0, 1.0 / tan_f, 0.0, 0.0],
        [0.0, 0.0, -(far + near) / (far - near), -(far * near * 2.0) / (far - near)],
        [0.0, 0.0, -1.0, 0.0],
    ]
    return _mat4_mul(_mat4_mul(_mat4_mul(proj, rot_x), rot_y), translate)


@dataclass
class LevelData:
    stage_id: str
    code: str
    name: str
    width: int
    height: int
    view: list[list[float]]
    tiles: list[list[dict]]

    def tile(self, x: int, y: int) -> dict | None:
        if 0 <= y < self.height and 0 <= x < self.width:
            return self.tiles[y][x]
        return None


def world_to_screen(level: LevelData, world: tuple[float, float, float], side: bool, offset=(0.0, 0.0, 0.0)) -> Point:
    base = level.view[1 if side else 0]
    pos = (base[0] + offset[0], base[1] + offset[1], base[2] + offset[2])
    m = _camera_matrix(pos, side)
    v = _mat4_mul_point(m, world)
    w = v[3]
    nx = (v[0] / w + 1.0) / 2.0
    ny = (v[1] / w + 1.0) / 2.0
    return Point(int(round(nx * REF_WIDTH)), int(round((1.0 - ny) * REF_HEIGHT)))


def tile_world_pos(level: LevelData, x: int, y: int) -> tuple[float, float, float] | None:
    t = level.tile(x, y)
    if t is None:
        return None
    ht = int(t.get("heightType", 0))
    return (
        float(x) - (level.width - 1.0) / 2.0,
        (level.height - 1.0) / 2.0 - float(y),
        ht * -0.4,
    )


class TileProjection:
    def __init__(self, level: LevelData, shift: tuple[float, float] = (0.0, 0.0)):
        self.level = level
        offset = (-shift[0], shift[1], 0.0)
        self.normal: dict[tuple[int, int], Point] = {}
        self.side: dict[tuple[int, int], Point] = {}
        self.has_multi_stages = False

        for y in range(level.height):
            for x in range(level.width):
                world = tile_world_pos(level, x, y)
                if world is None:
                    continue
                n = world_to_screen(level, world, False, offset)
                s = world_to_screen(level, world, True, offset)
                t = level.tile(x, y)
                tk = (t.get("tileKey") or "") if t else ""
                if (t and (t.get("isStart") or t.get("isEnd") or "start" in tk or "end" in tk)):
                    if not (-REF_WIDTH * 0.05 <= n.x <= REF_WIDTH * 1.05 and -REF_HEIGHT * 0.05 <= n.y <= REF_HEIGHT * 1.05):
                        self.has_multi_stages = True
                self.normal[(x, y)] = n
                self.side[(x, y)] = s

        stage_shift = level.view[0][0] if self.has_multi_stages else 0.0
        self.retreat_button = world_to_screen(level, (-REL_POS_X + stage_shift, REL_POS_Y, REL_POS_Z), True)
        self.skill_button = world_to_screen(level, (REL_POS_X + stage_shift, -REL_POS_Y, REL_POS_Z), True)

    def normal_pos(self, x: int, y: int) -> Point | None:
        return self.normal.get((x, y))

    def side_pos(self, x: int, y: int) -> Point | None:
        return self.side.get((x, y))


def is_on_screen(p: Point) -> bool:
    return 0 <= p.x < REF_WIDTH and 0 <= p.y < REF_HEIGHT


class LevelPack:
    """Loads stages from MAA's Arknights-Tile-Pos directory."""

    def __init__(self, tile_pos_dir: Path):
        self.tile_pos_dir = Path(tile_pos_dir)
        overview_path = self.tile_pos_dir / "overview.json"
        if not overview_path.is_file():
            raise FileNotFoundError(f"找不到 Arknights-Tile-Pos 索引文件: {overview_path}")
        self.overview: dict = json.loads(overview_path.read_text(encoding="utf-8"))

    def resolve_filename(self, query: str) -> str:
        q = query.strip()
        ql = q.lower()
        # 1. Exact stageId match (prefer non-#f# challenge variant unless explicitly asked)
        exact_stage = []
        exact_code = []
        exact_level = []
        for entry in self.overview.values():
            sid = str(entry.get("stageId", ""))
            code = str(entry.get("code", ""))
            lid = str(entry.get("levelId", ""))
            fn = str(entry.get("filename", ""))
            if not fn:
                continue
            if sid.lower() == ql:
                exact_stage.append((sid, fn))
            if code.lower() == ql:
                exact_code.append((sid, fn))
            if lid.lower() == ql:
                exact_level.append((sid, fn))

        for bucket in (exact_stage, exact_level, exact_code):
            if bucket:
                bucket.sort(key=lambda pair: ("#f#" in pair[0], len(pair[0]), pair[1]))
                return bucket[0][1]

        # 2. Normalized code match (e.g. "main_06-02" -> "6-2" or "06-02")
        for entry in self.overview.values():
            sid = str(entry.get("stageId", "")).lower()
            if ql in sid or sid.endswith(ql):
                if "#f#" not in sid or "#f#" in ql:
                    return str(entry["filename"])

        raise KeyError(f"在 Arknights-Tile-Pos 中找不到关卡: {query}")

    def load_level(self, stage_name: str) -> LevelData:
        fn = self.resolve_filename(stage_name)
        p = self.tile_pos_dir / fn
        data = json.loads(p.read_text(encoding="utf-8"))
        return LevelData(
            stage_id=str(data.get("stageId", stage_name)),
            code=str(data.get("code", stage_name)),
            name=str(data.get("name", "")),
            width=int(data["width"]),
            height=int(data["height"]),
            view=data["view"],
            tiles=data["tiles"],
        )


def resolve_maa_resource_dir(config_dir: str = "") -> Path:
    candidates = []
    if config_dir:
        candidates.append(Path(config_dir))
    f07_cfg = APP_DIR / "F07" / "config.json"
    if f07_cfg.is_file():
        try:
            d = json.loads(f07_cfg.read_text(encoding="utf-8-sig"))
            if d.get("maa_resource_dir"):
                candidates.append(Path(d["maa_resource_dir"]))
        except Exception:
            pass
    candidates.extend([APP_DIR / "resource", APP_DIR / "MAA/resource",
                       APP_DIR.parent / "MAA/resource", APP_DIR / "F07/maa/resource"])
    for c in candidates:
        if (c / "Arknights-Tile-Pos/overview.json").is_file() and (c / "battle_data.json").is_file():
            return c
    raise FileNotFoundError("找不到 MAA resource 目录（需包含 Arknights-Tile-Pos/overview.json）")
