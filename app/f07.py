"""F07 local WebSocket frame-continuation proxy (2606 -> 2607).

Pure Python 3.10 stdlib (no Anaconda/Tornado dependency).
- Transparently forwards CostBarRuler frames before handoff (default F3900 for 6-2).
- After handoff (or automatic fallback if 99-cost invalidation happens earlier/later),
  continues logical frame counting from captureTimestampNs + battleState.
- Freezes on paused states and handles AFA 30ms stepping pulses (+1 frame per unmeasured
  short paused -> running -> paused pulse) so OperationReplicator reaches F4923
  without stalling or overshooting.
"""
import argparse
import asyncio
import base64
import hashlib
import json
import math
import os
import socket
import struct
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from f07_paths import APP_DIR
from statistics import median

ROOT = APP_DIR
ARCHIVE = ROOT / "experiments/F01-F02-20261230-114631-946967/raw_snapshots.jsonl"

FPS = 30
NS = 1_000_000_000
CAL_GAP_NS = 300_000_000          # Reset calibration window if >300ms gap before handoff
MINOR_GAP_NS = 150_000_000        # Log warning for >150ms capture gap after handoff
STALL_GAP_NS = 1_500_000_000      # Fault if >1.5s capture or receive stall after handoff
DIVERGE_NS = 1_000_000_000        # Fault if |d_cap - d_rx| > 1.0s after handoff
PULSE_HOLD_NS = 65_000_000        # Hold pre-pulse frame during brief running flash
PULSE_MAX_NS = 100_000_000        # paused -> running -> paused within 100ms = 1-frame AFA step
NOT_IN_BATTLE_RESET_NS = 1_500_000_000
UNKNOWN_STATE_MAX_NS = 5_000_000_000
FALLBACK_INVALID_NS = 100_000_000
AUTO_JUMP_MIN_DELTA = 8           # >=8 logical frames in <=100ms while 1x_running = 99-cost cap jump
AUTO_JUMP_MAX_DC_NS = 100_000_000
AUTO_CAP_MIN_FRAME = 600          # Ignore startup transients before F600

RATES = {
    "1x_running": 1.0,
    "2x_running": 2.0,
    "0.2x_running": 0.2,
    "1x_paused": 0.0,
    "2x_paused": 0.0,
    "0.2x_paused": 0.0,
}
PAUSED_STATES = {"1x_paused", "2x_paused", "0.2x_paused"}
RUNNING_STATES = {"1x_running", "2x_running", "0.2x_running"}

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def valid_cost_ref(snap):
    ref = snap.get("totalElapsedFrames")
    cf = snap.get("currentFrame")
    cycle = snap.get("totalFramesInCycle", FPS)
    if (
        type(ref) is int
        and ref >= 0
        and snap.get("isRunning") is True
        and snap.get("cursorBlocked") is False
        and type(cf) is int
        and type(cycle) is int
        and 0 <= cf < cycle
    ):
        return ref
    return None


@dataclass
class PulseState:
    start_cap: int
    start_frame: int
    start_ref: int | None = None
    observed: int | None = None


class ContinuationClock:
    """Practical causal clock for live OperationReplicator proxying.

    handoff_frame=0 (v2.0 default): stage-agnostic universal mode.
      Automatically engages on either:
      - 'auto_jump': impossible single-capture frame jump (>=8 frames in <=100ms,
        the exact signature of CostBarRuler's 99-cost boundary glitch e.g. 3960->3979
        or 4111->4129), rolling back to the last clean frame before the jump; OR
      - 'auto_cap': running & not cursorBlocked with invalid cost reading persisting
        >=100ms.
    handoff_frame>0: optional fixed pre-handoff frame (e.g. 3900 for 6-2).
    """

    def __init__(self, handoff_frame=0, check_divergence=True):
        self.handoff_frame = handoff_frame
        self.check_divergence = check_divergence
        self.reset()

    def reset(self):
        self.cycle_offset = 0
        self.last_sample = None
        self.relative_ref = None
        self.relative_ticks = 0
        self.last_tick = 0
        self.pulse_delta = None
        self.zero_ref = None
        self.marks = deque(maxlen=45)
        self.intervals = deque(maxlen=60)
        self.prev_fid = None
        self.prev_cap = None
        self.prev_rx = None
        self.prev_state = None
        self.last_ref = None
        self.last_mark_cap = None
        self.last_clean = None          # (cap, rx, ref)
        self.frames_since_clean = 0.0
        self.invalid_since_cap = None
        self.not_in_battle_since = None
        self.unknown_state_since = None

        self.anchored = False
        self.anchor_cap = None
        self.anchor_rx = None
        self.anchor_mode = ""
        self.bias = 0.0
        self.value = 0.0
        self.reported = 0
        self.pulse = None
        self.pulse_count = 0
        self.minor_gaps = 0
        self.missing_ids = 0
        self.fault = ""
        self.reason = "passthrough"

    def _reset_calibration(self, reason):
        self.marks.clear()
        self.last_ref = None
        self.last_mark_cap = None
        self.reason = reason

    def _sample_offset(self):
        if not self.intervals:
            return 0.27
        return min(0.5, median(self.intervals) * FPS / (2.0 * NS))

    def _engage_anchor(self, cap, rx, ref, mode):
        if len(self.marks) >= 5:
            offsets = [f - ref + (cap - t) * FPS / NS for t, f in self.marks]
            center = median(offsets)
            self.bias = max(-1.0, min(1.0, center))
        else:
            self.bias = 0.0
        self.anchored = True
        self.anchor_cap = cap
        self.anchor_rx = rx
        self.anchor_mode = mode
        self.value = float(ref) + self.bias
        self.reported = ref
        self.pulse = None
        self.invalid_since_cap = None
        self.reason = f"anchored:{mode}"

    def _fail(self, reason):
        if not self.fault:
            self.fault = reason
        self.reason = self.fault
        return None

    def step(self, snap, rx):
        """Process one unique snapshot. Returns estimated frame (int) or None for passthrough."""
        fid = snap.get("frameId")
        cap = snap.get("captureTimestampNs")
        state = snap.get("battleState")
        raw_ref = snap.get("totalElapsedFrames")

        if type(fid) is not int or type(cap) is not int:
            return None

        # Detect new battle / explicit reset cleanly
        if state == "battle_begin":
            self.reset()
            return None
        if self.anchored and type(raw_ref) is int and raw_ref < 300 and self.reported >= 600:
            self.reset()
            return None
        if self.prev_fid is not None and (fid < self.prev_fid or cap < self.prev_cap):
            # Ruler restarted or battle reset
            self.reset()
            return None
        if self.prev_fid is not None and fid == self.prev_fid:
            return self.reported if (self.anchored and not self.fault and state in RATES) else None

        dc = (cap - self.prev_cap) if self.prev_cap is not None else 0
        dr = (rx - self.prev_rx) if self.prev_rx is not None else 0

        if (
            self.prev_fid is not None
            and 0 < dc <= MINOR_GAP_NS
            and state == self.prev_state == "1x_running"
            and fid == self.prev_fid + 1
        ):
            self.intervals.append(dc)

        # Handle prolonged not_in_battle as battle end (reset for next run),
        # while ignoring 1-frame UI flickers during skill/deploy.
        if state == "not_in_battle":
            self.invalid_since_cap = None
            if self.not_in_battle_since is None:
                self.not_in_battle_since = cap
            elif cap - self.not_in_battle_since >= NOT_IN_BATTLE_RESET_NS:
                self.reset()
            self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
            return None
        self.not_in_battle_since = None

        if self.fault:
            self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
            return None

        # ---- Pre-handoff calibration & trigger ----
        if not self.anchored:
            ref = valid_cost_ref(snap)
            if self.prev_cap is not None and (dc <= 0 or dc > CAL_GAP_NS or dr > CAL_GAP_NS):
                self._reset_calibration("cal_gap")
                self.last_clean = None
                self.invalid_since_cap = None

            # Accumulate game time, not wall time, while waiting for a cap signal.
            # A long pause just before losing the cost reading must contribute zero.
            if self.last_clean is not None:
                self.frames_since_clean += self._frame_delta(dc, state)

            if state == "1x_running" and ref is not None:
                self.invalid_since_cap = None
                # Universal 99-cost cap jump detector (e.g. 3960->3979 or 4111->4129 in ~18ms)
                if (
                    self.last_clean is not None
                    and self.last_clean[2] >= AUTO_CAP_MIN_FRAME
                    and 0 < (cap - self.last_clean[0]) <= AUTO_JUMP_MAX_DC_NS
                    and (ref - self.last_clean[2]) >= AUTO_JUMP_MIN_DELTA
                ):
                    c_cap, c_rx, c_ref = self.last_clean
                    self._engage_anchor(c_cap, c_rx, c_ref, "auto_jump")
                    self.value += self.frames_since_clean
                    self.reported = max(c_ref, math.floor(self.value + self._sample_offset()))
                    self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
                    return self.reported

                self.last_clean = (cap, rx, ref)
                self.frames_since_clean = 0.0
                self.reason = "calibrating"
                if self.last_ref is not None:
                    delta = ref - self.last_ref
                    if delta < 0 or delta > 3:
                        self._reset_calibration("ref_jump")
                    elif delta > 0:
                        self.last_ref = ref
                        self.last_mark_cap = cap
                        self.marks.append((cap, ref))
                if self.last_ref is None:
                    self.last_ref = ref
                    self.last_mark_cap = cap

                # Optional explicit pre-handoff frame (if user configured > 0)
                if self.handoff_frame > 0 and self.handoff_frame <= ref <= self.handoff_frame + 50:
                    enough = (
                        len(self.marks) >= 30
                        or (ref >= self.handoff_frame + 15 and len(self.marks) >= 5)
                        or ref >= self.handoff_frame + 30
                    )
                    if enough:
                        self._engage_anchor(cap, rx, ref, "pre_handoff")
                        self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
                        return self.reported
            else:
                if state in PAUSED_STATES and ref is not None:
                    self.last_clean = (cap, rx, ref)
                    self.frames_since_clean = 0.0
                # Automatic fallback: cost bar went invalid while running and not cursorBlocked
                if (
                    state in RUNNING_STATES
                    and snap.get("cursorBlocked") is False
                    and ref is None
                    and self.last_clean is not None
                    and self.last_clean[2] >= AUTO_CAP_MIN_FRAME
                    and (cap - self.last_clean[0]) <= 3_000_000_000
                ):
                    if self.invalid_since_cap is None:
                        self.invalid_since_cap = cap
                    elif cap - self.invalid_since_cap >= FALLBACK_INVALID_NS:
                        c_cap, c_rx, c_ref = self.last_clean
                        self._engage_anchor(c_cap, c_rx, c_ref, "auto_cap")
                        self.value += self.frames_since_clean
                        self.reported = max(c_ref, math.floor(self.value + self._sample_offset()))
                        self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
                        return self.reported
                else:
                    self.invalid_since_cap = None
                    if state != "1x_running":
                        self._reset_calibration("non_1x_running")

            self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
            return None

        # ---- Post-handoff active continuation ----
        if dc <= 0 or dc > STALL_GAP_NS or dr > STALL_GAP_NS:
            self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
            return self._fail("stream_stall")
        if dc > MINOR_GAP_NS or dr > MINOR_GAP_NS:
            self.minor_gaps += 1
        if self.check_divergence and abs((cap - self.anchor_cap) - (rx - self.anchor_rx)) > DIVERGE_NS:
            self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
            return self._fail("clock_divergence")

        self.missing_ids += max(0, fid - self.prev_fid - 1)

        # After cap, absolute cost time is lost. Only compare local changes
        # after several consecutive ticks, never bridge a gap or a frozen bar.
        ref = valid_cost_ref(snap) if state in ("1x_running", "1x_paused") else None
        before = self.relative_ref
        trusted = before if self.relative_ticks >= 3 else None
        if (ref is None or before is None or not 0 <= ref-before <= 2
                or fid != self.prev_fid+1 or dc > PULSE_HOLD_NS):
            self.relative_ticks = 0
            trusted = None
        elif ref != before:
            self.relative_ticks += 1
            self.last_tick = cap
        elif state == "1x_paused":
            self.last_tick = cap
        elif self.relative_ticks and cap-self.last_tick > 120_000_000:
            self.relative_ticks = 0
            trusted = None
        self.relative_ref = ref

        if state not in RATES:
            if self.unknown_state_since is None:
                self.unknown_state_since = cap
            elif cap - self.unknown_state_since > UNKNOWN_STATE_MAX_NS:
                self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
                return self._fail("unknown_state_timeout")
            self.pulse = None
            self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
            return None
        self.unknown_state_since = None

        prev_was_paused = self.prev_state in PAUSED_STATES
        prev_was_running = self.prev_state in RUNNING_STATES

        # Integrate capture time delta using state midpoint
        self.value += self._frame_delta(dc, state)

        if prev_was_paused and state in RUNNING_STATES:
            self.pulse = PulseState(self.prev_cap, self.reported, trusted)

        if state != "1x_paused" or trusted is None:
            self.zero_ref = None
        if self.pulse and self.pulse.start_ref is not None:
            if trusted is None or not 0 <= ref-self.pulse.start_ref <= 2:
                # At re-cap the last running picture may already prove +2.
                if self.pulse.observed != 2 or ref is None or before is None or ref-before < AUTO_JUMP_MIN_DELTA:
                    self.pulse.observed = None
                self.pulse.start_ref = None
            else:
                self.pulse.observed = ref-self.pulse.start_ref

        if state in RUNNING_STATES:
            if self.pulse is not None and (cap - self.pulse.start_cap) <= PULSE_HOLD_NS:
                frame = self.pulse.start_frame
            else:
                self.pulse = None
                cand = math.floor(self.value + self._sample_offset())
                frame = max(self.reported, cand)
        else:
            # Paused state (rate = 0)
            if prev_was_running and self.pulse is not None and (cap - self.pulse.start_cap) <= PULSE_MAX_NS:
                self.pulse_delta = self.pulse.observed
                advance = 1 if self.pulse_delta is None else self.pulse_delta
                frame = self.pulse.start_frame + advance
                self.zero_ref = ref if advance == 0 else None
                self.value = float(frame)
                self.pulse_count += 1
                self.pulse = None
                self.reason = "stepping_pulse"
            elif prev_was_running:
                self.pulse = None
                cand = math.floor(self.value + self._sample_offset())
                frame = max(self.reported, cand)
                self.reason = "paused"
            else:
                self.pulse = None
                frame = self.reported
                self.reason = "paused"
                if self.zero_ref is not None and ref != self.zero_ref:
                    frame += ref - self.zero_ref
                    self.value = float(frame)
                    self.zero_ref = None
                    self.reason = "late_pulse"

        self.reported = frame
        if state in RUNNING_STATES:
            self.reason = "continuing" if self.minor_gaps == 0 else "continuing_with_gaps"
        self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
        return self.reported

    def normalize_cycle(self, snap):
        """Reject a duplicated 30-frame cycle at the 29 -> 30 boundary."""
        fid, cap = snap.get("frameId"), snap.get("captureTimestampNs")
        state = snap.get("battleState")
        if (state == "battle_begin" or type(cap) is not int or type(fid) is not int
                or (self.prev_cap is not None and cap < self.prev_cap)):
            return snap
        raw = snap.get("totalElapsedFrames")
        cf = snap.get("currentFrame")
        prev = self.last_sample
        self.last_sample = None
        if type(raw) is not int or raw < self.cycle_offset:
            return snap
        if not self.anchored and state == "1x_running" and valid_cost_ref(snap) is not None:
            if prev and fid == prev[0]+1 and 0 < cap-prev[1] <= 50_000_000:
                delta = raw - prev[2]
                if prev[3] in (28, 29) and cf == 30 and delta == FPS + cf-prev[3]:
                    self.cycle_offset += FPS
                elif self.cycle_offset and -FPS <= delta <= 2-FPS:
                    # The analyzer corrected its own reading.
                    self.cycle_offset -= FPS
            self.last_sample = fid, cap, raw, cf
        return dict(snap, totalElapsedFrames=raw-self.cycle_offset) if self.cycle_offset else snap

    def _frame_delta(self, dc, state):
        prev_rate = RATES.get(self.prev_state, 0.0)
        rate = RATES.get(state, 0.0)
        return dc * FPS / NS * (prev_rate + rate) * 0.5


class Bridge:
    """Translates CostBarRuler WebSocket messages with zero overhead on duplicate polls.

    Also maintains a strictly monotonic outbound frameId offset so restarting ruler-app
    (which resets raw frameId back to 0) NEVER makes repl-app reject new frames as stale
    ("分析已停滞").
    """

    def __init__(self, handoff_frame=0, check_divergence=True):
        self.clock = ContinuationClock(handoff_frame=handoff_frame, check_divergence=check_divergence)
        self.last_key = None
        self.last_estimated = False
        self.last_frame = None
        self.last_payload = None
        self.last_push_text = None
        self.last_snap_text = None
        self.latest_out_snap = None
        self.latest_out_fid = None
        self.fid_offset = 0
        self.last_raw_fid = None
        self.epoch = 0
        self.max_out_fid = 0

    @staticmethod
    def _rewrite_snapshot(snap, frame):
        cf = frame % 30
        out = dict(snap)
        out["totalElapsedFrames"] = frame
        out["currentFrame"] = cf
        out["totalFramesInCycle"] = 30
        out["isRunning"] = True
        out["displayFrame"] = str(cf)
        out["displayTotal"] = "/29"
        out["time"] = f"{frame // 1800:02d}:{(frame // 30) % 60:02d}:{cf:02d}"
        return out

    @staticmethod
    def _apply_fid_offset(snap, fid_offset):
        if fid_offset <= 0:
            return snap
        out = dict(snap)
        out["frameId"] = snap["frameId"] + fid_offset
        if type(out.get("historyLatestFrameId")) is int:
            out["historyLatestFrameId"] = out["historyLatestFrameId"] + fid_offset
        return out

    def process_snapshot(self, snap, rx):
        """Process a snapshot dict. Returns (out_snap, estimated, is_new_fid)."""
        fid = snap.get("frameId")
        cap = snap.get("captureTimestampNs")
        key = (fid, cap)
        if key == self.last_key:
            if self.last_payload is not None:
                return self.last_payload, self.last_estimated, False
            return snap, False, False

        # Detect ruler-app restart (raw frameId regressed) -> bump outbound offset so
        # repl-app never treats restarted frames as older than its watermark.
        if type(fid) is int and self.last_raw_fid is not None and fid < self.last_raw_fid:
            self.epoch += 1
            self.fid_offset = max(self.fid_offset, self.max_out_fid + 10)
            self.clock.reset()
        if type(fid) is int:
            self.last_raw_fid = fid

        if snap.get("battleState") == "battle_begin" and self.clock.prev_fid is not None:
            self.epoch += 1
        if self.clock.prev_cap is not None and type(cap) is int and cap < self.clock.prev_cap:
            self.epoch += 1
        original = snap
        snap = self.clock.normalize_cycle(snap)
        est_frame = self.clock.step(snap, rx)
        self.last_key = key
        self.last_push_text = None
        self.last_snap_text = None

        if est_frame is not None and snap.get("cursorBlocked") is False:
            out = self._rewrite_snapshot(snap, est_frame)
            if self.clock.zero_ref is not None:
                out["zeroPulse"] = self.clock.pulse_count
            if self.fid_offset > 0 and type(fid) is int:
                out = self._apply_fid_offset(out, self.fid_offset)
            if type(out.get("frameId")) is int:
                self.max_out_fid = max(self.max_out_fid, out["frameId"])
            self.last_estimated = True
            self.last_frame = est_frame
            self.last_payload = out
            return out, True, True

        out = self._apply_fid_offset(snap, self.fid_offset) if (self.fid_offset > 0 and type(fid) is int) else snap
        if type(out.get("frameId")) is int:
            self.max_out_fid = max(self.max_out_fid, out["frameId"])
        self.last_estimated = False
        self.last_frame = snap.get("totalElapsedFrames")
        self.last_payload = out if out is not original else None
        return out, False, True

    def process_message(self, raw_text, rx):
        """Process a raw WebSocket text frame from CostBarRuler.

        Returns (out_text, log_record_or_None).
        """
        try:
            obj = json.loads(raw_text)
        except json.JSONDecodeError:
            return raw_text, None

        if not isinstance(obj, dict):
            return raw_text, None

        msg_type = obj.get("type")
        if msg_type == "frame":
            return raw_text, None

        is_wrapped = msg_type == "snapshot" and isinstance(obj.get("payload"), dict)
        snap = obj["payload"] if is_wrapped else obj
        if not isinstance(snap, dict) or "captureTimestampNs" not in snap or "frameId" not in snap:
            return raw_text, None

        out_snap, estimated, is_new = self.process_snapshot(snap, rx)
        rewritten = estimated or (out_snap is not snap)

        if not rewritten:
            out_text = raw_text
        else:
            if is_wrapped:
                if self.last_snap_text is None:
                    self.last_snap_text = json.dumps(
                        dict(obj, payload=out_snap), separators=(",", ":"), ensure_ascii=False
                    )
                out_text = self.last_snap_text
            else:
                if self.last_push_text is None:
                    self.last_push_text = json.dumps(
                        out_snap, separators=(",", ":"), ensure_ascii=False
                    )
                out_text = self.last_push_text

        if not is_new:
            return out_text, None

        self.latest_out_snap = out_snap
        self.latest_out_fid = out_snap.get("frameId")

        rec = {
            "rx": rx,
            "fid": out_snap.get("frameId"),
            "raw_fid": snap.get("frameId"),
            "cap": snap.get("captureTimestampNs"),
            "state": snap.get("battleState"),
            "raw_frame": snap.get("totalElapsedFrames"),
            "raw_cf": snap.get("currentFrame"),
            "raw_cycle": snap.get("totalFramesInCycle"),
            "cycle_offset": self.clock.cycle_offset,
            "pulse_delta": self.clock.pulse_delta if self.clock.reason == "stepping_pulse" else None,
            "raw_run": snap.get("isRunning"),
            "blocked": snap.get("cursorBlocked"),
            "sent_frame": out_snap.get("totalElapsedFrames"),
            "sent_cf": out_snap.get("currentFrame"),
            "sent_run": out_snap.get("isRunning"),
            "estimated": estimated,
            "reason": self.clock.reason,
            "fault": self.clock.fault,
            "pulses": self.clock.pulse_count,
            "minor_gaps": self.clock.minor_gaps,
        }
        return out_text, rec


# ---- Minimal RFC 6455 asyncio WebSocket transport (stdlib only) ----


class WSClosed(Exception):
    pass


def _xor_mask(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b""
    m = (mask * ((n // 4) + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")


def encode_ws_frame(opcode: int, payload: bytes, mask_client: bool = False) -> bytes:
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    mask_bit = 0x80 if mask_client else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    if mask_client:
        mask = os.urandom(4)
        header.extend(mask)
        body = _xor_mask(payload, mask)
    else:
        body = payload
    return bytes(header) + body


class AsyncWS:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, is_client: bool):
        self.reader = reader
        self.writer = writer
        self.is_client = is_client
        self._write_lock = asyncio.Lock()
        self.closed = False
        self.last_rx_ns = time.perf_counter_ns()
        self.last_pong_ns = self.last_rx_ns
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

    def write_buffer_size(self) -> int:
        transport = self.writer.transport
        return transport.get_write_buffer_size() if transport is not None else 0

    async def send_raw(self, raw_frame: bytes, drain: bool = True):
        if self.closed:
            raise WSClosed()
        async with self._write_lock:
            try:
                self.writer.write(raw_frame)
                if drain:
                    await self.writer.drain()
            except (ConnectionError, OSError) as exc:
                self.closed = True
                raise WSClosed() from exc

    async def send_frame(self, opcode: int, payload: bytes, drain: bool = True):
        await self.send_raw(encode_ws_frame(opcode, payload, mask_client=self.is_client), drain=drain)

    async def send_text(self, text: str, drain: bool = True):
        await self.send_frame(0x1, text.encode("utf-8"), drain=drain)

    async def send_binary(self, data: bytes, drain: bool = True):
        await self.send_frame(0x2, data, drain=drain)

    async def send_ping(self, payload: bytes = b"f07"):
        await self.send_frame(0x9, payload, drain=False)

    async def recv(self):
        """Return (opcode, bytes) for complete text (1) or binary (2) message, or raise WSClosed."""
        frag_opcode = None
        chunks = []
        while True:
            try:
                b1, b2 = await self.reader.readexactly(2)
            except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
                raise WSClosed() from exc

            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            try:
                if length == 126:
                    (length,) = struct.unpack("!H", await self.reader.readexactly(2))
                elif length == 127:
                    (length,) = struct.unpack("!Q", await self.reader.readexactly(8))
                mask = await self.reader.readexactly(4) if masked else b""
                payload = await self.reader.readexactly(length) if length else b""
            except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
                raise WSClosed() from exc

            if masked:
                payload = _xor_mask(payload, mask)

            now_ns = time.perf_counter_ns()
            self.last_rx_ns = now_ns

            if opcode == 0x8:  # Close
                try:
                    await self.send_frame(0x8, payload[:2])
                except Exception:
                    pass
                self.closed = True
                raise WSClosed()
            if opcode == 0x9:  # Ping
                try:
                    await self.send_frame(0xA, payload, drain=False)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # Pong
                self.last_pong_ns = now_ns
                continue

            if opcode != 0x0:
                frag_opcode = opcode
                chunks = [payload]
            else:
                chunks.append(payload)

            if fin:
                return frag_opcode, b"".join(chunks)

    def abort_rst(self):
        """Force immediate TCP RST (SO_LINGER 1,0) to wake a Winsock-wedged peer."""
        self.closed = True
        sock = self.writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
            except OSError:
                pass
        transport = self.writer.transport
        if transport is not None:
            try:
                transport.abort()
            except Exception:
                pass
        try:
            self.writer.close()
        except Exception:
            pass

    async def close(self):
        # A peer close or a failed write only marks the WebSocket protocol closed.
        # The underlying asyncio transport still belongs to this endpoint.
        try:
            if not self.closed:
                await self.send_frame(0x8, struct.pack("!H", 1000), drain=False)
        except WSClosed:
            pass
        finally:
            self.closed = True
            self.writer.close()
        try:
            await asyncio.wait_for(self.writer.wait_closed(), timeout=1.0)
        except (OSError, asyncio.TimeoutError):
            self.writer.transport.abort()


async def ws_connect(host: str, port: int, path: str = "/", timeout: float = 2.0) -> AsyncWS:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    try:
        writer.write(req.encode("ascii"))
        await writer.drain()
        raw_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
        status_line = raw_headers.split(b"\r\n", 1)[0].decode("latin1")
        if status_line.split()[1:2] != ["101"]:
            raise ConnectionError(f"Upstream handshake failed: {status_line}")
        return AsyncWS(reader, writer, is_client=True)
    except (Exception, asyncio.CancelledError):
        writer.close()
        raise


async def ws_accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> AsyncWS:
    raw_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
    lines = raw_headers.decode("latin1").split("\r\n")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    key = headers.get("sec-websocket-key")
    if not key:
        writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        raise ConnectionError("Missing Sec-WebSocket-Key")
    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    )
    writer.write(resp.encode("ascii"))
    await writer.drain()
    return AsyncWS(reader, writer, is_client=False)


class ClientSession:
    def __init__(self, ws: AsyncWS, peer):
        self.ws = ws
        self.peer = peer
        self.last_sent_fid = None
        self.last_sent_ns = 0
        self.last_poll_ns = 0
        self.polled_in_running = False
        self.ping_sent_ns = 0
        self.bp_since_ns = 0
        self.polls_absorbed = 0
        self.polls_replied = 0
        self.bp_drops = 0


class ProxyServer:
    """Persistent upstream Bridge + fan-out server with poll-gated Winsock-wedge recovery.

    - Keeps a single persistent upstream connection & ContinuationClock so a client
      reconnect (even after 99-DP cap) NEVER loses the handoff anchor or frame counter.
    - Locally serves repl-app's 2ms getSnapshot polls from a pre-framed in-memory snapshot
      (<0.1ms latency, zero upstream traffic) to minimize Winsock SO_RCVTIMEO=2ms timeouts.
    - Runs a poll-gated Ping/Pong + backpressure watchdog: only probes when repl-app is
      actively polling getSnapshot (so ruler.rs flushes Pong every 2ms) — zero false RSTs
      during stepping pauses or deploys, while recovering wedged sockets in <1.3s (<2s abort).
    """

    BACKPRESSURE_LIMIT = 16384
    POLL_REPLY_BP_LIMIT = 4096

    def __init__(
        self,
        listen_host="127.0.0.1",
        listen_port=2607,
        upstream_host="127.0.0.1",
        upstream_port=2606,
        handoff_frame=0,
        log_dir=None,
        check_divergence=True,
        auto_resume=False,
        replicator_log=None,
        ping_interval_s=0.0,
        watchdog_timeout_s=0.0,
        smart_watchdog=True,
    ):
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.handoff_frame = handoff_frame
        self.log_dir = Path(log_dir) if log_dir else (ROOT / "F07")
        self.check_divergence = check_divergence
        self.auto_resume = auto_resume
        self.replicator_log = Path(replicator_log) if replicator_log else (self.log_dir / "replicator.log")
        self.ping_interval_s = ping_interval_s
        self.watchdog_timeout_s = watchdog_timeout_s
        self.smart_watchdog = smart_watchdog
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self.server = None
        self.bridge = Bridge(handoff_frame=handoff_frame, check_divergence=check_divergence)
        self.clients: set[ClientSession] = set()
        self.upstream: AsyncWS | None = None
        self.latest_push_text: str | None = None
        self.log_path = None
        self.latest_snap_ws_frame: bytes | None = None
        self.live_state = {"state": None, "sent_frame": None, "rx_ns": 0}
        self._stop = asyncio.Event()
        self._bg_tasks: list[asyncio.Task] = []
        self._log_file = None
        self.rst_recoveries = 0
        self.resumer = None
        self.snapshot_listeners: list = []
        self.unique_frames = 0
        self.recent_frame_times = deque(maxlen=90)
        self.last_event = "等待费用尺连接..."
        self.last_raw_frame = None
        self.last_raw_run = False
        self.last_estimated = False

    def add_snapshot_listener(self, cb):
        if cb not in self.snapshot_listeners:
            self.snapshot_listeners.append(cb)

    def remove_snapshot_listener(self, cb):
        if cb in self.snapshot_listeners:
            self.snapshot_listeners.remove(cb)

    def _log_event(self, event: str, **fields):
        f = self._log_file
        if f is None or f.closed:
            return
        try:
            row = {"rx": time.perf_counter_ns(), "event": event}
            row.update(fields)
            f.write(json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n")
            f.flush()
        except Exception:
            pass

    def status_snapshot(self) -> dict:
        """Thread-safe snapshot of live proxy telemetry for the v2.0 Hub & HUD."""
        now_ns = time.perf_counter_ns()
        times = list(self.recent_frame_times)
        fps = 0.0
        if len(times) >= 2 and (now_ns - times[-1]) < 1_500_000_000:
            span = (times[-1] - times[0]) / NS
            if span > 0:
                fps = (len(times) - 1) / span
        c = self.bridge.clock
        return {
            "upstream_connected": self.upstream is not None and not self.upstream.closed,
            "client_count": len(self.clients),
            "stale": not times or now_ns - times[-1] > 500_000_000,
            "battle_state": self.live_state.get("state") or "offline",
            "raw_frame": self.last_raw_frame,
            "raw_run": self.last_raw_run,
            "sent_frame": self.live_state.get("sent_frame"),
            "estimated": self.last_estimated,
            "anchored": c.anchored,
            "anchor_mode": c.anchor_mode,
            "reason": c.reason,
            "fault": c.fault,
            "pulses": c.pulse_count,
            "minor_gaps": c.minor_gaps,
            "polls_absorbed": sum(cs.polls_absorbed + cs.polls_replied for cs in list(self.clients)),
            "bp_drops": sum(cs.bp_drops for cs in list(self.clients)),
            "rst_recoveries": self.rst_recoveries,
            "auto_resume_enabled": self.auto_resume,
            "resumes_confirmed": self.resumer.resumes_confirmed if self.resumer else 0,
            "fps": round(fps, 1),
            "last_event": self.last_event,
        }

    async def _upstream_loop(self):
        log_path = self.log_dir / datetime.now().strftime("proxy-%Y%m%d-%H%M%S-%f.jsonl")
        self.log_path = log_path
        print(f"[F07] Session log: {log_path.name}", flush=True)
        unique_seen = 0
        was_anchored = False
        warned_down = False

        with log_path.open("w", encoding="utf-8") as log_file:
            self._log_file = log_file
            try:
                while not self._stop.is_set():
                    try:
                        up = await ws_connect(self.upstream_host, self.upstream_port, "/", timeout=2.0)
                        self.upstream = up
                        self._log_event("upstream_connect", host=self.upstream_host, port=self.upstream_port)
                        if warned_down:
                            print(f"[F07] Upstream {self.upstream_host}:{self.upstream_port} reconnected.", flush=True)
                        else:
                            print(f"[F07] Upstream {self.upstream_host}:{self.upstream_port} connected.", flush=True)
                        warned_down = False
                    except Exception as exc:
                        if not warned_down:
                            print(f"[F07] Waiting for upstream {self.upstream_host}:{self.upstream_port}: {exc}", flush=True)
                            warned_down = True
                        try:
                            await asyncio.wait_for(self._stop.wait(), timeout=1.0)
                        except asyncio.TimeoutError:
                            pass
                        continue

                    try:
                        while not self._stop.is_set():
                            # The ruler may be silent in menus. Only reconnect on a stalled battle feed.
                            if self.live_state["state"] in RATES:
                                opcode, data = await asyncio.wait_for(up.recv(), 3.0)
                            else:
                                opcode, data = await up.recv()
                            if opcode == 0x1:
                                rx = time.perf_counter_ns()
                                out_text, rec = self.bridge.process_message(data.decode("utf-8"), rx)
                                if rec is not None:
                                    self.latest_push_text = out_text
                                    if self.server is not None:
                                        snap_reply = json.dumps(
                                            {"type": "snapshot", "payload": self.bridge.latest_out_snap},
                                            separators=(",", ":"), ensure_ascii=False,
                                        )
                                        self.latest_snap_ws_frame = encode_ws_frame(0x1, snap_reply.encode("utf-8"))
                                    self.live_state["state"] = self.bridge.latest_out_snap.get("battleState")
                                    self.live_state["sent_frame"] = self.bridge.latest_out_snap.get("totalElapsedFrames")
                                    self.live_state["rx_ns"] = rx
                                    if self.snapshot_listeners:
                                        snap_copy = dict(self.bridge.latest_out_snap)
                                        snap_copy.update(estimated=rec["estimated"], rawFrame=rec["raw_frame"],
                                                         epoch=self.bridge.epoch, clockFault=rec["fault"])
                                        for cb in list(self.snapshot_listeners):
                                            try:
                                                cb(snap_copy, rx)
                                            except Exception as exc:
                                                self.last_event = f"读取画面失败 {exc}"
                                                self._log_event("callback_error", reason=str(exc))
                                # Broadcast to all connected clients non-blockingly
                                if self.clients:
                                    push_frame = encode_ws_frame(0x1, out_text.encode("utf-8"))
                                    for cs in list(self.clients):
                                        if cs.ws.closed:
                                            continue
                                        if cs.ws.write_buffer_size() <= self.BACKPRESSURE_LIMIT:
                                            try:
                                                await cs.ws.send_raw(push_frame, drain=False)
                                                if self.bridge.latest_out_fid is not None:
                                                    cs.last_sent_fid = self.bridge.latest_out_fid
                                                    cs.last_sent_ns = rx
                                            except WSClosed:
                                                pass
                                        else:
                                            cs.bp_drops += 1
                                if rec is not None:
                                    unique_seen += 1
                                    self.unique_frames = unique_seen
                                    self.recent_frame_times.append(rx)
                                    self.last_raw_frame = rec["raw_frame"]
                                    self.last_raw_run = bool(rec["raw_run"])
                                    self.last_estimated = bool(rec["estimated"])
                                    log_file.write(json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n")
                                    if self.bridge.clock.anchored and not was_anchored:
                                        was_anchored = True
                                        self.last_event = (
                                            f"已接管 ({self.bridge.clock.anchor_mode}) "
                                            f"F{rec['sent_frame']} (原F{rec['raw_frame']})"
                                        )
                                        print(
                                            f"[F07] >>> HANDOFF ENGAGED ({self.bridge.clock.anchor_mode}) "
                                            f"fid={rec['fid']} raw=F{rec['raw_frame']} sent=F{rec['sent_frame']} "
                                            f"bias={self.bridge.clock.bias:+.3f}",
                                            flush=True,
                                        )
                                        log_file.flush()
                                    elif not self.bridge.clock.anchored and was_anchored:
                                        was_anchored = False
                                        self.last_event = f"已复位透传 ({rec['state']})"
                                        print(
                                            f"[F07] <<< Reset to passthrough (state={rec['state']})",
                                            flush=True,
                                        )
                                        log_file.flush()
                                    if rec["fault"]:
                                        self.last_event = f"异常停估: {rec['fault']} @ F{rec['sent_frame']}"
                                        print(
                                            f"[F07] !!! FAULT {rec['fault']} at fid={rec['fid']} "
                                            f"raw=F{rec['raw_frame']} sent=F{rec['sent_frame']}",
                                            flush=True,
                                        )
                                        log_file.flush()
                                    elif unique_seen % 60 == 0:
                                        log_file.flush()
                                        tag = "EST" if rec["estimated"] else "RAW"
                                        polls = sum(c.polls_absorbed + c.polls_replied for c in self.clients)
                                        drops = sum(c.bp_drops for c in self.clients)
                                        print(
                                            f"[F07] [{tag}] {rec['state']:12s} raw=F{rec['raw_frame']} "
                                            f"-> sent=F{rec['sent_frame']} ({rec['reason']}, pulses={rec['pulses']}, "
                                            f"clients={len(self.clients)}, polls_abs={polls}, bp_drop={drops}, rst={self.rst_recoveries})",
                                            flush=True,
                                        )
                            else:
                                for cs in list(self.clients):
                                    if not cs.ws.closed and cs.ws.write_buffer_size() <= self.BACKPRESSURE_LIMIT:
                                        try:
                                            await cs.ws.send_binary(data, drain=False)
                                        except WSClosed:
                                            pass
                    except WSClosed:
                        self._log_event("upstream_disconnect", reason="closed")
                        print("[F07] Upstream connection closed; reconnecting...", flush=True)
                    except asyncio.CancelledError:
                        break
                    except Exception as exc:
                        self._log_event("upstream_disconnect", reason=repr(exc))
                        print(f"[F07] Upstream error: {exc!r}; reconnecting...", flush=True)
                    finally:
                        log_file.flush()
                        if self.upstream is up:
                            self.upstream = None
                        await up.close()
                        if not self._stop.is_set():
                            await asyncio.sleep(0.5)
            finally:
                self._log_file = None

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer = writer.get_extra_info("peername")
        try:
            client = await ws_accept(reader, writer)
        except Exception as exc:
            print(f"[F07] Client handshake failed ({peer}): {exc}", flush=True)
            writer.close()
            return

        cs = ClientSession(client, peer)
        self.clients.add(cs)
        self._log_event("client_connect", peer=str(peer), active=len(self.clients))
        print(f"[F07] Client connected {peer} (active={len(self.clients)})", flush=True)

        # Immediately send latest snapshot on connect so reconnects resume with 0ms lag
        if self.bridge.latest_out_snap is not None:
            try:
                if self.latest_snap_ws_frame is not None:
                    await client.send_raw(self.latest_snap_ws_frame, drain=False)
                else:
                    init_reply = json.dumps(
                        {"type": "snapshot", "payload": self.bridge.latest_out_snap},
                        separators=(",", ":"),
                        ensure_ascii=False,
                    )
                    await client.send_text(init_reply, drain=False)
                cs.last_sent_fid = self.bridge.latest_out_fid
                cs.last_sent_ns = time.perf_counter_ns()
            except WSClosed:
                pass

        async def read_client():
            while True:
                opcode, data = await client.recv()
                if opcode == 0x1:
                    is_get_snap = False
                    try:
                        req = json.loads(data.decode("utf-8"))
                        if isinstance(req, dict) and req.get("type") == "getSnapshot":
                            is_get_snap = True
                    except Exception:
                        pass
                    if is_get_snap:
                        now_ns = time.perf_counter_ns()
                        cs.last_poll_ns = now_ns
                        if self.live_state.get("state") == "1x_running":
                            cs.polled_in_running = True
                        if self.bridge.latest_out_snap is not None:
                            if client.write_buffer_size() <= self.POLL_REPLY_BP_LIMIT:
                                if self.latest_snap_ws_frame is not None:
                                    await client.send_raw(self.latest_snap_ws_frame, drain=False)
                                else:
                                    reply = json.dumps(
                                        {"type": "snapshot", "payload": self.bridge.latest_out_snap},
                                        separators=(",", ":"),
                                        ensure_ascii=False,
                                    )
                                    await client.send_text(reply, drain=False)
                                cs.last_sent_fid = self.bridge.latest_out_fid
                                cs.last_sent_ns = now_ns
                                cs.polls_replied += 1
                            else:
                                cs.polls_absorbed += 1
                        elif self.upstream is not None and not self.upstream.closed:
                            try:
                                await self.upstream.send_frame(opcode, data)
                            except WSClosed:
                                pass
                        continue
                if self.upstream is not None and not self.upstream.closed:
                    try:
                        await self.upstream.send_frame(opcode, data)
                    except WSClosed:
                        pass

        def _trigger_rst(reason: str, now_ns: int):
            self.rst_recoveries += 1
            since_poll_ms = int((now_ns - cs.last_poll_ns) / 1e6) if cs.last_poll_ns else -1
            wb = client.write_buffer_size()
            st = self.live_state.get("state")
            sf = self.live_state.get("sent_frame")
            self.last_event = f"自愈唤醒复刻器 ({reason} #{self.rst_recoveries} @ F{sf})"
            self._log_event(
                "watchdog_rst",
                peer=str(peer),
                reason=reason,
                rst_count=self.rst_recoveries,
                state=st,
                fid=self.bridge.latest_out_fid,
                sent_frame=sf,
                write_buf=wb,
                since_poll_ms=since_poll_ms,
                polls_replied=cs.polls_replied,
                polls_absorbed=cs.polls_absorbed,
                bp_drops=cs.bp_drops,
            )
            print(
                f"[F07] !!! Client {peer} wedged ({reason}, state={st}, wb={wb}, "
                f"since_poll={since_poll_ms}ms, bp_drop={cs.bp_drops}) -> TCP RST (#{self.rst_recoveries})",
                flush=True,
            )
            client.abort_rst()

        async def ping_watchdog():
            # Legacy fixed-interval mode (used when explicitly configured, e.g. in tests)
            if self.ping_interval_s > 0 and self.watchdog_timeout_s > 0:
                battle_timeout_ns = int(self.watchdog_timeout_s * NS)
                idle_timeout_ns = max(battle_timeout_ns, 5 * NS) if self.watchdog_timeout_s >= 0.4 else battle_timeout_ns
                while not client.closed:
                    await asyncio.sleep(self.ping_interval_s)
                    if client.closed:
                        return
                    now_ns = time.perf_counter_ns()
                    silent_ns = now_ns - client.last_rx_ns
                    in_battle = self.live_state.get("state") not in (None, "not_in_battle")
                    limit_ns = battle_timeout_ns if in_battle else idle_timeout_ns
                    if silent_ns > limit_ns:
                        _trigger_rst(f"silent_{int(silent_ns/1e6)}ms", now_ns)
                        return
                    try:
                        await client.send_ping()
                    except WSClosed:
                        return
                return

            if not self.smart_watchdog:
                await asyncio.Event().wait()
                return

            # Poll-gated smart watchdog tailored to OperationReplicator's ruler.rs:
            # ruler.rs ONLY flushes queued Pong frames when waiters > 0 (sending getSnapshot every 2ms).
            # So we only probe when repl-app is actively polling (or went suddenly silent mid-1x_running),
            # yielding ZERO false positives during stepping pauses / deploys / lobby idle.
            while not client.closed:
                await asyncio.sleep(0.05)
                if client.closed:
                    return
                now_ns = time.perf_counter_ns()
                state = self.live_state.get("state")

                # Clear in-flight ping as soon as Pong arrives
                if cs.ping_sent_ns > 0 and client.last_pong_ns >= cs.ping_sent_ns:
                    cs.ping_sent_ns = 0

                if state != "1x_running":
                    cs.polled_in_running = False

                # Guard A: TCP send buffer continuously non-empty (client stopped draining)
                if client.write_buffer_size() > 0:
                    if cs.bp_since_ns == 0:
                        cs.bp_since_ns = now_ns
                    elif (now_ns - cs.bp_since_ns) >= 600_000_000:
                        _trigger_rst("bp_stuck", now_ns)
                        return
                else:
                    cs.bp_since_ns = 0

                actively_polling = cs.last_poll_ns > 0 and (now_ns - cs.last_poll_ns) < 150_000_000

                # Guard B: Actively polling getSnapshot (so ruler.rs flushes every 2ms) yet no Pong -> socket.read() wedged!
                if actively_polling:
                    if cs.ping_sent_ns == 0 and (now_ns - client.last_pong_ns) >= 250_000_000:
                        try:
                            await client.send_ping()
                            cs.ping_sent_ns = now_ns
                        except WSClosed:
                            return
                    elif cs.ping_sent_ns > 0 and (now_ns - cs.ping_sent_ns) >= 450_000_000:
                        _trigger_rst("poll_no_pong", now_ns)
                        return
                else:
                    # Guard C: Was actively polling during 1x_running and suddenly went totally silent -> pump() hung!
                    if state == "1x_running" and cs.polled_in_running:
                        if cs.ping_sent_ns == 0:
                            try:
                                await client.send_ping()
                                cs.ping_sent_ns = now_ns
                            except WSClosed:
                                return
                        elif (now_ns - cs.ping_sent_ns) >= 600_000_000:
                            _trigger_rst("run_silent", now_ns)
                            return
                    else:
                        # Idle / stepping gap / deploy (waiters == 0): clear any pending ping so we never false-RST
                        cs.ping_sent_ns = 0

        t_read = asyncio.create_task(read_client())
        t_wd = asyncio.create_task(ping_watchdog())
        try:
            done, pending = await asyncio.wait({t_read, t_wd}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, WSClosed):
                    print(f"[F07] Client error ({peer}): {exc!r}", flush=True)
        finally:
            self.clients.discard(cs)
            await client.close()
            self._log_event(
                "client_disconnect",
                peer=str(peer),
                polls_replied=cs.polls_replied,
                polls_absorbed=cs.polls_absorbed,
                bp_drops=cs.bp_drops,
            )
            print(
                f"[F07] Client disconnected {peer} (polls_replied={cs.polls_replied}, polls_abs={cs.polls_absorbed}, bp_drop={cs.bp_drops})",
                flush=True,
            )

    async def start(self):
        self._stop.clear()
        if self.listen_port is not None:
            self.server = await asyncio.start_server(
                self.handle_client, self.listen_host, self.listen_port
            )
        self._bg_tasks.append(asyncio.create_task(self._upstream_loop()))
        if self.auto_resume:
            from f07_resume import AutoResumer
            self.resumer = AutoResumer(self.replicator_log)
            print(self.resumer.startup_banner(), flush=True)
            self._bg_tasks.append(asyncio.create_task(self.resumer.run(self.live_state)))
        mode_str = "AUTO" if self.handoff_frame == 0 else f"F{self.handoff_frame}"
        wd_str = f"{int(self.watchdog_timeout_s*1000)}ms" if (self.ping_interval_s > 0 and self.watchdog_timeout_s > 0) else ("smart" if self.smart_watchdog else "off")
        if self.server is None:
            self.last_event = "等待费用尺画面"
            return
        self.last_event = f"代理已监听 {self.listen_port} ({mode_str})"
        print(
            f"[F07] Listening ws://{self.listen_host}:{self.listen_port}/ "
            f"-> upstream ws://{self.upstream_host}:{self.upstream_port}/ "
            f"(handoff={mode_str}, watchdog={wd_str})",
            flush=True,
        )
        return self.server

    async def stop(self):
        self._stop.set()
        if self.server is not None:
            self.server.close()
        for cs in list(self.clients):
            await cs.ws.close()
        if self.upstream is not None:
            await self.upstream.close()
        for t in self._bg_tasks:
            t.cancel()
        await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def serve_forever(self):
        await self.start()
        try:
            async with self.server:
                await self.server.serve_forever()
        finally:
            await self.stop()


def replay_check(archive_path=ARCHIVE, handoff_frame=0):
    bridge = Bridge(handoff_frame=handoff_frame)
    milestones = {}
    first_4923 = None
    with Path(archive_path).open(encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            if row.get("kind") != "live":
                continue
            s = row["snapshot"]
            out, est, is_new = bridge.process_snapshot(s, row["rx_ns"])
            fid = s["frameId"]
            if fid in (42432, 42542, 42544, 42566, 44307):
                milestones[fid] = (s["totalElapsedFrames"], out["totalElapsedFrames"], out["isRunning"], out["currentFrame"], est, bridge.clock.fault)
            if first_4923 is None and out["totalElapsedFrames"] >= 4923 and out["isRunning"]:
                first_4923 = (fid, s["totalElapsedFrames"], out["totalElapsedFrames"], out["currentFrame"], est)
    for fid, info in sorted(milestones.items()):
        print(f"fid={fid}: raw=F{info[0]} -> sent=F{info[1]} run={info[2]} cf={info[3]} est={info[4]} fault={info[5]!r}")
    print("first >= F4923:", first_4923, "anchor_mode:", bridge.clock.anchor_mode)
    assert first_4923 is not None, "Did not reach F4923!"
    assert milestones[42544][1] < 3970, f"Did not sidestep F3960->3979 jump: {milestones[42544]}"
    assert milestones[42566][2] is True and milestones[42566][3] is not None, "Did not stay valid after cap!"
    assert abs(milestones[44307][1] - 4923) <= 1, f"Unexpected at 44307: {milestones[44307]}"
    print("REPLAY CHECK PASSED")


def summarize_log(log_path=None):
    f07_dir = ROOT / "F07"
    if log_path is None:
        logs = sorted(f07_dir.glob("proxy-*.jsonl"))
        if not logs:
            print("[F07] No proxy-*.jsonl logs found in F07/")
            return
        log_path = logs[-1]
    else:
        log_path = Path(log_path)

    all_rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = [r for r in all_rows if "fid" in r]
    events = [r for r in all_rows if "event" in r]
    if not rows:
        print(f"[F07] Empty log: {log_path} (events={len(events)})")
        return

    first_est = next((r for r in rows if r.get("estimated")), None)
    handoff_fid = first_est["fid"] if first_est else None
    first_invalid = next(
        (
            r for r in rows
            if (handoff_fid is not None and r["fid"] >= handoff_fid and not r.get("raw_run") and r.get("state") in RUNNING_STATES)
        ),
        None,
    )
    faults = sorted({r["fault"] for r in rows if r.get("fault")})
    max_raw = max((r.get("raw_frame") or 0) for r in rows)
    max_sent = max((r.get("sent_frame") or 0) for r in rows)
    max_pulses = max((r.get("pulses") or 0) for r in rows)
    max_gaps = max((r.get("minor_gaps") or 0) for r in rows)

    print(f"=== F07 Proxy Report: {log_path.name} ({len(rows)} unique frames, {len(events)} events) ===")
    print(f"  raw frame range : {rows[0].get('raw_frame')} .. {max_raw}")
    print(f"  sent frame range: {rows[0].get('sent_frame')} .. {max_sent}")
    print(f"  first handoff   : {first_est}")
    print(f"  first raw invalid after handoff: {first_invalid}")
    print(f"  stepping pulses : {max_pulses}, minor_gaps (>150ms): {max_gaps}, faults: {faults}")
    if events:
        print(f"  events (last 10 of {len(events)}):")
        for ev in events[-10:]:
            print("   ", ev)

    rep_log = f07_dir / "replicator.log"
    if rep_log.exists() and rep_log.stat().st_size > 0:
        lines = rep_log.read_text(encoding="utf-8", errors="replace").splitlines()
        print(f"=== F07/replicator.log (last 25 of {len(lines)} lines) ===")
        for line in lines[-25:]:
            print(" ", line)


def main():
    ap = argparse.ArgumentParser(description="F07 CostBarRuler WebSocket continuation proxy")
    ap.add_argument("--listen-port", type=int, default=2607)
    ap.add_argument("--upstream-port", type=int, default=2606)
    ap.add_argument("--handoff-frame", type=int, default=0, help="0 = universal auto (jump+cap), >0 = fixed pre-handoff frame")
    ap.add_argument("--auto-resume", action="store_true", help="Auto-press ReleasePause after replicator confirms final action (requires Admin)")
    ap.add_argument("--replicator-log", type=Path, default=None, help="Path to F07/replicator.log for --auto-resume")
    ap.add_argument("--test", action="store_true", help="Run offline replay check on 114631")
    ap.add_argument("--report", nargs="?", const="", default=None, help="Summarize latest (or given) F07 proxy log")
    args = ap.parse_args()
    if args.test:
        replay_check(handoff_frame=args.handoff_frame)
    elif args.report is not None:
        summarize_log(args.report or None)
    else:
        srv = ProxyServer(
            listen_port=args.listen_port,
            upstream_port=args.upstream_port,
            handoff_frame=args.handoff_frame,
            auto_resume=args.auto_resume,
            replicator_log=args.replicator_log,
        )
        try:
            asyncio.run(srv.serve_forever())
        except KeyboardInterrupt:
            print("[F07] Stopped.", flush=True)


if __name__ == "__main__":
    main()
