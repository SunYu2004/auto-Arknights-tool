"""Read-only audit of existing sessions. Alignment uses frame IDs, not rounded log times."""
import csv
import datetime as dt
import json
from pathlib import Path
import re

TIMEOUT = re.compile(r"等待帧超时诊断.*?frame_id=Some\((\d+)\).*?isRunning=(\w+).*?elapsed=(\d+)")
FIELDS = "frame_id ref ruler_ok matched new_2s good_2s max_interval_ms end_ref coverage_ms".split()


def archive(log, root):
    content = log.read_bytes()
    if not content:
        raise ValueError("复刻器日志为空")
    folder = root/dt.datetime.now().strftime("baseline-%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    (folder/"replicator.log").write_bytes(content)
    info = {"profile":"baseline", "mode":"log-copy", "saved_at":dt.datetime.now().astimezone().isoformat(),
            "timeouts":TIMEOUT.findall(content.decode("utf8",errors="replace"))}
    (folder/"metadata.json").write_text(json.dumps(info,indent=2),encoding="utf8")
    return folder


def align(log, rows):
    result = []
    for fid, ok, ref in TIMEOUT.findall(log):
        row = dict.fromkeys(FIELDS)
        row.update(frame_id=int(fid), ref=int(ref), ruler_ok=ok, matched=False)
        result.append(row)
        found = next((i for i,r in enumerate(rows) if int(r["frame_id"]) == int(fid)
                      and int(r["ref"]) == int(ref)), None)
        if found is None:
            continue
        start = int(rows[found]["rx_ns"])
        window = [r for r in rows[found:] if int(r["rx_ns"]) <= start+2_000_000_000]
        gaps = [(int(b["rx_ns"])-int(a["rx_ns"]))/1e6 for a,b in zip(window,window[1:])]
        row.update(matched=True,new_2s=len(window)-1,
                   good_2s=sum(int(r["ok"]) for r in window[1:]),
                   max_interval_ms=round(max(gaps),3) if gaps else None,
                   end_ref=int(window[-1]["ref"]),
                   coverage_ms=round((int(window[-1]["rx_ns"])-start)/1e6,3))
    return result


def read_log(folder):
    file=folder/"replicator.log"
    return file.read_text(encoding="utf8",errors="replace") if file.exists() else ""


def audit(folder):
    with (folder/"frame_samples.csv").open(encoding="utf-8-sig") as f:
        rows=list(csv.DictReader(f))
    checks=align(read_log(folder),rows)
    for check in checks:
        if not check["matched"]:
            continue
        mid=next(int(a["rx_ns"]) for a in rows if int(a["frame_id"])==check["frame_id"])
        before=[a for a in rows if int(a["rx_ns"])<=mid]
        check["pre_gap_ms"]=round(max(((int(b["rx_ns"])-int(a["rx_ns"]))/1e6
                for a,b in zip(before,before[1:])),default=0),3)
        check["pre_id_gaps"]=int(before[-1]["missing"])
        with (folder/"raw_snapshots.jsonl").open(encoding="utf8") as f:
            check["prior_history_replies"]=sum(rec.get("kind")=="history" and rec["rx_ns"]<=mid
                                                 for rec in map(json.loads,f))
    return checks


if __name__ == "__main__":
    for path in sorted((Path(__file__).resolve().parent/"experiments").glob("*/frame_samples.csv")):
        if TIMEOUT.search(read_log(path.parent)):
            print(path.parent.name, json.dumps(audit(path.parent)))
