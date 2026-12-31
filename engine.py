"""F01/F02. All times are integer ns until integrated. No game input or network."""
import bisect
import csv
import json
import math
from collections import defaultdict
from pathlib import Path

SPEED = {"1x_running": 1., "2x_running": 2., "0.2x_running": .2,
         "1x_paused": 0., "2x_paused": 0., "0.2x_paused": 0.}
FPS = 30
SAFE_END = 3850   # 6-2 two-operator plan only, exclude the cap transition
NEAR = 3750
NS = 10**9
GAP = 150_000_000
WINDOWS = (150, 300, 600, 900, 943, 1200, 1800, 2700, 3600)
CLOCKS = ("A", "B", "C")


def save_csv(file, rows, fields=None):
    with Path(file).open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.DictWriter(f, fieldnames=fields or list(rows[0]))
        out.writeheader()
        out.writerows(rows)


def usable(s):
    return (s.get("isRunning") is True and s.get("currentFrame") is not None
            and s.get("cursorBlocked") is False
            and isinstance(s.get("totalElapsedFrames"), int))


def valid_sample(s):
    return all(isinstance(s.get(k), int) for k in
               ("frameId", "captureTimestampNs", "totalElapsedFrames"))


class Clocks:
    """A = arrival left edge, B = capture left edge, C = capture midpoint.
    No reference counters enter the integration. Unknown intervals are flagged.
    """
    def __init__(self):
        self.prev = None
        self.values = [0., 0., 0.]
        self.unknown = self.gaps = self.switches = self.paused = 0
        self.bad = self.transport = self.missing = 0

    def tick(self, rx, cap, state, fid):
        speed = SPEED.get(state)
        if self.prev is not None:
            old_rx, old_cap, v, old_id = self.prev
            if fid <= old_id or cap < old_cap or rx < old_rx:
                raise ValueError("采集序号或时钟回退，请分局重测")
            dc, dr = cap - old_cap, rx - old_rx
            self.missing += fid - old_id - 1
            self.transport += int(dr > GAP)
            self.gaps += int(dc > GAP)
            if v is None or speed is None or dc > GAP or dc <= 0:
                self.unknown += max(dc, 0)
                self.bad += 1
            else:
                self.values[0] += dr * v * FPS / NS
                self.values[1] += dc * v * FPS / NS
                self.values[2] += dc * (v + speed) * 0.5 * FPS / NS
                self.switches += int(speed != v)
                if v == speed == 0:
                    self.paused += dc
        self.prev = rx, cap, speed, fid
        return self.values.copy()


class Tracker:
    def __init__(self):
        self.clock = Clocks()
        self.last_change = self.invalid_start = self.anchor = self.fault = None
        self.last_ref = self.last_state = None
        self.last_ok = None
        self.last_id = -1
        self.events = []
        self.start = None
        self.rejected = self.duplicates = 0
        self.jump = self.stale = 0

    def add(self, rx, s, line=0):
        if not valid_sample(s):
            self.rejected += 1
            return
        fid, t = s["frameId"], s["captureTimestampNs"]
        if fid == self.last_id:
            self.duplicates += 1
            return
        self.last_id = fid
        if self.start is None:
            self.start = t
        state = s.get("battleState") or "unknown"
        ref = s["totalElapsedFrames"]
        ok = usable(s)
        c = self.clock
        vals = c.tick(rx, t, state, fid)
        debug = s.get("timingDebug") or {}
        dt = (t-self.start)/NS
        def event(kind, info=""):
            self.events.append(dict(sec=round(dt, 6), frame_id=fid, ref=ref,
                                    kind=kind, info=info, raw_line=line))
        if state != self.last_state:
            event("状态", state)
        if self.last_ok != ok:
            event("费用读数恢复" if ok else "费用读数无效", str(s.get("rawPixelWidth")))
        if self.last_ref is not None and ref != self.last_ref:
            if ref < self.last_ref:
                raise ValueError("累计帧回退，跨战斗或费用尺被重置")
            if ref - self.last_ref >= 3:
                self.jump += 1
                event("参考帧跳变", f"+{ref-self.last_ref}")
        running = state == "1x_running"
        if not running or state != self.last_state or ref != self.last_ref:
            self.last_change = t
        if running and not ok and not s.get("cursorBlocked"):
            if self.invalid_start is None:
                self.invalid_start = t
        else:
            self.invalid_start = None
        stuck = running and t-self.last_change >= 250_000_000
        invalid = self.invalid_start is not None and t-self.invalid_start >= 150_000_000
        if (stuck or invalid) and not self.stale:
            event("持续无效" if invalid else "累计帧停滞", state)
        self.stale = int(stuck or invalid)
        if self.fault is None and self.stale and ref >= 3600 and not s.get("cursorBlocked"):
            self.fault = fid
            event("疑似满费失效，需看图")
        self.last_ref, self.last_state, self.last_ok = ref, state, ok
        if ok and running and self.anchor is None and NEAR <= ref <= NEAR+5:
            self.anchor = (ref, vals, c.bad)
            event("续计起点")
        est = None
        uncertain = False
        if self.anchor:
            f, base, bad = self.anchor
            est = f + vals[2] - base[2]
            uncertain = bad != c.bad
        return dict(rx_ns=rx, capture_ns=t, sec=round(dt, 6), frame_id=fid,
                    state=state, ref=ref, ok=int(ok), raw_width=s.get("rawPixelWidth"),
                    cycle=s.get("currentFrame"), blocked=s.get("cursorBlocked"),
                    advance=debug.get("advancedFrames"), match_px=debug.get("matchErrorPx"),
                    drop=s.get("droppedSincePrevious"), capture_us=s.get("captureDurationUs"),
                    **dict(zip(CLOCKS, vals)), switches=c.switches, pause_ns=c.paused,
                    unknown_ns=c.unknown, bad=c.bad, gaps=c.gaps, missing=c.missing,
                    transport=c.transport, jumps=self.jump, near_C=est,
                    uncertain=int(uncertain), raw_line=line)


def compare(rows):
    # Reference used only for endpoint selection and scoring. No in-window correction.
    clean = [r for r in rows if r["ok"] and r["state"] in SPEED and 0 <= r["ref"] <= SAFE_END]
    refs = [r["ref"] for r in clean]
    starts = set()
    last = -30
    for i, r in enumerate(clean):
        if r["ref"] - last >= 30:
            starts.add(i)
            last = r["ref"]
    for f in (1100, 2810):
        i = bisect.bisect_left(refs, f)
        if i < len(refs) and refs[i] == f:
            starts.add(i)
    for i in sorted(starts):
        a = clean[i]
        for span in WINDOWS:
            j = bisect.bisect_left(refs, refs[i]+span)
            if j >= len(refs):
                break
            b = clean[j]
            if b["ref"] != a["ref"] + span:
                continue
            group = "连续运行"
            if a["switches"] != b["switches"] or a["pause_ns"] != b["pause_ns"]:
                group = "含切换或暂停"
            elif a["state"] != "1x_running":
                group = "其他倍速"
            if b["bad"] != a["bad"] or b["transport"] != a["transport"]:
                group = "不确定"
            yield dict(start=a["ref"], end=b["ref"], span=span, group=group,
                       elapsed_s=round(b["sec"]-a["sec"], 5),
                       missing=b["missing"]-a["missing"], jumps=b["jumps"]-a["jumps"],
                       unknown_ms=round((b["unknown_ns"]-a["unknown_ns"])/1e6, 3),
                       **{k: round(b[k]-a[k]-span, 6) for k in CLOCKS})


def summarize(windows):
    groups = defaultdict(list)
    for w in windows:
        for k in CLOCKS:
            groups[w["group"], w["span"], k].append(w[k])
    for (group, span, clock), errors in sorted(groups.items()):
        absolute = sorted(map(abs, errors))
        n = len(errors)
        bias = sum(errors)/n
        yield dict(group=group, span=span, clock=clock, n=n, bias=round(bias, 4),
                   mae=round(sum(absolute)/n, 4), p95=absolute[math.ceil(.95*n)-1],
                   maximum=absolute[-1], drift_per_game_min=round(bias*1800/span, 4))


def pauses(rows):
    start = end = None
    for r in rows:
        if r["state"] == "1x_paused" and r["ok"] and r["ref"] <= SAFE_END:
            if start is None:
                start = r
            elif end and r["capture_ns"]-end["capture_ns"] > 500_000_000:
                start = r
            if end and start != r and end["ref"] != r["ref"]:
                yield dict(sec=r["sec"], start=end["ref"], end=r["ref"],
                           delta=r["ref"]-end["ref"], uncertain=int(r["bad"] != end["bad"]),
                           **{k: round(r[k]-end[k], 4) for k in CLOCKS})
            end = r
        elif r["state"] not in ("1x_running", "1x_paused"):
            start = end = None


def replay(folder):
    from report import write_report
    folder = Path(folder)
    t, rows = Tracker(), []
    with (folder/"raw_snapshots.jsonl").open(encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                if not line.endswith("\n"):
                    t.rejected += 1
                    break
                raise
            if data.get("kind") != "live":
                continue
            r = t.add(data["rx_ns"], data["snapshot"], i)
            if r:
                rows.append(r)
    if not rows:
        raise ValueError("没有可分析的实时样本")
    windows = list(compare(rows))
    stats = list(summarize(windows))
    pulses = list(pauses(rows))
    save_csv(folder/"frame_samples.csv", rows)
    save_csv(folder/"events.csv", t.events)
    save_csv(folder/"clock_comparison.csv", windows,
             "start end span group elapsed_s missing jumps unknown_ms A B C".split())
    save_csv(folder/"summary.csv", stats,
             "group span clock n bias mae p95 maximum drift_per_game_min".split())
    save_csv(folder/"pulse_candidates.csv", pulses, "sec start end delta uncertain A B C".split())
    write_report(folder, rows, t, windows, stats, pulses)
    return t, stats
