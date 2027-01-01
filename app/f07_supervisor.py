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
import time
from dataclasses import dataclass, field
from pathlib import Path
from f07_paths import APP_DIR
from f07_owned import OwnedTools

ROOT = APP_DIR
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


def is_process_alive(pid: int) -> bool:
    """Return True if Windows PID is genuinely alive (not exited / not a 0-thread kernel stub).

    On Windows, a terminated process whose handle is still held by a parent or kernel driver
    remains visible in `tasklist` with 0 active threads, while `OpenProcess(PROCESS_TERMINATE)`
    fails with ERROR_ACCESS_DENIED and `taskkill` reports "There is no running instance".
    """
    if pid <= 0:
        return False
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.WaitForSingleObject.restype = ctypes.c_uint32
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]

        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        WAIT_OBJECT_0 = 0x00000000
        STILL_ACTIVE = 259

        h = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            err = ctypes.get_last_error()
            if err == 87:  # ERROR_INVALID_PARAMETER: PID does not exist
                return False
            # Fallback to query-only without SYNCHRONIZE
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                err2 = ctypes.get_last_error()
                return err2 != 87
            try:
                code = ctypes.c_uint32()
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return True
            finally:
                k32.CloseHandle(h)
        try:
            if k32.WaitForSingleObject(h, 0) == WAIT_OBJECT_0:
                return False
            code = ctypes.c_uint32()
            if k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != STILL_ACTIVE:
                return False
            return True
        finally:
            k32.CloseHandle(h)
    except Exception:
        return True


def list_live_processes_win32() -> dict[str, list[int]] | None:
    """Fast Win32 Toolhelp32 snapshot of genuinely alive processes (cntThreads > 0 & not exited).

    Filters out dead Windows EPROCESS ghost stubs (0 running threads) that `tasklist` still prints.
    Returns None if unavailable so callers can fall back to `tasklist.exe`.
    """
    if os.name != "nt":
        return None
    try:
        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.c_uint32),
                ("cntUsage", ctypes.c_uint32),
                ("th32ProcessID", ctypes.c_uint32),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", ctypes.c_uint32),
                ("cntThreads", ctypes.c_uint32),
                ("th32ParentProcessID", ctypes.c_uint32),
                ("pcPriClassBase", ctypes.c_int32),
                ("dwFlags", ctypes.c_uint32),
                ("szExeFile", ctypes.c_wchar * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32FirstW.restype = ctypes.c_int
        k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return None
        out: dict[str, list[int]] = {}
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                if pid > 0 and entry.cntThreads > 0:
                    name = entry.szExeFile.strip().lower()
                    if name.endswith(".exe"):
                        name = name[:-4]
                    if name in ("arknights", "afa", "ruler-app", "repl-app"):
                        if is_process_alive(pid):
                            out.setdefault(name, []).append(pid)
                    else:
                        out.setdefault(name, []).append(pid)
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
        return out
    except Exception:
        return None


def get_visible_window_pids() -> dict[int, list[int]]:
    """Return {pid: [hwnd, ...]} for all responsive visible top-level windows via Win32 EnumWindows."""
    result: dict[int, list[int]] = {}
    if os.name != "nt":
        return result
    u32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    is_hung = getattr(u32, "IsHungAppWindow", None)
    if is_hung is not None:
        is_hung.argtypes = [ctypes.c_void_p]
        is_hung.restype = ctypes.c_bool

    def _cb(hwnd, _lparam):
        if u32.IsWindowVisible(hwnd):
            if is_hung is not None and is_hung(hwnd):
                return True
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
        owners = set(self.ruler_port_pids).intersection(self.ruler_pids)
        if len(owners) != 1:
            return []
        return [pid for pid in self.ruler_pids if pid not in owners]

    @property
    def has_zombies(self) -> bool:
        return bool(self.repl_headless_pids or len(self.ruler_pids) > 1)


def inspect_health(
    procs: dict[str, list[int]] = None,
    listeners: dict[int, list[int]] = None,
    visible_windows: dict[int, list[int]] = None,
) -> HealthSnapshot:
    if procs is None:
        procs = list_live_processes_win32()
        if procs is None:
            raw_p = subprocess.check_output(
                ["tasklist.exe", "/FO", "CSV", "/NH"],
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).decode("mbcs", errors="replace")
            procs = parse_tasklist_csv(raw_p)
            for key in ("arknights", "afa", "ruler-app", "repl-app"):
                if key in procs:
                    procs[key] = [p for p in procs[key] if is_process_alive(p)]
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
        self.owned = OwnedTools()
        self.launched_pids = self.owned.pids

    @staticmethod
    def _spawn(exe_path: str, args: list[str] = None, creation_flags: int = 0, owner=None) -> int:
        p = Path(exe_path)
        if not p.is_file():
            raise FileNotFoundError(f"找不到可执行文件: {p}")
        if os.name == "nt":
            class STARTUPINFOW(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_uint32),
                    ("lpReserved", ctypes.c_wchar_p),
                    ("lpDesktop", ctypes.c_wchar_p),
                    ("lpTitle", ctypes.c_wchar_p),
                    ("dwX", ctypes.c_uint32),
                    ("dwY", ctypes.c_uint32),
                    ("dwXSize", ctypes.c_uint32),
                    ("dwYSize", ctypes.c_uint32),
                    ("dwXCountChars", ctypes.c_uint32),
                    ("dwYCountChars", ctypes.c_uint32),
                    ("dwFillAttribute", ctypes.c_uint32),
                    ("dwFlags", ctypes.c_uint32),
                    ("wShowWindow", ctypes.c_uint16),
                    ("cbReserved2", ctypes.c_uint16),
                    ("lpReserved2", ctypes.c_void_p),
                    ("hStdInput", ctypes.c_void_p),
                    ("hStdOutput", ctypes.c_void_p),
                    ("hStdError", ctypes.c_void_p),
                ]

            class PROCESS_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("hProcess", ctypes.c_void_p),
                    ("hThread", ctypes.c_void_p),
                    ("dwProcessId", ctypes.c_uint32),
                    ("dwThreadId", ctypes.c_uint32),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateProcessW.argtypes = [
                ctypes.c_wchar_p,
                ctypes.POINTER(ctypes.c_wchar),
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.POINTER(STARTUPINFOW),
                ctypes.POINTER(PROCESS_INFORMATION),
            ]
            k32.CreateProcessW.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]

            cmdline = subprocess.list2cmdline([str(p)] + list(args or []))
            cmd_buf = ctypes.create_unicode_buffer(cmdline)
            si = STARTUPINFOW()
            si.cb = ctypes.sizeof(STARTUPINFOW)
            pi = PROCESS_INFORMATION()
            ok = k32.CreateProcessW(
                str(p),
                cmd_buf,
                None,
                None,
                False,  # bInheritHandles=False so child never inherits Hub sockets/logs
                creation_flags | (0x04 if owner else 0),
                None,
                str(p.parent),
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not ok:
                err = ctypes.get_last_error()
                raise OSError(err, f"CreateProcessW failed (err={err}) for {p}")
            if owner:
                try:
                    owner.attach(pi.hProcess)
                    k32.ResumeThread.argtypes = [ctypes.c_void_p]
                    k32.ResumeThread.restype = ctypes.c_uint32
                    if k32.ResumeThread(pi.hThread) == 0xffffffff:
                        raise ctypes.WinError(ctypes.get_last_error())
                except Exception:
                    k32.TerminateProcess(ctypes.c_void_p(pi.hProcess), 1)
                    k32.CloseHandle(pi.hThread)
                    k32.CloseHandle(pi.hProcess)
                    raise
            # Release individual handles. The job itself tracks live children.
            if pi.hThread:
                k32.CloseHandle(pi.hThread)
            if pi.hProcess:
                k32.CloseHandle(pi.hProcess)
            return int(pi.dwProcessId)

        proc = subprocess.Popen([str(p)] + list(args or []), cwd=str(p.parent), close_fds=True)
        return proc.pid

    @staticmethod
    def _is_already_dead_msg(text: str) -> bool:
        low = (text or "").lower()
        return any(
            k in low
            for k in (
                "no running instance",
                "没有运行的任务实例",
                "not found",
                "找不到进程",
            )
        )

    @staticmethod
    def _kill_pid(pid: int) -> tuple[bool, str]:
        if os.name == "nt" and not is_process_alive(pid):
            return True, "already_exited"

        # 1. Fast native Win32 TerminateProcess (works immediately when elevated)
        win_err = ""
        if os.name == "nt":
            try:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
                k32.OpenProcess.restype = ctypes.c_void_p
                k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                k32.TerminateProcess.restype = ctypes.c_int
                k32.CloseHandle.argtypes = [ctypes.c_void_p]
                PROCESS_TERMINATE = 0x0001
                h = k32.OpenProcess(PROCESS_TERMINATE, False, pid)
                if h:
                    try:
                        if k32.TerminateProcess(h, 1):
                            return True, ""
                        win_err = f"TerminateProcess err={ctypes.get_last_error()}"
                    finally:
                        k32.CloseHandle(h)
                else:
                    code = ctypes.get_last_error()
                    if code == 87 or not is_process_alive(pid):
                        return True, "already_exited"
                    win_err = f"OpenProcess err={code}"
            except Exception as exc:
                win_err = str(exc)

        # 2. Fallback to taskkill /F /T
        try:
            res = subprocess.run(
                ["taskkill.exe", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0:
                return True, ""
            err_txt = (res.stderr or res.stdout or b"").decode("mbcs", errors="replace").strip()
            if ToolSupervisor._is_already_dead_msg(err_txt) or (os.name == "nt" and not is_process_alive(pid)):
                return True, "already_exited"
            return False, err_txt or win_err or f"rc={res.returncode}"
        except Exception as exc:
            return False, win_err or str(exc)

    def launch_missing(self, health: HealthSnapshot = None, include_repl: bool = False,
                       *, afa=True, ruler=True) -> list[str]:
        h = health or inspect_health()
        actions = []
        if afa and not h.afa_pids:
            try:
                pid = self._spawn(self.config["afa_exe"], owner=self.owned)
                self.launched_pids["afa"] = pid
                actions.append(f"已启动 AFA (PID {pid})")
            except Exception as exc:
                actions.append(f"启动 AFA 失败: {exc}")
        if ruler and not h.ruler_pids:
            try:
                if h.ruler_port_pids:
                    raise RuntimeError("端口 2606 正被其他程序占用")
                pid = self._spawn(self.config["ruler_exe"], owner=self.owned)
                self.launched_pids["ruler"] = pid
                actions.append(f"已启动费用尺 (PID {pid})")
            except Exception as exc:
                actions.append(f"启动费用尺失败: {exc}")
        if include_repl and not h.repl_visible_pids:
            try:
                pid = self._spawn(self.config["repl_exe"])
                self.launched_pids["repl"] = pid
                actions.append(f"已启动 F07 复刻器 (PID {pid})")
            except Exception as exc:
                actions.append(f"启动 F07 复刻器失败: {exc}")
        if not actions:
            actions.append("所需工具均已在运行")
        return actions

    def cleanup_zombies(self, health: HealthSnapshot = None, *, include_repl: bool = True) -> list[str]:
        h = health or inspect_health()
        actions = []
        for pid in h.repl_headless_pids if include_repl else []:
            ok, err = self._kill_pid(pid)
            actions.append(f"已清理幽灵复刻器 PID {pid}" if ok else f"清理 PID {pid} 失败({err})")
        if len(h.ruler_pids) > 1 and not h.duplicate_ruler_pids:
            actions.append("无法确认端口 2606 的唯一费用尺实例，已跳过清理")
        for pid in h.duplicate_ruler_pids:
            ok, err = self._kill_pid(pid)
            actions.append(f"已清理多余费用尺 PID {pid}" if ok else f"清理 PID {pid} 失败({err})")
        if not actions:
            actions.append("当前无僵尸/重复进程")
        return actions

    def restart_ruler(self, health: HealthSnapshot = None) -> list[str]:
        h = health or inspect_health()
        if not Path(self.config["ruler_exe"]).is_file():
            return [f"重启已取消，找不到费用尺程序 {self.config['ruler_exe']}"]
        actions = []
        for pid in h.ruler_pids:
            ok, err = self._kill_pid(pid)
            actions.append(f"已结束旧费用尺 PID {pid}" if ok else f"结束旧费用尺 PID {pid} 失败({err})")
            if not ok:
                return actions
        deadline = time.monotonic() + 2.0
        while any(is_process_alive(pid) for pid in h.ruler_pids):
            if time.monotonic() >= deadline:
                actions.append("旧费用尺仍在退出，已跳过启动新实例")
                return actions
            time.sleep(0.05)
        try:
            pid = self._spawn(self.config["ruler_exe"])
            self.launched_pids["ruler"] = pid
            actions.append(f"已重启单实例费用尺 (PID {pid})")
        except Exception as exc:
            actions.append(f"重启费用尺失败: {exc}")
        return actions

    def restart_repl(self, health: HealthSnapshot = None) -> list[str]:
        import time as _t
        h = health or inspect_health()
        actions = []
        # Politely close visible repl-app windows first (WM_CLOSE) to avoid Windows
        # leaving 0.1MB kernel-teardown ghost entries in Task Manager on hard TerminateProcess.
        if os.name == "nt" and h.repl_visible_pids:
            vis = get_visible_window_pids()
            u32 = ctypes.windll.user32
            WM_CLOSE = 0x0010
            for pid in h.repl_visible_pids:
                for hwnd in vis.get(pid, []):
                    u32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            deadline = _t.monotonic() + 0.7
            while _t.monotonic() < deadline and any(is_process_alive(p) for p in h.repl_visible_pids):
                _t.sleep(0.05)

        for pid in h.repl_visible_pids + h.repl_headless_pids:
            if os.name == "nt" and not is_process_alive(pid):
                actions.append(f"已优雅关闭旧复刻器 PID {pid}")
                continue
            ok, err = self._kill_pid(pid)
            actions.append(f"已结束旧复刻器 PID {pid}" if ok else f"结束旧复刻器 PID {pid} 失败({err})")
        if h.repl_visible_pids or h.repl_headless_pids:
            _t.sleep(0.3)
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
