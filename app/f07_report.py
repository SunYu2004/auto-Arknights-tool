"""中文实战记录。只在动作边界留数据，逐帧处理不写截图。"""
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image


def save_json(path: Path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
        tmp = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        except Exception:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class BattleReport:
    def __init__(self, folder, job, tolerance, cutoff):
        self.path = folder / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.path.mkdir(parents=True)
        self.lines = []
        self.marks = []
        self.steps = Counter()
        self.header = [
            job.title, f"作业  {job.path.name}    关卡  {job.stage_name}",
            "允许晚 1 帧" if tolerance else "严格按帧",
            "从头执行" if cutoff is None else f"手动确认已完成至 F{cutoff}（含同帧全部动作）",
        ]
        self.before = None

    def write(self, job, phase, message, current):
        status = {"pending": "待执行", "active": "进行中", "done": "已执行",
                  "failed": "出错", "skipped": "已跳过", "aborted": "已中止"}
        lines = self.header + ["", *self.marks, "", phase + "  " + message,
                               f"最后读数  F{current}" if current is not None else "暂无战斗帧",
                               "步进统计  " + "   ".join(f"{n:+d} 帧 × {count}" for n, count in sorted(self.steps.items())),
                               "", "步骤    计划 → 落点    结果    动作"]
        for a in job.actions:
            landed = "—"
            if a.landed is not None:
                landed = f"F{a.landed} ({a.landed - a.frame:+d})"
                if a.estimated:
                    landed += " 估算"
            lines.append(f"{a.index+1:02}    F{a.frame} → {landed}    {status[a.status]}    {a.label}")
            if a.review:
                lines.append(f"      请核对画面  {a.review}")
        lines.extend(["", "落点记录游戏帧读数。请结合画面确认部署、开技或撤退是否成功。", "", *self.lines])
        (self.path / "本局记录.txt").write_text("\n".join(lines), encoding="utf-8-sig")

    def save_failure(self, after, prefix=""):
        for name, image in (("操作前", self.before), ("操作后" if prefix else "停止时", after)):
            if image is not None:
                Image.fromarray(image[:, :, 2::-1]).save(self.path / (prefix + name + ".png"))
