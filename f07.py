"""F07 local WebSocket frame-continuation proxy (2606 -> 2607).

Pure Python 3.10 stdlib (no Anaconda/Tornado dependency).
- Transparently forwards CostBarRuler frames before handoff (default F3900 for 6-2).
- After handoff (or automatic fallback if 99-cost invalidation happens earlier/later),
  continues logical frame counting from captureTimestampNs + battleState.
- Freezes on paused states and handles AFA 30ms stepping pulses cleanly (+1 frame per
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
from statistics import median

ROOT = Path(__file__).resolve().parent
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
FALLBACK_INVALID_NS = 120_000_000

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
    if (
        type(ref) is int
        and ref >= 0
        and snap.get("isRunning") is True
        and snap.get("cursorBlocked") is False
        and type(cf) is int
        and 0 <= cf < 30
    ):
        return ref
    return None


@dataclass
class PulseState:
    start_cap: int
    start_frame: int


class ContinuationClock:
    """Practical causal clock for live OperationReplicator proxying."""

    def __init__(self, handoff_frame=3900, check_divergence=True):
        self.handoff_frame = handoff_frame
        self.check_divergence = check_divergence
        self.reset()

    def reset(self):
        self.marks = deque(maxlen=45)
        self.intervals = deque(maxlen=60)
        self.prev_fid = None
        self.prev_cap = None
        self.prev_rx = None
        self.prev_state = None
        self.last_ref = None
        self.last_mark_cap = None
        self.last_clean = None          # (cap, rx, ref)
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

            if state == "1x_running" and ref is not None:
                self.invalid_since_cap = None
                self.last_clean = (cap, rx, ref)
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

                # Primary trigger: pre-handoff before known 99-cost cap jump (F3900 for 6-2)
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
                # Automatic fallback: cost bar went invalid while running and not cursorBlocked
                if (
                    state in RUNNING_STATES
                    and snap.get("cursorBlocked") is False
                    and ref is None
                    and self.last_clean is not None
                    and self.last_clean[2] >= 600
                    and (cap - self.last_clean[0]) <= 3_000_000_000
                ):
                    if self.invalid_since_cap is None:
                        self.invalid_since_cap = cap
                    elif cap - self.invalid_since_cap >= FALLBACK_INVALID_NS:
                        c_cap, c_rx, c_ref = self.last_clean
                        self._engage_anchor(c_cap, c_rx, c_ref, "auto_cap")
                        # Catch up from last clean sighting to current capture timestamp
                        dt_ns = max(0, cap - c_cap)
                        rate = RATES.get(state, 1.0)
                        self.value += dt_ns * FPS / NS * rate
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

        u = RATES.get(self.prev_state, 0.0)
        v = RATES[state]
        prev_was_paused = self.prev_state in PAUSED_STATES
        prev_was_running = self.prev_state in RUNNING_STATES

        # Integrate capture time delta using state midpoint
        self.value += dc * FPS / NS * (u + v) * 0.5

        if prev_was_paused and state in RUNNING_STATES:
            self.pulse = PulseState(start_cap=self.prev_cap, start_frame=self.reported)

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
                # Completed AFA 30ms single-frame pulse: advance by exactly +1 frame
                frame = self.pulse.start_frame + 1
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

        self.reported = frame
        if state in RUNNING_STATES:
            self.reason = "continuing" if self.minor_gaps == 0 else "continuing_with_gaps"
        self.prev_fid, self.prev_cap, self.prev_rx, self.prev_state = fid, cap, rx, state
        return self.reported


class Bridge:
    """Translates CostBarRuler WebSocket messages with zero overhead on duplicate polls."""

    def __init__(self, handoff_frame=3900, check_divergence=True):
        self.clock = ContinuationClock(handoff_frame=handoff_frame, check_divergence=check_divergence)
        self.last_key = None
        self.last_estimated = False
        self.last_frame = None
        self.last_payload = None
        self.last_push_text = None
        self.last_snap_text = None
        self.latest_out_snap = None
        self.latest_out_fid = None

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

    def process_snapshot(self, snap, rx):
        """Process a snapshot dict. Returns (out_snap, estimated, is_new_fid)."""
        fid = snap.get("frameId")
        cap = snap.get("captureTimestampNs")
        key = (fid, cap)
        if key == self.last_key:
            if self.last_estimated:
                return self.last_payload, True, False
            return snap, False, False

        est_frame = self.clock.step(snap, rx)
        self.last_key = key
        self.last_push_text = None
        self.last_snap_text = None

        if est_frame is not None and snap.get("cursorBlocked") is False:
            out = self._rewrite_snapshot(snap, est_frame)
            self.last_estimated = True
            self.last_frame = est_frame
            self.last_payload = out
            return out, True, True

        self.last_estimated = False
        self.last_frame = snap.get("totalElapsedFrames")
        self.last_payload = None
        return snap, False, True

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

        if not estimated:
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
        self.latest_out_fid = snap.get("frameId")

        rec = {
            "rx": rx,
            "fid": snap.get("frameId"),
            "cap": snap.get("captureTimestampNs"),
            "state": snap.get("battleState"),
            "raw_frame": snap.get("totalElapsedFrames"),
            "raw_cf": snap.get("currentFrame"),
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


class AsyncWS:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, is_client: bool):
        self.reader = reader
        self.writer = writer
        self.is_client = is_client
        self._write_lock = asyncio.Lock()
        self.closed = False
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

    def write_buffer_size(self) -> int:
        transport = self.writer.transport
        return transport.get_write_buffer_size() if transport is not None else 0

    async def send_frame(self, opcode: int, payload: bytes, drain: bool = True):
        if self.closed:
            raise WSClosed()
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        length = len(payload)
        mask_bit = 0x80 if self.is_client else 0x00
        if length < 126:
            header.append(mask_bit | length)
        elif length < 65536:
            header.append(mask_bit | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(mask_bit | 127)
            header.extend(struct.pack("!Q", length))
        if self.is_client:
            mask = os.urandom(4)
            header.extend(mask)
            body = _xor_mask(payload, mask)
        else:
            body = payload
        async with self._write_lock:
            try:
                self.writer.write(bytes(header) + body)
                if drain:
                    await self.writer.drain()
            except (ConnectionError, OSError) as exc:
                self.closed = True
                raise WSClosed() from exc

    async def send_text(self, text: str, drain: bool = True):
        await self.send_frame(0x1, text.encode("utf-8"), drain=drain)

    async def send_binary(self, data: bytes, drain: bool = True):
        await self.send_frame(0x2, data, drain=drain)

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

            if opcode == 0x8:  # Close
                try:
                    await self.send_frame(0x8, payload[:2])
                except Exception:
                    pass
                self.closed = True
                raise WSClosed()
            if opcode == 0x9:  # Ping
                try:
                    await self.send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # Pong
                continue

            if opcode != 0x0:
                frag_opcode = opcode
                chunks = [payload]
            else:
                chunks.append(payload)

            if fin:
                return frag_opcode, b"".join(chunks)

    async def close(self):
        if self.closed:
            return
        try:
            await self.send_frame(0x8, struct.pack("!H", 1000))
        except Exception:
            pass
        self.closed = True
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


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
    writer.write(req.encode("ascii"))
    await writer.drain()
    raw_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    status_line = raw_headers.split(b"\r\n", 1)[0].decode("latin1")
    if "101" not in status_line:
        writer.close()
        raise ConnectionError(f"Upstream handshake failed: {status_line}")
    return AsyncWS(reader, writer, is_client=True)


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


class ProxyServer:
    def __init__(
        self,
        listen_host="127.0.0.1",
        listen_port=2607,
        upstream_host="127.0.0.1",
        upstream_port=2606,
        handoff_frame=3900,
        log_dir=None,
        check_divergence=True,
    ):
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.handoff_frame = handoff_frame
        self.log_dir = Path(log_dir) if log_dir else (ROOT / "F07")
        self.check_divergence = check_divergence
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.server = None

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer = writer.get_extra_info("peername")
        client = None
        upstream = None
        try:
            client = await ws_accept(reader, writer)
        except Exception as exc:
            print(f"[F07] Client handshake failed ({peer}): {exc}", flush=True)
            writer.close()
            return

        try:
            upstream = await ws_connect(self.upstream_host, self.upstream_port, "/", timeout=2.0)
        except Exception as exc:
            print(
                f"[F07] Upstream {self.upstream_host}:{self.upstream_port} unavailable: {exc}",
                flush=True,
            )
            await client.close()
            return

        bridge = Bridge(
            handoff_frame=self.handoff_frame, check_divergence=self.check_divergence
        )
        log_path = self.log_dir / datetime.now().strftime("proxy-%Y%m%d-%H%M%S-%f.jsonl")
        print(f"[F07] Client connected {peer} -> log: {log_path.name}", flush=True)

        unique_seen = 0
        was_anchored = False
        last_sent_fid = None
        last_sent_ns = 0
        polls_absorbed = 0
        polls_replied = 0
        drops_backpressure = 0
        BACKPRESSURE_LIMIT = 16384

        with log_path.open("w", encoding="utf-8") as log_file:

            async def upstream_to_client():
                nonlocal unique_seen, was_anchored, last_sent_fid, last_sent_ns, drops_backpressure
                while True:
                    opcode, data = await upstream.recv()
                    if opcode == 0x1:
                        rx = time.perf_counter_ns()
                        out_text, rec = bridge.process_message(data.decode("utf-8"), rx)
                        # Non-blocking backpressure guard: never let slow client wedge upstream reader
                        if client.write_buffer_size() <= BACKPRESSURE_LIMIT:
                            await client.send_text(out_text, drain=False)
                            if bridge.latest_out_fid is not None:
                                last_sent_fid = bridge.latest_out_fid
                                last_sent_ns = rx
                        else:
                            drops_backpressure += 1
                        if rec is not None:
                            unique_seen += 1
                            log_file.write(json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n")
                            if bridge.clock.anchored and not was_anchored:
                                was_anchored = True
                                print(
                                    f"[F07] >>> HANDOFF ENGAGED ({bridge.clock.anchor_mode}) "
                                    f"fid={rec['fid']} raw=F{rec['raw_frame']} sent=F{rec['sent_frame']} "
                                    f"bias={bridge.clock.bias:+.3f}",
                                    flush=True,
                                )
                                log_file.flush()
                            elif not bridge.clock.anchored and was_anchored:
                                was_anchored = False
                                print(
                                    f"[F07] <<< Reset to passthrough (state={rec['state']})",
                                    flush=True,
                                )
                                log_file.flush()
                            if rec["fault"]:
                                print(
                                    f"[F07] !!! FAULT {rec['fault']} at fid={rec['fid']} "
                                    f"raw=F{rec['raw_frame']} sent=F{rec['sent_frame']}",
                                    flush=True,
                                )
                                log_file.flush()
                            elif unique_seen % 60 == 0:
                                log_file.flush()
                                tag = "EST" if rec["estimated"] else "RAW"
                                print(
                                    f"[F07] [{tag}] {rec['state']:12s} raw=F{rec['raw_frame']} "
                                    f"-> sent=F{rec['sent_frame']} ({rec['reason']}, pulses={rec['pulses']}, "
                                    f"polls_abs={polls_absorbed}, bp_drop={drops_backpressure})",
                                    flush=True,
                                )
                    else:
                        await client.send_binary(data, drain=False)

            async def client_to_upstream():
                nonlocal last_sent_fid, last_sent_ns, polls_absorbed, polls_replied
                while True:
                    opcode, data = await client.recv()
                    # Absorb repl-app's 2ms getSnapshot polling locally to prevent
                    # upstream flooding and TCP full-duplex backpressure deadlocks.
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
                            if bridge.latest_out_snap is not None:
                                need_reply = (
                                    bridge.latest_out_fid != last_sent_fid
                                    or (now_ns - last_sent_ns) >= 50_000_000
                                )
                                if need_reply and client.write_buffer_size() <= BACKPRESSURE_LIMIT:
                                    reply = json.dumps(
                                        {"type": "snapshot", "payload": bridge.latest_out_snap},
                                        separators=(",", ":"),
                                        ensure_ascii=False,
                                    )
                                    await client.send_text(reply, drain=False)
                                    last_sent_fid = bridge.latest_out_fid
                                    last_sent_ns = now_ns
                                    polls_replied += 1
                                else:
                                    polls_absorbed += 1
                            else:
                                # No cached snapshot yet -> let first getSnapshot reach upstream
                                await upstream.send_frame(opcode, data)
                            continue
                    await upstream.send_frame(opcode, data)

            t1 = asyncio.create_task(upstream_to_client())
            t2 = asyncio.create_task(client_to_upstream())
            try:
                done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    exc = task.exception()
                    if exc is not None and not isinstance(exc, WSClosed):
                        print(f"[F07] Session error: {exc!r}", flush=True)
            finally:
                log_file.flush()
                await client.close()
                await upstream.close()
                print(f"[F07] Client disconnected {peer} (unique frames={unique_seen})", flush=True)

    async def start(self):
        self.server = await asyncio.start_server(
            self.handle_client, self.listen_host, self.listen_port
        )
        print(
            f"[F07] Listening ws://{self.listen_host}:{self.listen_port}/ "
            f"-> upstream ws://{self.upstream_host}:{self.upstream_port}/ "
            f"(handoff=F{self.handoff_frame})",
            flush=True,
        )
        return self.server

    async def serve_forever(self):
        await self.start()
        async with self.server:
            await self.server.serve_forever()


def replay_check(archive_path=ARCHIVE, handoff_frame=3900):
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
    print("first >= F4923:", first_4923)
    assert first_4923 is not None, "Did not reach F4923!"
    assert milestones[42544][1] < 3970, f"Did not sidestep F3960->3979 jump: {milestones[42544]}"
    assert milestones[42566][2] is True and milestones[42566][3] is not None, "Did not stay valid after cap!"
    assert milestones[44307][1] == 4923 and milestones[44307][3] == 3, f"Unexpected at 44307: {milestones[44307]}"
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

    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows:
        print(f"[F07] Empty log: {log_path}")
        return

    first_est = next((r for r in rows if r.get("estimated")), None)
    first_invalid = next(
        (r for r in rows if (r.get("raw_frame") or 0) >= 3900 and not r.get("raw_run")), None
    )
    first_4923 = next((r for r in rows if (r.get("sent_frame") or 0) >= 4923), None)
    faults = sorted({r["fault"] for r in rows if r.get("fault")})
    max_raw = max((r.get("raw_frame") or 0) for r in rows)
    max_sent = max((r.get("sent_frame") or 0) for r in rows)
    max_pulses = max((r.get("pulses") or 0) for r in rows)
    max_gaps = max((r.get("minor_gaps") or 0) for r in rows)

    print(f"=== F07 Proxy Report: {log_path.name} ({len(rows)} unique frames) ===")
    print(f"  raw frame range : {rows[0].get('raw_frame')} .. {max_raw}")
    print(f"  sent frame range: {rows[0].get('sent_frame')} .. {max_sent}")
    print(f"  first handoff   : {first_est}")
    print(f"  first raw invalid >=3900: {first_invalid}")
    print(f"  first sent >=4923: {first_4923}")
    print(f"  stepping pulses : {max_pulses}, minor_gaps (>150ms): {max_gaps}, faults: {faults}")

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
    ap.add_argument("--handoff-frame", type=int, default=3900)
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
        )
        try:
            asyncio.run(srv.serve_forever())
        except KeyboardInterrupt:
            print("[F07] Stopped.", flush=True)


if __name__ == "__main__":
    main()
