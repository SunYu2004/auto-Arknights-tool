"""F07 v2.0 process supervisor & health inspector for Arknights + CostBarRuler + AFA + Replicator.

Zero modifications to upstream tools. Uses lightweight Win32 EnumWindows + tasklist + netstat
so polling never blocks the GUI thread.
"""
import csv
import ctypes
import io
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = ROOT / "F07" / "hub_config.json"


def default_tool_paths(root: Path = ROOT) -> dict:
    tools_root = root.parent
    return {
        "ruler_exe": str(tools_root / "CostBarRuler" / "ArknightsCostBarRuler" / "ruler-app.exe"),
        "afa_exe": str(tools_root / "AFA" / "AFA.exe"),
        "repl_exe": str(root / "F07" / "repl-app.exe"),
        "replicator_log": str(root / "F07" / "replicator.log"),
    }


def load_hub_config(path: Path = DEFAULT_CONFIG_PATH) -> dict:
    cfg = default_tool_paths()
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if v})
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def parse_tasklist_csv(text: str) -> dict[str, list[int]]:
    """Parse `tasklist /FO CSV /NH` output into {lowercase_name_no_exe: [pids]}."""
    out: dict[str, list[int]] = {}
    reader = csv.reader(io.StringIO(text))
    for row in reader:
        if len(row) < 2:
            continue
        name = row[0].strip().lower()
        if name.endswith(".exe"):
            name = name[:-4]
        try:
            pid = int(row[1].strip())
        except ValueError:
            continue
        out.setdefault(name, []).append(pid)
    return out


def parse_netstat_listeners(text: str) -> dict[int, list[int]]:
    """Parse `netstat -ano -p tcp` for LISTENING IPv4 loopback/wildcard ports -> [pids]."""
    listeners: dict[int, list[int]] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        local, _remote, state, pid_s = parts[1], parts[2], parts[3].upper(), parts[4]
        if state != "LISTENING":
            continue
        if ":" not in local:
            continue
        host, port_s = local.rsplit(":", 1)
        if host not in ("127.0.0.1", "0.0.0.0"):
            continue
        try:
            port = int(port_s)
            pid = int(pid_s)
        except ValueError:
            continue
        listeners.setdefault(port, [])
        if pid not in listeners[port]:
            listeners[port].append(pid)
    return listeners


def get_visible_window_pids() -> dict[int, list[int]]:
    """Return {pid: [hwnd, ...]} for all visible top-level windows via Win32 EnumWindows."""
    result: dict[int, list[int]] = {}
    if os.name != "nt":
        return result
    u32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lparam):
        if u32.IsWindowVisible(hwnd):
            pid = ctypes.c_uint32()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value:
                result.setdefault(pid.value, []).append(int(hwnd))
        return True

    u32.EnumWindows(WNDENUMPROC(_cb), 0)
    return result


@dataclass
class HealthSnapshot:
    arknights_pids: list[int] = field(default_factory=list)
    afa_pids: list[int] = field(default_factory=list)
    ruler_pids: list[int] = field(default_factory=list)
    ruler_port_pids: list[int] = field(default_factory=list)
    proxy_port_pids: list[int] = field(default_factory=list)
    repl_visible_pids: list[int] = field(default_factory=list)
    repl_headless_pids: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def duplicate_ruler_pids(self) -> list[int]:
        if len(self.ruler_pids) <= 1:
            return []
        owner = set(self.ruler_port_pids)
        # Extra ruler processes that do NOT hold 2606 are definitely duplicates;
        # if none hold 2606, keep the newest (highest PID) or flag all.
        extras = [p for p in self.ruler_pids if p not in owner]
        return extras if extras else self.ruler_pids[1:]

    @property
    def has_zombies(self) -> bool:
        return bool(self.repl_headless_pids or len(self.ruler_pids) > 1)


def inspect_health(
    procs: dict[str, list[int]] = None,
    listeners: dict[int, list[int]] = None,
    visible_windows: dict[int, list[int]] = None,
) -> HealthSnapshot:
    if procs is None:
        raw_p = subprocess.check_output(
            ["tasklist.exe", "/FO", "CSV", "/NH"],
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).decode("mbcs", errors="replace")
        procs = parse_tasklist_csv(raw_p)
    if listeners is None:
        raw_n = subprocess.check_output(
            ["netstat.exe", "-ano", "-p", "tcp"],
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).decode("ascii", errors="replace")
        listeners = parse_netstat_listeners(raw_n)
    if visible_windows is None:
        visible_windows = get_visible_window_pids()

    ark = procs.get("arknights", [])
    afa = procs.get("afa", [])
    ruler = procs.get("ruler-app", [])
    repl_all = procs.get("repl-app", [])
    repl_vis = [p for p in repl_all if p in visible_windows]
    repl_head = [p for p in repl_all if p not in visible_windows]

    snap = HealthSnapshot(
        arknights_pids=ark,
        afa_pids=afa,
        ruler_pids=ruler,
        ruler_port_pids=listeners.get(2606, []),
        proxy_port_pids=listeners.get(2607, []),
        repl_visible_pids=repl_vis,
        repl_headless_pids=repl_head,
    )

    if len(ruler) > 1:
        snap.warnings.append(f"检测到 {len(ruler)} 个费用尺进程 {ruler}（端口2606归属 {snap.ruler_port_pids}），建议清理或重启费用尺")
    elif ruler and not snap.ruler_port_pids:
        snap.warnings.append("费用尺进程存在但 2606 端口未监听")
    if repl_head:
        snap.warnings.append(f"检测到无窗口幽灵复刻器 PID {repl_head}，可点击清理")
    if not ark:
        snap.warnings.append("未检测到明日方舟客户端")
    if not afa:
        snap.warnings.append("未检测到 AFA")
    return snap


class ToolSupervisor:
    """Manages launching missing tools, minimizing CostBarRuler, and cleaning confirmed zombies."""

    def __init__(self, config: dict = None):
        self.config = config if config is not None else load_hub_config()
        self.launched_pids: dict[str, int] = {}

    @staticmethod
    def _spawn(exe_path: str) -> int:
        p = Path(exe_path)
        if not p.is_file():
            raise FileNotFoundError(f"找不到可执行文件: {p}")
        proc = subprocess.Popen([str(p)], cwd=str(p.parent))
        return proc.pid

    @staticmethod
    def _kill_pid(pid: int) -> bool:
        try:
            res = subprocess.run(
                ["taskkill.exe", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return res.returncode == 0
        except Exception:
            return False

    def launch_missing(self, health: HealthSnapshot = None) -> list[str]:
        h = health or inspect_health()
        actions = []
        if not h.afa_pids:
            try:
                pid = self._spawn(self.config["afa_exe"])
                self.launched_pids["afa"] = pid
                actions.append(f"已启动 AFA (PID {pid})")
            except Exception as exc:
                actions.append(f"启动 AFA 失败: {exc}")
        if not h.ruler_pids:
            try:
                pid = self._spawn(self.config["ruler_exe"])
                self.launched_pids["ruler"] = pid
                actions.append(f"已启动费用尺 (PID {pid})")
            except Exception as exc:
                actions.append(f"启动费用尺失败: {exc}")
        if not h.repl_visible_pids:
            try:
                pid = self._spawn(self.config["repl_exe"])
                self.launched_pids["repl"] = pid
                actions.append(f"已启动 F07 复刻器 (PID {pid})")
            except Exception as exc:
                actions.append(f"启动 F07 复刻器失败: {exc}")
        if not actions:
            actions.append("所需工具均已在运行")
        return actions

    def cleanup_zombies(self, health: HealthSnapshot = None) -> list[str]:
        h = health or inspect_health()
        actions = []
        for pid in h.repl_headless_pids:
            ok = self._kill_pid(pid)
            actions.append(f"{'已清理' if ok else '清理失败'}无窗复刻器 PID {pid}")
        for pid in h.duplicate_ruler_pids:
            ok = self._kill_pid(pid)
            actions.append(f"{'已清理' if ok else '清理失败'}多余费用尺 PID {pid}")
        if not actions:
            actions.append("当前无僵尸/重复进程")
        return actions

    def restart_ruler(self, health: HealthSnapshot = None) -> list[str]:
        h = health or inspect_health()
        actions = []
        for pid in h.ruler_pids:
            ok = self._kill_pid(pid)
            actions.append(f"{'已结束' if ok else '结束失败'}旧费用尺 PID {pid}")
        try:
            pid = self._spawn(self.config["ruler_exe"])
            self.launched_pids["ruler"] = pid
            actions.append(f"已重启单实例费用尺 (PID {pid})")
        except Exception as exc:
            actions.append(f"重启费用尺失败: {exc}")
        return actions

    def restart_repl(self, health: HealthSnapshot = None) -> list[str]:
        h = health or inspect_health()
        actions = []
        for pid in h.repl_visible_pids + h.repl_headless_pids:
            ok = self._kill_pid(pid)
            actions.append(f"{'已结束' if ok else '结束失败'}旧复刻器 PID {pid}")
        try:
            pid = self._spawn(self.config["repl_exe"])
            self.launched_pids["repl"] = pid
            actions.append(f"已重启 F07 复刻器 (PID {pid})")
        except Exception as exc:
            actions.append(f"重启 F07 复刻器失败: {exc}")
        return actions

    def minimize_ruler(self, health: HealthSnapshot = None) -> int:
        if os.name != "nt":
            return 0
        h = health or inspect_health()
        if not h.ruler_pids:
            return 0
        vis = get_visible_window_pids()
        u32 = ctypes.windll.user32
        SW_MINIMIZE = 6
        count = 0
        for pid in h.ruler_pids:
            for hwnd in vis.get(pid, []):
                u32.ShowWindow(hwnd, SW_MINIMIZE)
                count += 1
        return count
