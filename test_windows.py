"""Offline Windows smoke test. Capture only a synthetic window owned by this test."""
import ctypes
from ctypes import wintypes as wt
import os
import time
import tkinter as tk
from unittest.mock import patch

import observer
import capture
import numpy as np


def smoke():
    u = ctypes.windll.user32
    u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.title("AFO synthetic capture test")
    root.configure(bg="#2266aa")
    # DWM can clip regions that don't intersect a display.
    root.geometry(f"1920x1080+{root.winfo_screenwidth()-4}+{root.winfo_screenheight()-4}")
    root.deiconify()
    root.lower()
    root.update()
    u.GetAncestor.restype = wt.HWND
    hwnd = u.GetAncestor(wt.HWND(root.winfo_id()), 2)
    pid = wt.DWORD()
    u.GetWindowThreadProcessId(wt.HWND(hwnd), ctypes.byref(pid))
    if not hwnd or pid.value != os.getpid():
        raise RuntimeError("Test window is not owned by this process")
    u.SetWindowPos(wt.HWND(hwnd),wt.HWND(1),-1660,root.winfo_screenheight()-160,1920,1080,0x10)
    root.update()
    c = capture.Camera()
    print("client", root.winfo_width(), root.winfo_height(), flush=True)
    try:
        with patch.object(capture, "game", return_value=(hwnd,(0,0,1920,1080))):
            c.start()
        deadline = time.monotonic()+5
        while time.monotonic() < deadline and not c.error:
            root.update()
            if c.preview is not None and np.max(abs(c.preview[50,250].astype(int)-[170,102,34])) < 5:
                break
            root.configure(bg="#2266aa" if int(time.monotonic()*10) % 2 else "#2266ab")
            time.sleep(.015)
        assert not c.error, c.error
        assert c.preview is not None, "no synthetic WGC frame"
        color = c.preview[50,250].astype(int)
        print("Preview:", c.preview.shape, "BGR:",color, "frames:",c.count,
              "min/max",int(c.preview.min()),int(c.preview.max()),flush=True)
        assert np.max(abs(color-[170,102,34])) < 5
    finally:
        c.stop()
        root.destroy()

    # Exercise the real Tk dashboard with fake camera and no network.
    make_tk = tk.Tk
    def make_hidden():
        ui = make_tk()
        ui.withdraw()
        def quit_test():
            for job in ui.tk.call('after','info'):
                ui.after_cancel(job)
            ui.destroy()
        ui.after(500,quit_test)
        return ui
    def offline_start(self):
        self.last = observer.PERF()
        self.preview = c.preview
    with patch.object(tk,"Tk",make_hidden), patch.object(capture.Camera,"start",offline_start), \
            patch.object(observer.Monitor,"start",lambda self: None):
        observer.gui()
        with patch.object(capture.Camera, "start", side_effect=AssertionError("stream-only opened WGC")):
            observer.gui(stream_only=True)
    print("Tk preview OK")


if __name__ == "__main__":
    smoke()
