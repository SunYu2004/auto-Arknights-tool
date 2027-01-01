"""First-run resources, separate from the user's installed MAA and job data."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import io
from pathlib import Path
from queue import Queue, Empty
from tempfile import TemporaryDirectory
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox
from urllib.request import urlopen
from zipfile import ZipFile

from f07_hashes import SHA256
from f07_paths import APP_DIR
from f07_tile import resolve_maa_resource_dir
from f07_report import save_json

BASE = "https://raw.githubusercontent.com/MaaAssistantArknights/MaaAssistantArknights/v6.20.1/resource/"
REV = "d8febfc9b81f95914dba2d4092f9bef79cae7456"
MAPS = "https://codeload.github.com/MaaAssistantArknights/MaaResource/zip/" + REV


def fetch(key):
    with urlopen(MAPS if key == "maa.zip" else BASE + key, timeout=60) as response:
        return response.read(32 * 1024 * 1024)


def install(parent, notify, download=fetch):
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent) as folder:
        root = Path(folder) / "resource"
        def save(name):
            data = download(name)
            if hashlib.sha256(data).hexdigest() != SHA256[name]:
                raise ValueError(f"文件校验失败 {name}，请改用本机 MAA 目录")
            if name != "maa.zip":
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                return
            prefix = f"MaaResource-{REV}/resource/"
            tiles = root / "Arknights-Tile-Pos"
            tiles.mkdir(parents=True)
            with ZipFile(io.BytesIO(data)) as archive:
                (root / "battle_data.json").write_bytes(archive.read(prefix+"battle_data.json"))
                for member in archive.namelist():
                    if member.startswith(prefix+"Arknights-Tile-Pos/") and member.endswith(".json"):
                        (tiles / Path(member).name).write_bytes(archive.read(member))
        with ThreadPoolExecutor(4) as pool:
            for i, task in enumerate(as_completed([pool.submit(save, name) for name in SHA256]), 1):
                task.result()
                notify(f"正在准备地图和识别资源 …  {i} / {len(SHA256)}")
        validate(root)
        dest = parent / "resource"
        if dest.exists():
            raise FileExistsError("已有不完整的资源目录，请先将 F07/maa/resource 改名再重试")
        root.rename(dest)
        return dest


def validate(root):
    from f07_vision import DeploymentVision
    from f07_recognition import Catalog, NameReader
    from f07_tile import LevelPack
    if not Catalog(root).templates or DeploymentVision(root).begin_bgr is None:
        raise ValueError("缺少职业或开局模板")
    LevelPack(root/"Arknights-Tile-Pos").load_level("main_06-02")
    NameReader(root)


def setup(prefs, prefs_file):
    try:
        resolve_maa_resource_dir(prefs.get("maa_dir", ""))
        return True
    except FileNotFoundError:
        pass
    win = tk.Tk()
    win.withdraw()
    try:
        while True:
            answer = messagebox.askyesnocancel("F07 · 首次配置",
                "需要地图和识别资源。只需配置一次。\n\n是    从 MAA 官方 GitHub 下载约 26 MB\n否    选择已有 MAA 目录（可离线）\n取消    退出", parent=win)
            if answer is None:
                return False
            try:
                if not answer:
                    folder = filedialog.askdirectory(parent=win, title="选择 MAA 或 resource 目录")
                    if not folder:
                        continue
                    root = Path(folder)
                    if (root/"resource").is_dir():
                        root /= "resource"
                    validate(root)
                    prefs["maa_dir"] = str(root)
                else:
                    progress = tk.Toplevel(win)
                    progress.title("F07 · 安装资源")
                    progress.protocol("WM_DELETE_WINDOW", lambda: None)
                    label = tk.Label(progress, text="正在连接 MAA 官方 GitHub …", width=48, pady=24)
                    label.pack()
                    events = Queue()
                    def worker():
                        try:
                            install(APP_DIR/"F07/maa", events.put)
                            events.put(None)
                        except Exception as exc:
                            events.put(exc)
                    Thread(target=worker, daemon=True).start()
                    outcome = []
                    def tick():
                        try:
                            item = events.get_nowait()
                            if not isinstance(item, str):
                                outcome.append(item)
                                progress.destroy()
                                return
                            label.config(text=item)
                        except Empty:
                            pass
                        progress.after(80, tick)
                    tick()
                    win.wait_window(progress)
                    if outcome[0]:
                        raise outcome[0]
                    prefs["maa_dir"] = ""
                save_json(prefs_file, prefs)
                return True
            except Exception as exc:
                messagebox.showerror("配置未完成", f"{exc}\n可重试或改选已有 MAA 目录。", parent=win)
    finally:
        win.destroy()
