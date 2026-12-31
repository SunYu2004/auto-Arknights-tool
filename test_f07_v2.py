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

    def test_ruler_restart_keeps_outbound_frame_id_monotonic(self):
        bridge = f07.Bridge(handoff_frame=0)
        dt = 18_000_000
        t = 20_000_000_000
        # Session 1 reaches raw fid 55005
        for fid in range(55000, 55006):
            t += dt
            out_txt, rec = bridge.process_message(json.dumps(make_snap(fid, t, 100, "1x_running", True)), t)
            obj = json.loads(out_txt)
            self.assertEqual(obj["frameId"], fid)

        # Ruler restarts -> raw fid resets to 1, 2, 3!
        prev_out_fid = 55005
        for raw_fid in (1, 2, 3):
            t += dt
            out_txt, rec = bridge.process_message(json.dumps(make_snap(raw_fid, t, 0, "not_in_battle", False)), t)
            obj = json.loads(out_txt)
            self.assertGreater(obj["frameId"], prev_out_fid, "Outbound frameId must stay strictly monotonic after ruler restart")
            prev_out_fid = obj["frameId"]
            self.assertEqual(rec["raw_fid"], raw_fid)
            self.assertEqual(rec["fid"], prev_out_fid)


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

    def test_win32_liveness_and_handle_free_spawn(self):
        import os
        import time
        self.assertTrue(f07_supervisor.is_process_alive(os.getpid()))
        self.assertFalse(f07_supervisor.is_process_alive(99999999))
        self.assertTrue(
            f07_supervisor.ToolSupervisor._is_already_dead_msg(
                "ERROR: The process with PID 31716 could not be terminated.\nReason: There is no running instance of the task."
            )
        )
        if os.name == "nt":
            procs = f07_supervisor.list_live_processes_win32()
            self.assertIsInstance(procs, dict)
            all_pids = {p for pids in procs.values() for p in pids}
            self.assertIn(os.getpid(), all_pids)
            # Spawn a short-lived python child with zero leaked handle; after exit it must not remain alive
            CREATE_NO_WINDOW = 0x08000000
            child_pid = f07_supervisor.ToolSupervisor._spawn(
                sys.executable,
                args=["-c", "import time; time.sleep(0.15)"],
                creation_flags=CREATE_NO_WINDOW,
            )
            self.assertGreater(child_pid, 0)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and f07_supervisor.is_process_alive(child_pid):
                time.sleep(0.05)
            self.assertFalse(f07_supervisor.is_process_alive(child_pid))
            ok, reason = f07_supervisor.ToolSupervisor._kill_pid(child_pid)
            self.assertTrue(ok)
            self.assertEqual(reason, "already_exited")

    def test_smart_watchdog_no_false_rst_on_stepping_and_catches_poll_wedge(self):
        import asyncio
        import tempfile

        async def run_wd():
            state_box = {"state": "1x_paused", "fid": 100, "frame": 84}

            async def mock_up(reader, writer):
                ws = await f07.ws_accept(reader, writer)
                try:
                    while True:
                        state_box["fid"] += 1
                        s = make_snap(
                            state_box["fid"],
                            f07.time.perf_counter_ns(),
                            state_box["frame"],
                            state_box["state"],
                            True,
                        )
                        await ws.send_text(json.dumps(s))
                        await asyncio.sleep(0.02)
                except (f07.WSClosed, asyncio.CancelledError, ConnectionError):
                    pass
                finally:
                    await ws.close()

            up_srv = await asyncio.start_server(mock_up, "127.0.0.1", 0)
            up_port = up_srv.sockets[0].getsockname()[1]

            with tempfile.TemporaryDirectory() as tmpdir:
                proxy = f07.ProxyServer(
                    listen_host="127.0.0.1",
                    listen_port=0,
                    upstream_host="127.0.0.1",
                    upstream_port=up_port,
                    handoff_frame=0,
                    log_dir=tmpdir,
                    smart_watchdog=True,
                )
                await proxy.start()
                px_port = proxy.server.sockets[0].getsockname()[1]
                await asyncio.sleep(0.06)

                # 1. Idle stepping client (1x_paused, waiters==0, never sends Pong) -> MUST NOT RST!
                r1, w1 = await asyncio.open_connection("127.0.0.1", px_port)
                w1.write(
                    b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
                    b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    b"Sec-WebSocket-Version: 13\r\n\r\n"
                )
                await w1.drain()
                await r1.readuntil(b"\r\n\r\n")
                # Drain incoming frames without sending Pong or getSnapshot for 0.7s
                t_end = f07.time.monotonic() + 0.7
                while f07.time.monotonic() < t_end:
                    try:
                        await asyncio.wait_for(r1.read(4096), timeout=0.05)
                    except asyncio.TimeoutError:
                        pass
                self.assertEqual(proxy.rst_recoveries, 0, "Idle/stepping client with waiters==0 must never be falsely RST")

                # 2. Now simulate Winsock read-wedge: switch to 1x_running, send getSnapshot every 25ms, NEVER answer Ping!
                state_box["state"] = "1x_running"
                poll_raw = f07.encode_ws_frame(0x1, b'{"type":"getSnapshot"}', mask_client=True)
                rst_seen = False
                t_end2 = f07.time.monotonic() + 1.4
                while f07.time.monotonic() < t_end2:
                    try:
                        w1.write(poll_raw)
                        await w1.drain()
                        # Drain bytes so TCP buffer doesn't hit Guard A; we specifically test Guard B (poll_no_pong)
                        try:
                            data = await asyncio.wait_for(r1.read(8192), timeout=0.025)
                            if not data:
                                rst_seen = True
                                break
                        except asyncio.TimeoutError:
                            pass
                    except (ConnectionError, OSError):
                        rst_seen = True
                        break
                    if proxy.rst_recoveries >= 1:
                        rst_seen = True
                        break
                w1.close()
                await proxy.stop()
                up_srv.close()
                await up_srv.wait_closed()

                self.assertTrue(rst_seen and proxy.rst_recoveries >= 1, "Smart watchdog must RST client polling without Pong")
                log_file = next(Path(tmpdir).glob("proxy-*.jsonl"))
                events = [json.loads(l) for l in log_file.read_text(encoding="utf-8").splitlines() if '"event"' in l]
                self.assertTrue(any(e.get("event") == "watchdog_rst" and e.get("reason") == "poll_no_pong" for e in events))

        asyncio.run(run_wd())


if __name__ == "__main__":
    unittest.main()
