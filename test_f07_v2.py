"""Tests for F07 v2.0 universal auto-jump/auto-cap, post-cap deploy survival, supervisor, and HUD telemetry."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import f07
import f07_hub
import f07_supervisor
from test_f07 import ARCHIVE_CAP, ARCHIVE_F05, make_snap


class TestF07V2Universal(unittest.TestCase):
    def test_universal_auto_mode_on_114631_no_hardcoded_handoff(self):
        bridge = f07.Bridge(handoff_frame=0)
        first_est = None
        at_42544 = None
        at_44307 = None
        with ARCHIVE_CAP.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if row.get("kind") != "live":
                    continue
                s = row["snapshot"]
                out, est, _ = bridge.process_snapshot(s, row["rx_ns"])
                fid = s["frameId"]
                if est and first_est is None:
                    first_est = (fid, s["totalElapsedFrames"], out["totalElapsedFrames"])
                if fid == 42544:
                    at_42544 = out
                if fid == 44307:
                    at_44307 = out
        self.assertEqual(first_est, (42544, 3979, 3961))
        self.assertEqual(bridge.clock.anchor_mode, "auto_jump")
        self.assertEqual(at_42544["totalElapsedFrames"], 3961)
        self.assertEqual(at_44307["totalElapsedFrames"], 4923)
        self.assertEqual(at_44307["currentFrame"], 3)
        self.assertEqual(bridge.clock.fault, "")

    def test_universal_auto_mode_on_232807_different_cap_frame(self):
        # 232807 caps at F4111 (4111->4129) AND has an earlier small blip (443->448, +5)
        bridge = f07.Bridge(handoff_frame=0)
        first_est = None
        max_sent = 0
        with ARCHIVE_F05.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if row.get("kind") != "live":
                    continue
                s = row["snapshot"]
                out, est, _ = bridge.process_snapshot(s, row["rx_ns"])
                if est and first_est is None:
                    first_est = (s["frameId"], s["totalElapsedFrames"], out["totalElapsedFrames"], bridge.clock.anchor_mode)
                if est:
                    max_sent = max(max_sent, out["totalElapsedFrames"])
        self.assertIsNotNone(first_est)
        self.assertEqual(first_est[0], 42561, "Must ignore F443->448 blip and trigger on F4111->4129 cap jump")
        self.assertEqual(first_est[1], 4129)
        self.assertLess(first_est[2], 4115)
        self.assertEqual(first_est[3], "auto_jump")
        self.assertFalse(bridge.clock.anchored, "Should cleanly auto-reset after prolonged not_in_battle at end")
        self.assertGreater(max_sent, 4150)
        self.assertEqual(bridge.clock.fault, "")

    def test_deploy_after_99_cost_cap_keeps_anchor(self):
        bridge = f07.Bridge(handoff_frame=0)
        dt = 18_000_000
        t = 10_000_000_000
        fid = 100
        for i in range(100):
            t += dt; fid += 1
            f_val = 2500 + int((i * dt) * 30 / 1_000_000_000)
            bridge.process_snapshot(make_snap(fid, t, f_val, "1x_running", True), t)
        # Trigger cap jump (+19 in 18ms)
        t += dt; fid += 1
        out, est, _ = bridge.process_snapshot(make_snap(fid, t, 2580, "1x_running", True), t)
        self.assertTrue(est)
        self.assertEqual(bridge.clock.anchor_mode, "auto_jump")
        frame_before_deploy = out["totalElapsedFrames"]

        # Pause, then deploy an operator (deploying_operator -> adjusting_operator_facing -> brief not_in_battle -> 1x_paused)
        for st in (
            "1x_paused", "1x_paused", "0.2x_paused",
            "deploying_operator", "deploying_operator", "deploying_operator",
            "adjusting_operator_facing", "adjusting_operator_facing",
            "not_in_battle", "not_in_battle",
            "1x_paused", "1x_paused",
        ):
            t += dt; fid += 1
            out, est, _ = bridge.process_snapshot(make_snap(fid, t, 2580, st, False), t)

        self.assertTrue(bridge.clock.anchored, "Anchor must survive post-cap deploy sequence")
        self.assertTrue(est)
        self.assertTrue(out["isRunning"])
        self.assertGreaterEqual(out["totalElapsedFrames"], frame_before_deploy)

        # Resume running -> continues smoothly
        for _ in range(30):
            t += dt; fid += 1
            out, est, _ = bridge.process_snapshot(make_snap(fid, t, 2580, "1x_running", False), t)
        self.assertTrue(est)
        self.assertGreater(out["totalElapsedFrames"], frame_before_deploy + 10)


class TestF07SupervisorAndHud(unittest.TestCase):
    def test_parse_tasklist_and_netstat_and_zombies(self):
        tl = (
            '"Arknights.exe","8264","Console","1","1,000,000 K"\n'
            '"AFA.exe","9348","Console","1","10,000 K"\n'
            '"ruler-app.exe","30404","Console","1","50,000 K"\n'
            '"ruler-app.exe","30960","Console","1","50,000 K"\n'
            '"repl-app.exe","28944","Console","1","40,000 K"\n'
            '"repl-app.exe","8280","Console","1","40,000 K"\n'
        )
        ns = (
            "  TCP    127.0.0.1:2606         0.0.0.0:0              LISTENING       30404\n"
            "  TCP    127.0.0.1:2607         0.0.0.0:0              LISTENING       14836\n"
        )
        procs = f07_supervisor.parse_tasklist_csv(tl)
        listeners = f07_supervisor.parse_netstat_listeners(ns)
        visible = {8264: [1], 30960: [2], 8280: [3]}  # 28944 has NO visible window

        h = f07_supervisor.inspect_health(procs=procs, listeners=listeners, visible_windows=visible)
        self.assertEqual(h.arknights_pids, [8264])
        self.assertEqual(h.afa_pids, [9348])
        self.assertEqual(h.ruler_pids, [30404, 30960])
        self.assertEqual(h.duplicate_ruler_pids, [30960])
        self.assertEqual(h.repl_visible_pids, [8280])
        self.assertEqual(h.repl_headless_pids, [28944])
        self.assertTrue(h.has_zombies)
        self.assertTrue(any("2 个费用尺" in w for w in h.warnings))
        self.assertTrue(any("无窗口幽灵复刻器" in w for w in h.warnings))

    def test_format_timecode_and_status_snapshot(self):
        self.assertEqual(f07_hub.format_timecode(None), "--:--:--")
        self.assertEqual(f07_hub.format_timecode(0), "00:00:00")
        self.assertEqual(f07_hub.format_timecode(4983), "02:46:03")
        srv = f07.ProxyServer(handoff_frame=0)
        snap = srv.status_snapshot()
        self.assertFalse(snap["upstream_connected"])
        self.assertEqual(snap["client_count"], 0)
        self.assertEqual(snap["rst_recoveries"], 0)


if __name__ == "__main__":
    unittest.main()
