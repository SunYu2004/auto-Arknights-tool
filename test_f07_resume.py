"""Offline unit tests for F07 v1.1 auto-resume companion."""
import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import f07_resume


class FakeWin:
    def __init__(self, elevated=True, foreground=True, held=False, on_tap=None):
        self.elevated = elevated
        self.foreground = foreground
        self.held = held
        self.on_tap = on_tap
        self.taps = []

    def is_elevated(self):
        return self.elevated

    def is_arknights_foreground(self):
        return self.foreground

    def user_keys_held(self):
        return self.held

    def tap_vk(self, vk, hold_sec=0.05):
        self.taps.append(vk)
        if self.on_tap:
            self.on_tap(vk)


class TestF07Resume(unittest.TestCase):
    def test_parse_afa_settings(self):
        with tempfile.TemporaryDirectory() as td:
            ini = Path(td) / "Settings.ini"
            ini.write_text("[Hotkeys]\nPressPause=F\nReleasePause=Space\n", encoding="utf-8")
            vk, name = f07_resume.parse_afa_release_pause_vk(ini)
            self.assertEqual(vk, 0x20)
            self.assertEqual(name, "Space")

            ini.write_text("ReleasePause=G\n", encoding="utf-8")
            vk2, name2 = f07_resume.parse_afa_release_pause_vk(ini)
            self.assertEqual(vk2, ord("G"))
            self.assertEqual(name2, "G")

    def test_watcher_ignores_old_lines_and_handles_truncation(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "replicator.log"
            log.write_text(
                "[INFO] 全部动作已确认（最后目标帧 4983），不再发送任何输入\n",
                encoding="utf-8",
            )
            w = f07_resume.ReplicatorDoneWatcher(log)
            # Old line before watcher creation must NOT trigger
            self.assertIsNone(w.poll())

            # Append new completion line
            with log.open("a", encoding="utf-8") as f:
                f.write("[INFO] 全部动作已确认（最后目标帧 7158），不再发送任何输入\n")
            self.assertEqual(w.poll(), 7158)
            self.assertIsNone(w.poll())

            # Simulate repl-app restart truncating log
            log.write_text("[INFO] started\n", encoding="utf-8")
            self.assertIsNone(w.poll())
            with log.open("a", encoding="utf-8") as f:
                f.write("[INFO] 全部动作已确认（最后目标帧 4983），不再发送任何输入\n")
            self.assertEqual(w.poll(), 4983)

    def test_auto_resumer_closed_loop_success(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                log = Path(td) / "replicator.log"
                state_ref = {"state": "1x_paused", "sent_frame": 7158, "rx_ns": time.perf_counter_ns()}

                def flip_running(_vk):
                    state_ref["state"] = "1x_running"

                win = FakeWin(on_tap=flip_running)
                resumer = f07_resume.AutoResumer(
                    log, win=win, vk=0x20, key_name="Space", settle_sec=0.01, confirm_sec=0.2
                )
                code = await resumer.handle_done(7158, state_ref)
                self.assertEqual(code, "resumed")
                self.assertEqual(win.taps, [0x20])
                self.assertEqual(resumer.resumes_confirmed, 1)

        asyncio.run(run())

    def test_auto_resumer_safety_guards(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                log = Path(td) / "replicator.log"
                now_ns = time.perf_counter_ns()

                # 1. Already running -> no tap
                win1 = FakeWin()
                r1 = f07_resume.AutoResumer(log, win=win1, vk=0x20, settle_sec=0.01, confirm_sec=0.1)
                self.assertEqual(
                    await r1.handle_done(7158, {"state": "1x_running", "sent_frame": 7158, "rx_ns": now_ns}),
                    "already_running",
                )
                self.assertEqual(win1.taps, [])

                # 2. Not foreground -> no tap
                win2 = FakeWin(foreground=False)
                r2 = f07_resume.AutoResumer(log, win=win2, vk=0x20, settle_sec=0.01, confirm_sec=0.1)
                self.assertEqual(
                    await r2.handle_done(7158, {"state": "1x_paused", "sent_frame": 7158, "rx_ns": now_ns}),
                    "not_foreground",
                )
                self.assertEqual(win2.taps, [])

                # 3. Not elevated -> no tap
                win3 = FakeWin(elevated=False)
                r3 = f07_resume.AutoResumer(log, win=win3, vk=0x20, settle_sec=0.01, confirm_sec=0.1)
                self.assertEqual(
                    await r3.handle_done(7158, {"state": "1x_paused", "sent_frame": 7158, "rx_ns": now_ns}),
                    "not_elevated",
                )
                self.assertEqual(win3.taps, [])

                # 4. Frame mismatch -> no tap
                win4 = FakeWin()
                r4 = f07_resume.AutoResumer(log, win=win4, vk=0x20, settle_sec=0.01, confirm_sec=0.1)
                self.assertEqual(
                    await r4.handle_done(7158, {"state": "1x_paused", "sent_frame": 315, "rx_ns": now_ns}),
                    "frame_mismatch",
                )
                self.assertEqual(win4.taps, [])

                # 5. Still paused after taps -> capped at max_attempts=2, never spams
                win5 = FakeWin()
                r5 = f07_resume.AutoResumer(
                    log, win=win5, vk=0x20, settle_sec=0.01, confirm_sec=0.08, max_attempts=2
                )
                self.assertEqual(
                    await r5.handle_done(7158, {"state": "1x_paused", "sent_frame": 7158, "rx_ns": time.perf_counter_ns()}),
                    "unconfirmed",
                )
                self.assertEqual(len(win5.taps), 2)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
