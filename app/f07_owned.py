"""Only children created by this session belong to its Windows job."""
import asyncio
import ctypes as c
import time

import f07


class _Limits(c.Structure):
    _fields_ = [
        ("per_process", c.c_int64), ("per_job", c.c_int64), ("flags", c.c_uint32),
        ("min_ws", c.c_size_t), ("max_ws", c.c_size_t), ("active", c.c_uint32),
        ("affinity", c.c_size_t), ("priority", c.c_uint32), ("schedule", c.c_uint32),
        ("io", c.c_uint64 * 6), ("memory", c.c_size_t * 4),
    ]


class OwnedTools:
    def __init__(self):
        self.job = None
        self.pids = {}

    def _create(self):
        k = self.k = c.WinDLL("kernel32", use_last_error=True)
        h = c.c_void_p
        k.CreateJobObjectW.restype = h
        k.SetInformationJobObject.argtypes = [h, c.c_int, h, c.c_uint32]
        k.AssignProcessToJobObject.argtypes = [h,h]
        k.OpenProcess.restype = h
        k.IsProcessInJob.argtypes = [h,h,c.POINTER(c.c_int)]
        k.CloseHandle.argtypes = [h]
        job = k.CreateJobObjectW(None, None)
        if not job:
            raise c.WinError(c.get_last_error())
        # Kill on last handle close. Child processes launched by AFA (including
        # the game) are explicitly excluded from this job.
        limits = _Limits(flags=0x2000 | 0x1000)
        if not k.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)):
            err = c.get_last_error()
            k.CloseHandle(job)
            raise c.WinError(err)
        self.job = job

    def attach(self, process):
        if self.job is None:
            self._create()
        if not self.k.AssignProcessToJobObject(self.job, process):
            raise c.WinError(c.get_last_error())

    def owns(self, pid):
        if not self.job or not pid:
            return False
        proc = self.k.OpenProcess(0x1000, False, pid)
        if not proc:
            return False
        try:
            member = c.c_int()
            return bool(self.k.IsProcessInJob(proc, self.job, c.byref(member)) and member.value)
        finally:
            self.k.CloseHandle(proc)

    def _ask_afa(self, pid):
        u = c.WinDLL("user32", use_last_error=True)
        @c.WINFUNCTYPE(c.c_int, c.c_void_p, c.c_ssize_t)
        def check(hwnd, _):
            owner = c.c_uint32()
            win = c.c_void_p(hwnd)
            u.GetWindowThreadProcessId(win, c.byref(owner))
            if owner.value == pid:
                name = c.create_unicode_buffer(256)
                u.GetClassNameW(win, name, len(name))
                if name.value == "AutoHotkey" and self.owns(pid):
                    u.PostMessageW(win, 0x10, 0, 0)
            return True
        u.EnumWindows(check, 0)

    async def _ask_ruler(self, pid):
        ws = await f07.ws_connect("127.0.0.1", 2606, "/", timeout=0.6)
        try:
            from f07_supervisor import inspect_health
            if inspect_health().ruler_port_pids == [pid] and self.owns(pid):
                await ws.send_text('{"type":"exit"}')
        finally:
            await ws.close()

    def close(self):
        if not self.job:
            return
        try:
            for name, pid in list(self.pids.items()):
                if not self.owns(pid):
                    continue
                try:
                    if name == "afa":
                        self._ask_afa(pid)
                    elif name == "ruler":
                        asyncio.run(asyncio.wait_for(self._ask_ruler(pid), 1.5))
                except Exception:
                    pass  # Job close below still covers this session's children.
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and any(self.owns(p) for p in self.pids.values()):
                time.sleep(0.05)
        finally:
            self.k.CloseHandle(self.job)
            self.job = None
            self.pids.clear()
