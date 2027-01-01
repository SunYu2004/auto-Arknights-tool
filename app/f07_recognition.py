"""Read MAA resources locally. Optional data-only refresh, no MAA process."""
import json
import urllib.request
from pathlib import Path
from f07_paths import APP_DIR
from datetime import datetime

import cv2
import numpy as np

from f07_report import save_json
from f07_tile import Rect

ROOT = APP_DIR
CACHE = ROOT / "F07" / "recognition" / "new_characters.json"
URL = "https://raw.githubusercontent.com/MaaAssistantArknights/MaaResource/main/resource/battle_data.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def characters(doc):
    result = {}
    for ident, row in doc["chars"].items():
        if not ident.startswith(("char_", "token_")):
            continue
        name, role = row["name"], row["profession"]
        tokens = row.get("tokens") or []
        if not isinstance(name, str) or not name or not isinstance(role, str) or not role:
            raise ValueError("干员记录不完整")
        if not isinstance(tokens, list) or not all(isinstance(t, str) for t in tokens):
            raise ValueError("召唤物列表格式错误")
        result[ident] = dict(name=name, profession=role, tokens=tokens)
    if not result:
        raise ValueError("干员列表为空")
    return result


def update_data(cache=CACHE):
    with urllib.request.urlopen(URL, timeout=12) as response:
        limit = 16 * 1024 * 1024
        raw = response.read(limit+1)
    if len(raw) > limit:
        raise ValueError("资源超过大小限制")
    fresh = characters(json.loads(raw))
    if len(fresh) < 400 or "char_002_amiya" not in fresh:
        raise ValueError("资源不完整，保留已有数据")
    old, _ = supplement(cache)
    old.update(fresh)
    save_json(cache, dict(chars=old, date=datetime.now().strftime("%Y-%m-%d %H:%M")))
    return len(fresh)


def supplement(cache):
    try:
        doc = read_json(cache)
        return characters(doc), doc["date"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, "无"


class Catalog:
    def __init__(self, root, cache=CACHE):
        self.root = Path(root)
        rows = characters(read_json(self.root / "battle_data.json"))
        extra, self.date = supplement(cache)
        self.added = len(extra.keys() - rows.keys())
        for ident in extra.keys() & rows.keys():
            rows[ident]["tokens"] = sorted(set(extra[ident]["tokens"] + rows[ident]["tokens"]))
        rows = {**extra, **rows}
        self.roles, self.owners = {}, {}
        for row in rows.values():
            name, role = row["name"], row["profession"]
            self.roles.setdefault(name, set()).add("DRONE" if role == "TOKEN" else role)
            for token in row["tokens"]:
                self.owners.setdefault(token, set()).add(name)
        tasks = read_json(self.root / "tasks/tasks.json")
        self.roi = Rect(*tasks["BattleOperName"]["roi"])
        self.move = Rect(*tasks["BattleOperRoleRange"]["rectMove"])
        self.threshold = float(tasks["BattleOperRole"]["templThreshold"])
        self.templates = {}
        for path in (self.root / "template").rglob("BattleOperRole*.png"):
            role = path.stem[len("BattleOperRole"):].upper()
            img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
            if role and img is not None:
                # The PC client can draw a 26px badge for a 29px MAA template.
                self.templates[role] = [cv2.resize(img, None, fx=s, fy=s) for s in (.85, .90, .95, 1.)]
        self.targets = set()
        self.skills = {}

    def configure(self, job, vision):
        vision.roles = self.templates
        vision.role_move, vision.role_min = self.move, self.threshold
        self.targets = {a.name for a in job.actions if a.kind == "Deploy"}
        self.skills = {o["name"]: o.get("skill") for o in job.opers if isinstance(o, dict) and o.get("name")}

    def owner(self, name, field):
        owners = self.owners.get(name, set())
        active = owners.intersection(field)
        return next(iter(active)) if len(active) == 1 else None

    def summon_key(self, name, field):
        owner = self.owner(name, field)
        if owner:
            return f"{owner}/S{self.skills.get(owner) or '?'}/{name}"

    def allowed(self, name, role, field):
        if name not in self.targets or name not in self.roles:
            return False
        if role and role not in self.roles[name]:
            return False
        if name in self.owners and not self.owner(name, field):
            return False
        return True


class NameReader:
    """PaddleOCR recognition model, fixed name ROI, greedy CTC decoding."""
    def __init__(self, root):
        import onnxruntime as ort
        folder = Path(root) / "PaddleOCR/rec"
        keys = (folder / "keys.txt").read_text(encoding="utf-8-sig").splitlines()
        self.keys = [""] + keys
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(folder/"inference.onnx"), options,
                                            providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0]
        self.height = self.input.shape[2]
        if self.session.get_outputs()[0].shape[-1] == len(self.keys)+1:
            self.keys.append(" ")
        if self.session.get_outputs()[0].shape[-1] != len(self.keys) or self.height != 48:
            raise ValueError("OCR 模型与字典版本不匹配")
        self.decode(np.zeros((32, 100, 3), np.uint8))

    def decode(self, patch):
        h, w = patch.shape[:2]
        width = min(480, max(8, round(w*self.height/h)))
        img = cv2.resize(patch[:, :, :3], (width, self.height)).astype(np.float32)
        batch = np.zeros((1,3,self.height,max(320,width)), np.float32)
        batch[0,:,:,:width] = (img/127.5 - 1).transpose(2,0,1)
        probs = self.session.run(None, {self.input.name: batch})[0][0]
        chars, scores, prev = [], [], 0
        for row in probs:
            index = int(row.argmax())
            if index and index != prev and self.keys[index].strip():
                chars.append(self.keys[index])
                scores.append(float(row[index]))
            prev = index
        return "".join(chars), min(scores, default=0.)

    def recognize(self, image, roi, viewport):
        # PC shows the name below the profession badge. Keep MAA's layout
        # as fallback, but don't let the character artwork extend the text.
        for region in (Rect(9, 200, 191, 28), roi):
            rect = viewport.hud_rect_ref(region, "left", "top").clamped(image.shape[1], image.shape[0])
            if rect.is_empty:
                continue
            patch = image[rect.y:rect.bottom,rect.x:rect.right,:3]
            name, score = self._read_line(patch)
            if name:
                return name, score
        return "", 0.

    def _read_line(self, patch):
        gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
        mask = cv2.threshold(gray, 160, 255, cv2.THRESH_BINARY)[1]
        cols = np.flatnonzero(mask.any(axis=0))
        if not len(cols) or cols[0] > 24:
            return "", 0.
        gaps = np.flatnonzero(np.diff(cols) > 12)
        if len(gaps):
            limit = cols[gaps[0]] + 5
            mask, patch = mask[:,:limit], patch[:,:limit]
        ys, xs = np.where(mask)
        if len(xs) < 18:
            return "", 0.
        x, y = max(0,xs.min()-4), max(0,ys.min()-4)
        end = np.s_[y:ys.max()+5,x:xs.max()+5]
        results = [self.decode(patch[end]), self.decode(cv2.cvtColor(mask[end], cv2.COLOR_GRAY2BGR))]
        tight = patch[ys.min():ys.max()+1, xs.min():xs.max()+1]
        for border in (2, 4):
            results.append(self.decode(cv2.copyMakeBorder(tight, border, border, border, border, cv2.BORDER_CONSTANT)))
        good = [name for name, score in results if name and score >= .85]
        if len(good) >= 2 and len(set(good)) == 1:
            return max(results, key=lambda r: r[1])
        return "", 0.
