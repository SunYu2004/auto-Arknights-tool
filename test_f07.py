"""Offline & loopback WebSocket tests for F07 frame-continuation proxy."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor"))

import websocket
import f07

ARCHIVE_CAP = ROOT / "experiments/F01-F02-20261230-114631-946967/raw_snapshots.jsonl"
ARCHIVE_F05 = ROOT / "experiments/F01-F02-20261230-232807-373924/raw_snapshots.jsonl"


def make_snap(fid, cap_ns, frame, state="1x_running", running=True, cf=None, blocked=False):
    if cf is None and running:
        cf = frame % 30
    return {
        "apiVersion": 2,
        "appVersion": "v2.3.2",
        "isRunning": running,
        "currentFrame": cf if running else None,
        "totalFramesInCycle": 30 if running else 0,
        "totalElapsedFrames": frame,
        "frameId": fid,
        "battleState": state,
        "captureTimestampNs": cap_ns,
        "cursorBlocked": blocked,
        "displayFrame": str(cf) if running else "--",
        "displayTotal": "/29",
        "time": "00:00:00",
    }


class TestF07Clock(unittest.TestCase):
    def test_real_114631_cap_replay(self):
        bridge = f07.Bridge(handoff_frame=3900)
        pre_est = 0
        reached_4923 = None
        at_42544 = None
        at_42566 = None
        at_44307 = None
        with ARCHIVE_CAP.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if row.get("kind") != "live":
                    continue
                s = row["snapshot"]
                out, est, is_new = bridge.process_snapshot(s, row["rx_ns"])
                fid = s["frameId"]
                if s["totalElapsedFrames"] < 3900 and est:
                    pre_est += 1
                if fid == 42544:
                    at_42544 = out
                if fid == 42566:
                    at_42566 = out
                if fid == 44307:
                    at_44307 = out
                if reached_4923 is None and out["totalElapsedFrames"] >= 4923 and out["isRunning"]:
                    reached_4923 = (fid, out["totalElapsedFrames"], out["currentFrame"])
        self.assertEqual(pre_est, 0, "Should transparently pass through before F3900")
        self.assertIsNotNone(at_42544)
        self.assertLess(at_42544["totalElapsedFrames"], 3965, "Should sidestep F3960->3979 jump")
        self.assertTrue(at_42566["isRunning"] and at_42566["currentFrame"] is not None)
        self.assertEqual(at_44307["totalElapsedFrames"], 4923)
        self.assertEqual(at_44307["currentFrame"], 3)
        self.assertIsNotNone(reached_4923)
        self.assertEqual(bridge.clock.fault, "")

    def test_real_232807_survives_322ms_gap(self):
        bridge = f07.Bridge(handoff_frame=3900)
        max_sent = 0
        with ARCHIVE_F05.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if row.get("kind") != "live":
                    continue
                s = row["snapshot"]
                out, est, is_new = bridge.process_snapshot(s, row["rx_ns"])
                if est:
                    max_sent = max(max_sent, out["totalElapsedFrames"])
        self.assertGreater(max_sent, 4050)
        self.assertEqual(bridge.clock.fault, "")

    def test_afa_30ms_stepping_pulses_exact_plus_one(self):
        # Warm up and anchor at F3900, cruise to F4915, pause, then step 8 pulses (alternating 1 & 2 running captures)
        bridge = f07.Bridge(handoff_frame=3900)
        dt = 18_000_000  # 18 ms capture step (~55.5 Hz)
        t = 10_000_000_000
        fid = 1000
        # Feed clean 1x_running from F3840 to F3905
        for i in range(130):
            t += dt
            fid += 1
            f_val = 3840 + int((i * dt) * 30 / 1_000_000_000)
            s = make_snap(fid, t, f_val, "1x_running", running=True)
            bridge.process_snapshot(s, t)
        self.assertTrue(bridge.clock.anchored)

        # Cruise with invalid ruler (99 cost cap) until sent reaches 4915
        last_sent = 0
        while last_sent < 4915:
            t += dt
            fid += 1
            s = make_snap(fid, t, 3980, "1x_running", running=False)
            out, est, _ = bridge.process_snapshot(s, t)
            self.assertTrue(est)
            last_sent = out["totalElapsedFrames"]

        # Runtime pause: 1 running frame then paused
        t += dt; fid += 1
        bridge.process_snapshot(make_snap(fid, t, 3980, "1x_running", running=False), t)
        for _ in range(10):
            t += dt; fid += 1
            out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, "1x_paused", running=False), t)
            self.assertTrue(est)
        paused_frame = out["totalElapsedFrames"]
        self.assertGreaterEqual(paused_frame, 4915)
        self.assertLess(paused_frame, 4923)

        # Step with AFA pulses (mix of 1-capture and 2-capture running flashes) until 4923
        expected = paused_frame
        pulse_idx = 0
        while expected < 4923:
            run_captures = 1 if (pulse_idx % 2 == 0) else 2
            pulse_idx += 1
            for _ in range(run_captures):
                t += dt; fid += 1
                out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, "1x_running", running=False), t)
                self.assertEqual(out["totalElapsedFrames"], expected, "Should hold N during brief pulse flash")
            # Settle back to paused -> must be EXACTLY expected + 1
            t += dt; fid += 1
            out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, "1x_paused", running=False), t)
            expected += 1
            self.assertEqual(out["totalElapsedFrames"], expected, f"Pulse {pulse_idx} must advance exactly +1")
            # Stay paused for 15 captures -> must stay frozen
            for _ in range(15):
                t += dt; fid += 1
                out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, "1x_paused", running=False), t)
                self.assertEqual(out["totalElapsedFrames"], expected)

        # Brief 0.2x_paused during skill click must stay at 4923
        for st in ("0.2x_paused", "0.2x_paused", "1x_paused"):
            t += dt; fid += 1
            out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, st, running=False), t)
            self.assertEqual(out["totalElapsedFrames"], 4923)
            self.assertTrue(out["isRunning"])

        # After-last-action resume: continuous 1x_running advances past 4923
        for _ in range(20):
            t += dt; fid += 1
            out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, "1x_running", running=False), t)
        self.assertGreater(out["totalElapsedFrames"], 4930)

    def test_auto_fallback_handoff_without_fixed_cut(self):
        bridge = f07.Bridge(handoff_frame=0)
        dt = 18_000_000
        t = 1_000_000_000
        fid = 100
        for i in range(100):
            t += dt; fid += 1
            f_val = 2400 + int((i * dt) * 30 / 1_000_000_000)
            out, est, _ = bridge.process_snapshot(make_snap(fid, t, f_val, "1x_running", True), t)
            self.assertFalse(est)
        # Simulate sudden 99-cost invalidation around F2453
        for _ in range(30):
            t += dt; fid += 1
            out, est, _ = bridge.process_snapshot(make_snap(fid, t, 2453, "1x_running", False), t)
        self.assertTrue(bridge.clock.anchored)
        self.assertEqual(bridge.clock.anchor_mode, "auto_cap")
        self.assertTrue(est)
        self.assertGreater(out["totalElapsedFrames"], 2465)

    def test_cursor_blocked_and_stall_safety(self):
        bridge = f07.Bridge(handoff_frame=3900)
        dt = 18_000_000
        t = 5_000_000_000
        fid = 500
        for i in range(130):
            t += dt; fid += 1
            f_val = 3840 + int((i * dt) * 30 / 1_000_000_000)
            bridge.process_snapshot(make_snap(fid, t, f_val, "1x_running", True), t)
        self.assertTrue(bridge.clock.anchored)

        # cursorBlocked=True must NOT be rewritten to valid
        t += dt; fid += 1
        out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, "1x_running", False, blocked=True), t)
        self.assertFalse(est)
        self.assertTrue(out["cursorBlocked"])

        # Cursor clears -> resumes estimation
        t += dt; fid += 1
        out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, "1x_running", False, blocked=False), t)
        self.assertTrue(est)
        self.assertTrue(out["isRunning"])

        # 2.0s stream stall -> must fault and stop faking valid frames
        t += 2_000_000_000; fid += 1
        out, est, _ = bridge.process_snapshot(make_snap(fid, t, 3980, "1x_running", False, blocked=False), t)
        self.assertFalse(est)
        self.assertEqual(bridge.clock.fault, "stream_stall")
        self.assertFalse(out["isRunning"])

    def test_duplicate_poll_and_history_frame(self):
        bridge = f07.Bridge(handoff_frame=3900)
        s = make_snap(10, 1_000_000_000, 100, "1x_running", True)
        raw_push = json.dumps(s)
        raw_wrap = json.dumps({"type": "snapshot", "payload": s})
        out1, rec1 = bridge.process_message(raw_push, 1_000_000_000)
        out2, rec2 = bridge.process_message(raw_wrap, 1_002_000_000)
        self.assertEqual(out1, raw_push)
        self.assertEqual(out2, raw_wrap)
        self.assertIsNotNone(rec1)
        self.assertFalse(rec1["estimated"])
        self.assertIsNone(rec2, "Duplicate poll must not spam log")

        hist = json.dumps({"type": "frame", "actualFrameId": 10, "frame": s})
        out_h, rec_h = bridge.process_message(hist, 1_003_000_000)
        self.assertEqual(out_h, hist)
        self.assertIsNone(rec_h)

    def test_loopback_ws_proxy_end_to_end(self):
        async def run_e2e():
            # Load subset of real 114631 snapshots covering F3840 -> F4925
            snaps = []
            prev = None
            with ARCHIVE_CAP.open(encoding="utf-8") as f:
                for line in f:
                    row = json.loads(line)
                    if row.get("kind") != "live":
                        continue
                    s = row["snapshot"]
                    if s["frameId"] == prev:
                        continue
                    prev = s["frameId"]
                    if 42320 <= s["frameId"] <= 44315:
                        snaps.append(s)
            self.assertGreater(len(snaps), 1900)

            latest = {"snap": snaps[0]}
            upstream_queries = {"count": 0}
            client_ready = asyncio.Event()

            async def mock_ruler_handler(reader, writer):
                ws = await f07.ws_accept(reader, writer)
                async def responder():
                    try:
                        while True:
                            op, data = await ws.recv()
                            if op == 1 and b"getSnapshot" in data:
                                upstream_queries["count"] += 1
                                await ws.send_text(json.dumps({"type": "snapshot", "payload": latest["snap"]}))
                    except f07.WSClosed:
                        pass
                resp_task = asyncio.create_task(responder())
                try:
                    await asyncio.wait_for(client_ready.wait(), timeout=5.0)
                    for s in snaps:
                        latest["snap"] = s
                        await ws.send_text(json.dumps(s))
                        await asyncio.sleep(0)
                    await asyncio.sleep(0.25)
                finally:
                    resp_task.cancel()
                    await ws.close()

            upstream_srv = await asyncio.start_server(mock_ruler_handler, "127.0.0.1", 0)
            up_port = upstream_srv.sockets[0].getsockname()[1]

            with tempfile.TemporaryDirectory() as tmpdir:
                proxy = f07.ProxyServer(
                    listen_host="127.0.0.1",
                    listen_port=0,
                    upstream_host="127.0.0.1",
                    upstream_port=up_port,
                    handoff_frame=3900,
                    log_dir=tmpdir,
                    check_divergence=False,  # fast synthetic replay runs faster than real time
                    ping_interval_s=0,       # disable watchdog during burst synthetic test
                    watchdog_timeout_s=0,
                )
                await proxy.start()
                px_port = proxy.server.sockets[0].getsockname()[1]
                loop = asyncio.get_running_loop()

                # Connect with real websocket-client (same RFC6455 client pattern as repl-app)
                def client_thread():
                    import time as _t
                    c = websocket.create_connection(f"ws://127.0.0.1:{px_port}/", timeout=5)
                    loop.call_soon_threadsafe(client_ready.set)
                    got_4923 = False
                    got_wrapped = False
                    max_f = 0
                    sent_idle_poll = False
                    try:
                        while True:
                            msg = c.recv()
                            if not msg:
                                break
                            obj = json.loads(msg)
                            if obj.get("type") == "snapshot":
                                got_wrapped = True
                                s = obj["payload"]
                            else:
                                s = obj
                            f_val = s["totalElapsedFrames"]
                            if f_val > max_f:
                                max_f = f_val
                            # Simulate repl-app high-rate getSnapshot polling
                            if f_val % 50 == 0:
                                c.send('{"type":"getSnapshot"}')
                            if f_val >= 4923 and s["isRunning"] is True and s["currentFrame"] == f_val % 30:
                                got_4923 = True
                            if s["frameId"] == snaps[-1]["frameId"] and not sent_idle_poll:
                                sent_idle_poll = True
                                _t.sleep(0.07)
                                c.send('{"type":"getSnapshot"}')
                            elif sent_idle_poll and got_wrapped:
                                break
                    except (websocket.WebSocketConnectionClosedException, ConnectionError):
                        pass
                    finally:
                        c.close()
                    return got_4923, got_wrapped, max_f

                got_4923, got_wrapped, max_f = await asyncio.to_thread(client_thread)
                await proxy.stop()
                upstream_srv.close()
                await upstream_srv.wait_closed()

                logs = list(Path(tmpdir).glob("proxy-*.jsonl"))
                self.assertEqual(len(logs), 1)
                self.assertTrue(got_4923, f"Client never received >=F4923 (max={max_f})")
                self.assertTrue(got_wrapped, "Client never received local idle getSnapshot reply")
                self.assertLessEqual(upstream_queries["count"], 1, "getSnapshot flood must not hit upstream")
                self.assertGreaterEqual(max_f, 4923)

        asyncio.run(run_e2e())

    def test_watchdog_rst_and_persistent_bridge_reconnect(self):
        async def run_wd():
            dt = 18_000_000
            t = 10_000_000_000
            fid = 1000
            snaps = []
            for i in range(135):
                t += dt; fid += 1
                f_val = 3840 + int((i * dt) * 30 / 1_000_000_000)
                snaps.append(make_snap(fid, t, f_val, "1x_running", True))
            # Post-cap invalid frames
            for _ in range(80):
                t += dt; fid += 1
                snaps.append(make_snap(fid, t, 3980, "1x_running", False))

            async def mock_up(reader, writer):
                ws = await f07.ws_accept(reader, writer)
                try:
                    for s in snaps:
                        await ws.send_text(json.dumps(s))
                        await asyncio.sleep(0.002)
                    await asyncio.sleep(1.5)
                except f07.WSClosed:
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
                    handoff_frame=3900,
                    log_dir=tmpdir,
                    check_divergence=False,
                    ping_interval_s=0.05,
                    watchdog_timeout_s=0.18,
                )
                await proxy.start()
                px_port = proxy.server.sockets[0].getsockname()[1]

                # 1. Open a raw client that stops reading / never answers Ping (simulating Winsock wedge)
                r1, w1 = await asyncio.open_connection("127.0.0.1", px_port)
                w1.write(
                    b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
                    b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    b"Sec-WebSocket-Version: 13\r\n\r\n"
                )
                await w1.drain()
                await r1.readuntil(b"\r\n\r\n")

                # Wait for watchdog to trigger TCP RST and upstream to anchor past F3900
                await asyncio.sleep(0.55)
                self.assertGreaterEqual(proxy.rst_recoveries, 1, "Watchdog must RST wedged silent client")
                self.assertTrue(proxy.bridge.clock.anchored, "Persistent bridge must stay anchored")
                w1.close()

                # 2. Reconnect a fresh client -> must immediately get post-handoff estimated frame!
                def reconnect_client():
                    c = websocket.create_connection(f"ws://127.0.0.1:{px_port}/", timeout=2)
                    msg = c.recv()
                    c.close()
                    obj = json.loads(msg)
                    return obj.get("payload") if obj.get("type") == "snapshot" else obj

                snap = await asyncio.to_thread(reconnect_client)
                await proxy.stop()
                up_srv.close()
                await up_srv.wait_closed()

                self.assertTrue(snap["isRunning"], "Reconnected client must receive estimated valid frame")
                self.assertGreater(snap["totalElapsedFrames"], 3910)

        asyncio.run(run_wd())


if __name__ == "__main__":
    unittest.main()
