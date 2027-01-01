"""作业校验和暂停续跑共用同一套动作解释规则。"""
import json
from dataclasses import dataclass
from pathlib import Path

from f07_tile import TileProjection, is_on_screen

ACTION_NAMES = {"Deploy": "部署", "Skill": "技能", "Retreat": "撤退", "Output": "提示"}
KINDS = {key.lower(): key for key in ACTION_NAMES}
KINDS.update({name: key for key, name in ACTION_NAMES.items()})
KINDS.update({"useskill": "Skill", "输出": "Output", "打印": "Output"})
DIRECTIONS = {"左": "Left", "右": "Right", "上": "Up", "下": "Down", "无": "None"}
DIRECTIONS.update({value.lower(): value for value in list(DIRECTIONS.values())})


def integer(value, label):
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    if type(value) is not int or value < 0:
        raise ValueError(f"{label}应为非负整数，当前为 {value!r}")
    return value


@dataclass
class JobAction:
    index: int
    kind: str
    frame: int
    name: str
    location: tuple[int, int] | None = None
    direction: str = "None"
    doc: str = ""
    status: str = "pending"
    landed: int | None = None
    estimated: bool = False
    review: str = ""

    @property
    def label(self):
        target = self.doc if self.kind == "Output" and self.doc else self.name
        pos = f" {self.location}" if self.location else ""
        return f"{ACTION_NAMES[self.kind]} {target}{pos}".strip()

    @classmethod
    def parse(cls, index, raw):
        row = f"第 {index + 1} 步"
        if not isinstance(raw, dict):
            raise ValueError(f"{row} 缺少动作信息")
        kind = KINDS.get(str(raw.get("type", "Deploy")).strip().lower())
        if not kind:
            raise ValueError(f"{row} 不支持动作 {raw.get('type')!r}")
        frame = integer(raw.get("frame"), row + " 帧号")
        name = str(raw.get("name") or "").strip()
        loc = raw.get("location")
        if loc is not None:
            if not isinstance(loc, (list, tuple)) or len(loc) != 2:
                raise ValueError(f"{row} 格子需要横、纵两个坐标")
            loc = (integer(loc[0], row + " 横坐标"), integer(loc[1], row + " 纵坐标"))
        direction = "None"
        if kind == "Deploy":
            if not name or loc is None:
                raise ValueError(f"{row} 部署需要名称和格子")
            direction = DIRECTIONS.get(str(raw.get("direction", "Right")).strip().lower())
            if not direction:
                raise ValueError(f"{row} 朝向只能填上、下、左、右或无")
        if kind in ("Skill", "Retreat") and not name and loc is None:
            raise ValueError(f"{row} 需要名称或格子")
        return cls(index, kind, frame, name, loc, direction, str(raw.get("doc") or "").strip())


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
    def load(cls, path):
        path = Path(path)
        return cls.parse(path, json.loads(path.read_text(encoding="utf-8-sig")))

    @classmethod
    def parse(cls, path, data):
        if not isinstance(data, dict) or not str(data.get("stage_name") or "").strip():
            raise ValueError("请填写关卡编号 stage_name")
        meta = data.get("frame_replicator", {})
        if meta is True:
            meta = {}
        if not isinstance(meta, dict) or meta.get("speed", "1x") != "1x":
            raise ValueError("帧操作业只支持 1 倍速，请检查 frame_replicator 设置")
        finish = str(meta.get("after_last_action", "resume")).strip().lower()
        if finish not in ("resume", "pause"):
            raise ValueError("最后一步后请指定 resume 或 pause")
        raw = data.get("actions")
        if not isinstance(raw, list) or not raw:
            raise ValueError("作业里至少需要一个动作")
        actions = [JobAction.parse(i, a) for i, a in enumerate(raw)]
        for prev, cur in zip(actions, actions[1:]):
            if cur.frame < prev.frame:
                raise ValueError(f"第 {cur.index + 1} 步 F{cur.frame} 早于上一步 F{prev.frame}，请检查顺序")
        doc = data.get("doc") or {}
        deferred = meta.get("deferred_targets") or []
        opers = data.get("opers") or []
        if not isinstance(deferred, list) or not isinstance(opers, list) or not isinstance(doc, dict):
            raise ValueError("请检查编队、召唤物列表和作业说明的格式")
        return cls(path, str(data["stage_name"]).strip(), str(doc.get("title") or path.stem),
                   str(doc.get("details") or ""), finish, set(map(str, deferred)), opers, actions)

    def check_map(self, projection: TileProjection):
        field = {}
        for action in self.actions:
            if action.kind == "Output":
                continue
            loc = action.location or field.get(action.name)
            prefix = f"第 {action.index + 1} 步 F{action.frame} {action.label}"
            if loc is None:
                raise ValueError(f"{prefix} 找不到之前的部署记录，请填写格子")
            project = projection.side_pos if action.kind == "Deploy" else projection.normal_pos
            point = project(*loc)
            if point is None or not is_on_screen(point):
                raise ValueError(f"{prefix} 的格子 {loc} 不在当前地图可见范围内")
            update_field(field, action)

    def continuation(self, cutoff: int):
        field = {}
        for action in self.actions:
            if action.frame > cutoff:
                if action.index == 0:
                    raise ValueError("还没到第一步，请直接开始执行")
                return action.index, field
            update_field(field, action)
        raise ValueError("当前帧之后没有剩余动作")


def update_field(field, action):
    if action.kind == "Deploy":
        field[action.name] = action.location
    elif action.kind == "Retreat":
        if action.location is None:
            field.pop(action.name, None)
        else:
            for name, location in list(field.items()):
                if location == action.location:
                    del field[name]
