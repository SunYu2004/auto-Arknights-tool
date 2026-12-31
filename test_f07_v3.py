"""Tests for F07 v3.0 Native In-Process Executor, Tile Projection, Deploy Gestures, Vision, and Anti-Overshoot Stepping."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import f07_exec
import f07_hub
import f07_input
import f07_tile
import f07_vision


SYNTH_LEVEL = f07_tile.LevelData(
    stage_id="main_06-02",
    code="6-2",
    name="测试图",
    width=11,
    height=8,
    view=[[0.0, -5.6, -8.92], [0.7989417447890186, -6.1, -9.784485156868895]],
    tiles=[
        [{"heightType": 1 if (r in (0, 2, 7)) else 0, "buildableType": 1, "tileKey": "tile_road"} for c in range(11)]
        for r in range(8)
    ],
)


class FakeInput:
    """Deterministic fake Win32/AFA input adapter driving a simulated Arknights battle."""

    def __init__(self, sim_battle):
        self.sim = sim_battle
        self.hotkeys = f07_input.AfaHotkeys.load(Path("__nonexistent__"))
        self.elevated = True
        self.foreground = True
        self.events = []
        self.cursor = f07_tile.Point(0, 0)
        self.touch_released = 0

    def is_elevated(self):
        return self.elevated

    def find_game_window(self):
        return 12345

    def is_game_foreground(self, hwnd=None):
        return self.foreground

    def get_client_geometry(self, hwnd):
        return f07_input.ClientGeometry(0, 0, 1920, 1080)

    def ensure_touch_initialized(self):
        pass

    def set_cursor_pos(self, screen):
        self.cursor = screen
        self.events.append(("cursor", screen.x, screen.y))

    def park_cursor(self, geom):
        self.cursor = f07_tile.Point(38, 270)
        self.events.append(("park",))

    def swipe_screen_path(self, points):
        self.events.append(("swipe", points[0], points[-1], len(points)))
        self.sim.on_deploy_swipe()

    def release_touch_if_down(self):
        self.touch_released += 1

    def pause_battle(self):
        self.events.append(("pause", self.sim.frame))
        self.sim.pause()

    def resume_battle(self):
        self.events.append(("resume", self.sim.frame))
        self.sim.resume()

    def step_1x(self):
        self.events.append(("step", self.sim.frame))
        self.sim.step_pulse()

    def pause_skill(self):
        self.events.append(("skill", self.sim.frame, self.cursor.x, self.cursor.y))
        self.sim.on_afa_skill()

    def pause_retreat(self):
        self.events.append(("retreat", self.sim.frame, self.cursor.x, self.cursor.y))
        self.sim.on_afa_skill()


class FakeVision:
    def __init__(self, cards_provider):
        self.cards_provider = cards_provider

    def analyze(self, ref_bgra, viewport):
        return self.cards_provider()

    @staticmethod
    def track(cards, avatar_bgra, threshold=None):
        return f07_vision.DeploymentVision.track(cards, avatar_bgra, threshold=threshold)


class SimulatedBattle:
    """Fast background frame emitter simulating Arknights + CostBarRuler + delayed AFA stepping."""

    def __init__(self, executor: f07_exec.NativeExecutor, step_delay_s: float = 0.0):
        self.executor = executor
        self.step_delay_s = step_delay_s
        self.frame = 0
        self.state = "1x_paused"
        self.fid = 100
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._pending_pulse_at = None
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2.0)

    def pause(self):
        with self._lock:
            self.state = "1x_paused"

    def resume(self):
        with self._lock:
            self.state = "1x_running"

    def step_pulse(self):
        with self._lock:
            if self.step_delay_s > 0:
                self._pending_pulse_at = time.monotonic() + self.step_delay_s
            else:
                self.frame += 1
                self.state = "1x_paused"

    def on_deploy_swipe(self):
        with self._lock:
            self.state = "deploying_operator"
        # Transition back to 1x_paused after a short simulated animation
        def _settle():
            time.sleep(0.03)
            with self._lock:
                self.state = "1x_paused"
        threading.Thread(target=_settle, daemon=True).start()

    def on_afa_skill(self):
        with self._lock:
            self.state = "0.2x_paused"
        def _settle():
            time.sleep(0.03)
            with self._lock:
                self.state = "1x_paused"
        threading.Thread(target=_settle, daemon=True).start()

    def _loop(self):
        while not self._stop.is_set():
            with self._lock:
                now = time.monotonic()
                if self._pending_pulse_at is not None and now >= self._pending_pulse_at:
                    self._pending_pulse_at = None
                    # Emit brief 1x_running then 1x_paused with +1 frame
                    self.frame += 1
                    self.state = "1x_paused"
                elif self.state == "1x_running":
                    self.frame += 1
                self.fid += 1
                snap = {
                    "frameId": self.fid,
                    "captureTimestampNs": time.perf_counter_ns(),
                    "battleState": self.state,
                    "isRunning": True,
                    "currentFrame": self.frame % 30,
                    "totalElapsedFrames": self.frame,
                    "cursorBlocked": False,
                }
            self.executor.on_snapshot(snap, time.perf_counter_ns())
            time.sleep(0.008)


def make_card(index: int, seed: int) -> f07_vision.Card:
    rng = np.random.default_rng(seed)
    av = rng.integers(20, 240, size=(60, 60, 4), dtype=np.uint8)
    av[:, :, 3] = 255
    return f07_vision.Card(
        index=index,
        available=True,
        cooling=False,
        click_rect=f07_tile.Rect(100 + index * 100, 600, 75, 120),
        avatar_rect=f07_tile.Rect(107 + index * 100, 632, 60, 60),
        avatar_bgra=av,
    )


class TestF07V3(unittest.TestCase):
    def test_load_all_real_job_files_and_discover(self):
        d4 = f07_exec.JobSpec.load(ROOT / "F07" / "D4_6-2_Wang_S3_v1.json")
        self.assertEqual(d4.stage_name, "main_06-02")
        self.assertEqual(len(d4.actions), 24)
        self.assertIn("棋子", d4.deferred_targets)
        self.assertEqual(d4.after_last_action, "resume")

        c62 = f07_exec.JobSpec.load(ROOT / "F07" / "C_6-2_Talulah_S3_AUTO.json")
        self.assertEqual(len(c62.actions), 10)

        m62 = f07_exec.JobSpec.load(ROOT / "F07" / "6-2_F07.json")
        self.assertEqual(len(m62.actions), 6)

        found = [p.name for p in f07_hub.discover_job_files()]
        self.assertIn("D4_6-2_Wang_S3_v1.json", found)
        self.assertNotIn("bindings.json", found)
        self.assertNotIn("config.json", found)

    def test_tile_projection_and_gesture_clamping(self):
        proj = f07_tile.TileProjection(SYNTH_LEVEL)
        vp = f07_tile.Viewport(1920, 1080, 1.0)
        p_norm = vp.field_to_client(proj.normal_pos(6, 2))
        p_side = vp.field_to_client(proj.side_pos(6, 2))
        self.assertEqual((p_side.x, p_side.y), (1191, 291))
        self.assertNotEqual(p_norm, p_side)

        # Edge tile swipe Left must stay strictly inside [0, 1919] x [0, 1079]
        drag, dir_pts = f07_input.build_deploy_gesture(
            f07_tile.Point(500, 950), f07_tile.Point(20, 20), "Left", (1920, 1080), vp.scale
        )
        self.assertGreaterEqual(len(drag), 31)  # >= 300ms at 10ms/step
        self.assertIsNotNone(dir_pts)
        for pt in drag + dir_pts:
            self.assertGreaterEqual(pt.x, 0)
            self.assertGreaterEqual(pt.y, 0)
            self.assertLess(pt.x, 1920)
            self.assertLess(pt.y, 1080)

        drag_none, dir_none = f07_input.build_deploy_gesture(
            f07_tile.Point(500, 950), f07_tile.Point(1092, 796), "None", (1920, 1080), vp.scale
        )
        self.assertIsNone(dir_none)

    def test_afa_utf16le_ini_parsing(self):
        with tempfile.TemporaryDirectory() as td:
            ini = Path(td) / "Settings.ini"
            content = "[Hotkeys]\r\nPressPause=f\r\nReleasePause=Space\r\n33ms=r\r\nPauseSkill=XButton2\r\nPauseRetreat=XButton1\r\n"
            ini.write_bytes(b"\xff\xfe" + content.encode("utf-16-le"))
            hk = f07_input.AfaHotkeys.load(ini)
            self.assertEqual(hk.press_pause.code, ord("F"))
            self.assertEqual(hk.release_pause.code, 0x20)
            self.assertEqual(hk.step_1x.code, ord("R"))
            self.assertEqual(hk.pause_skill.kind, "xbutton")
            self.assertEqual(hk.pause_skill.code, f07_input.XBUTTON2)
            self.assertEqual(hk.pause_retreat.code, f07_input.XBUTTON1)

    def test_avatar_store_loads_real_bindings_and_saves_new(self):
        real_store = f07_vision.AvatarStore(ROOT / "F07" / "bindings.json")
        self.assertIn("望", real_store.avatars)
        self.assertIn("棋子", real_store.avatars)
        self.assertEqual(real_store.avatars["棋子"].shape, (60, 60, 4))

        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "bindings.json"
            s = f07_vision.AvatarStore(bp)
            card = make_card(0, 77)
            s.save_avatar("新干员", card.avatar_bgra)
            s2 = f07_vision.AvatarStore(bp)
            self.assertIn("新干员", s2.avatars)
            self.assertTrue(np.array_equal(s2.avatars["新干员"], card.avatar_bgra))

    def test_native_executor_full_run_with_50ms_step_jitter_and_deferred_bind(self):
        """End-to-end simulation covering Deploy (Left + None), Skill, Retreat, 50ms AFA jitter (no overshoot!), deferred bind, and auto-resume."""
        with tempfile.TemporaryDirectory() as td:
            job_path = Path(td) / "sim_job.json"
            job_path.write_text(
                json.dumps({
                    "stage_name": "main_06-02",
                    "frame_replicator": {"version": 1, "speed": "1x", "after_last_action": "resume", "deferred_targets": ["棋子"]},
                    "doc": {"title": "仿真测试作业"},
                    "opers": [{"name": "望", "skill": 3}],
                    "actions": [
                        {"type": "Deploy", "frame": 15, "name": "望", "location": [6, 2], "direction": "Left"},
                        {"type": "Deploy", "frame": 30, "name": "棋子", "location": [5, 6], "direction": "None"},
                        {"type": "Skill", "frame": 42, "name": "望", "location": [6, 2]},
                        {"type": "Retreat", "frame": 52, "name": "望", "location": [6, 2]},
                    ],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            bp = Path(td) / "bindings.json"
            card_wang = make_card(0, 101)
            card_piece = make_card(1, 202)
            # Pre-save 望, leave 棋子 unbound to exercise deferred binding callback!
            f07_vision.AvatarStore(bp).save_avatar("望", card_wang.avatar_bgra)

            bind_calls = []
            def on_bind(name, cards):
                bind_calls.append(name)
                return card_piece

            sim_holder = {}
            fake_in = None

            ex = f07_exec.NativeExecutor(
                bindings_path=bp,
                input_adapter=None,
                vision=FakeVision(lambda: [card_wang, card_piece]),
                capture_fn=lambda hwnd: np.zeros((1080, 1920, 4), dtype=np.uint8),
                sleep_fn=lambda s: time.sleep(min(s, 0.015)),
                on_need_binding=on_bind,
                overshoot_tolerance=0,  # Strict 0-frame tolerance to prove anti-overshoot works!
                auto_resume=True,
            )
            # Inject 55ms AFA stepping jitter — this exact jitter broke repl-app at F1560->F1561!
            sim = SimulatedBattle(ex, step_delay_s=0.055)
            fake_in = FakeInput(sim)
            ex.input = fake_in
            ex._ensure_resources = lambda stage: setattr(ex, "projection", f07_tile.TileProjection(SYNTH_LEVEL))

            ex.load_job(job_path)
            sim.start()
            try:
                ex.start()
                deadline = time.monotonic() + 12.0
                while ex.is_running and time.monotonic() < deadline:
                    time.sleep(0.05)
                st = ex.status()
                self.assertEqual(st.phase, "DONE", f"Executor failed: {st.message} | logs={st.logs}")
                self.assertEqual(st.action_statuses, ["done", "done", "done", "done"])
                self.assertEqual(bind_calls, ["棋子"], "Deferred target 棋子 must trigger binding callback once")
                # Confirm auto-resume put battle back into 1x_running!
                self.assertEqual(sim.state, "1x_running")
                # Confirm exact actions were sent (2 swipes for 望 Left, 1 swipe for 棋子 None, 1 skill, 1 retreat)
                swipes = [e for e in fake_in.events if e[0] == "swipe"]
                skills = [e for e in fake_in.events if e[0] == "skill"]
                retreats = [e for e in fake_in.events if e[0] == "retreat"]
                self.assertEqual(len(swipes), 3)
                self.assertEqual(len(skills), 1)
                self.assertEqual(skills[0][1], 42, "Skill must fire on exact frame F42 with zero overshoot")
                self.assertEqual(len(retreats), 1)
                self.assertEqual(retreats[0][1], 52, "Retreat must fire on exact frame F52 with zero overshoot")
            finally:
                ex.abort()
                sim.stop()

    def test_auto_begin_pause_and_running_takeover(self):
        """Verify WGC-backed auto-pause on battle_begin->1x_running(F0) when idle, AND seamless 1x_running takeover when started."""
        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "bindings.json"
            ex = f07_exec.NativeExecutor(
                bindings_path=bp,
                sleep_fn=lambda s: time.sleep(min(s, 0.01)),
            )
            sim = SimulatedBattle(ex)
            fake_in = FakeInput(sim)
            ex.input = fake_in
            ex.auto_begin_pause = True

            # 1. Idle executor sees battle_begin -> 1x_running(F0) -> must auto-send PressPause!
            t0 = time.perf_counter_ns()
            ex.on_snapshot({"battleState": "battle_begin", "isRunning": False, "cursorBlocked": False, "totalElapsedFrames": 0, "currentFrame": None}, t0)
            ex.on_snapshot({"battleState": "1x_running", "isRunning": True, "cursorBlocked": False, "totalElapsedFrames": 0, "currentFrame": 0}, t0 + 2_000_000_000)
            time.sleep(0.08)
            self.assertTrue(any(e[0] == "pause" for e in fake_in.events), "Must auto-pause on battle_begin -> 1x_running F0")

            # 2. Seamless takeover when game is already in 1x_running at F2 (< first action F15)
            job_path = Path(td) / "run_job.json"
            job_path.write_text(
                json.dumps({
                    "stage_name": "main_06-02",
                    "frame_replicator": {"version": 1, "speed": "1x", "after_last_action": "resume"},
                    "actions": [{"type": "Skill", "frame": 15, "name": "望", "location": [6, 2]}],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            sim.frame = 2
            sim.state = "1x_running"
            ex._ensure_resources = lambda stage: setattr(ex, "projection", f07_tile.TileProjection(SYNTH_LEVEL))
            ex.load_job(job_path)
            sim.start()
            try:
                ex.start()
                deadline = time.monotonic() + 6.0
                while ex.is_running and time.monotonic() < deadline:
                    time.sleep(0.04)
                st = ex.status()
                self.assertEqual(st.phase, "DONE", f"Running takeover failed: {st.message}")
                self.assertTrue(any(e[0] == "skill" and e[1] == 15 for e in fake_in.events))
            finally:
                ex.abort()
                sim.stop()


if __name__ == "__main__":
    unittest.main()
