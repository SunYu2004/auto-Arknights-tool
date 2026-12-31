"""Self-contained local HTML. Adjacent PNG evidence is loaded on demand."""
import bisect
import csv
import json
from collections import Counter
from html import escape
from engine import NS, CLOCKS, save_csv


def table(headers, body):
    return ("<div class=scroll><table><thead><tr>"+"".join(f"<th>{escape(h)}</th>" for h in headers)
            +"</tr></thead><tbody>"+"".join("<tr>"+"".join(f"<td>{escape(str(x if x is not None else '—'))}</td>"
            for x in line)+"</tr>" for line in body)+"</tbody></table></div>")


def chart(lines, unit):
    colors = ["#047b73", "#cf6620", "#4767b6", "#923f8b"]
    points = [p for _, path in lines for p in path]
    if len(points) < 2:
        return "<p>暂无有效样本</p>"
    x0 = min(x for x,y in points)
    xmax = max(x for x,y in points)
    y0 = min(0, min(y for x,y in points))
    ymax = max(y0+.01, max(y for x,y in points))
    def xy(x, y):
        return f"{65+890*(x-x0)/max(xmax-x0,.001):.2f},{18+155*(ymax-y)/(ymax-y0):.2f}"
    parts = ['<svg viewBox="0 0 1000 210" role="img">']
    for i in range(5):
        y = 18+i*155/4
        parts.append(f'<path stroke="#dae2ea" d="M65 {y}h890"/><text x="4" y="{y+4}">{ymax-i*(ymax-y0)/4:.2f}</text>')
        parts.append(f'<text x="{65+i*890/4}" y="198" text-anchor="middle">{x0+i*(xmax-x0)/4:.1f}s</text>')
    tags = []
    for col, (name, path) in zip(colors, lines):
        coords = " ".join(xy(x,y) for x,y in path)
        parts.append(f'<polyline fill="none" stroke="{col}" stroke-width="1.6" points="{coords}"/>')
        tags.append(f'<b style="color:{col}">● {name}</b>')
    return "　".join(tags)+f"　{unit}　"+"".join(parts)+"</svg>"


def gallery(folder, rows, fault):
    if not (folder/"images.csv").exists():
        return "<p>没有采集画面，无法认定 99 费出现时刻。</p>"
    with (folder/"images.csv").open(encoding="utf8") as f:
        pictures = sorted(csv.DictReader(f), key=lambda r:int(r["rx_ns"]))
    if not pictures:
        return "<p>没有保存到画面，请检查捕获环境。</p>"
    times = [r["rx_ns"] for r in rows]
    frames = []
    index = 0
    for n, pic in enumerate(pictures):
        rx = int(pic["rx_ns"])
        at = bisect.bisect_left(times, rx)
        i = min((max(0, at-1), min(len(times)-1, at)), key=lambda j:abs(times[j]-rx))
        r = rows[i]
        if fault and r["frame_id"] < fault:
            index = n
        frames.append([pic["file"], round((rx-times[0])/NS, 4), r["frame_id"], r["ref"],
                       r["ok"], r["raw_width"], round((rx-times[i])/1e6, 2), r["state"], r["raw_line"]])
    return """
<div class="viewer"><img id="hud" alt="局部取证"><div><h3>对照画面与费用读数</h3>
<p>从上到下依次为暂停及倍速、莫菲丝附近、费用数字与回复条。拖动滑块或用左右键定位首次可见 99。</p>
<pre id="detail"></pre><input id="pos" type="range" min="0" step="1">
<p><button onclick="step(-1)">上一张</button> <button onclick="step(1)">下一张</button>
<button onclick="mark()">标记首次 99</button></p><p id="mark"></p>
<p>以本机回调时间匹配最近的实时消息，差值包含两条采集管线的延迟。标记仅保留在当前页面，记录时请复制文件名和原始行号。</p>
</div></div><script>
const frames=DATASET, pos=document.getElementById('pos');
pos.max=frames.length-1;pos.value=STARTINDEX;
function show(){const a=frames[+pos.value];document.getElementById('hud').src=a[0];
document.getElementById('detail').textContent=[
a[0], (+pos.value+1)+' / '+frames.length+'    '+a[1]+' s',
'截图编号 '+a[2]+'    累计 F'+a[3]+(a[4]?' 有效':' 无效'),
'条宽 '+(a[5]??'无')+'    '+a[7],
'匹配差 '+a[6]+' ms    原始行 '+a[8]].join('\\n')}
function step(d){pos.value=+pos.value+d; show()}
function mark(){let a=frames[+pos.value];document.getElementById('mark').textContent='首次 99  ·  '+a[0]+'  ·  原始行 '+a[8]+'  ·  F'+a[3]}
pos.oninput=show;show();
document.addEventListener('keydown',e=>{if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();step(e.key==='ArrowLeft'?-1:1)}})
</script>""".replace("DATASET", json.dumps(frames, ensure_ascii=False).replace("<", "\\u003c")).replace("STARTINDEX", str(index))


STYLE = """
*{box-sizing:border-box}body{margin:0;background:#eef3f7;color:#172c43;font:15px/1.6 'Microsoft YaHei UI',sans-serif}
header{background:#102138;color:#fff;padding:32px 6%}main{max-width:1160px;margin:20px auto;padding:0 16px}
h1{margin:5px 0;font-size:28px}h2{margin:0 0 14px;font-size:21px}h3{font-size:16px;margin:18px 0 8px}
section,.cards div{background:white;border:1px solid #dce4ea;border-radius:12px;padding:20px;margin:16px 0}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:12px}
.cards div{margin:0}.cards strong{color:#047b73;display:block;font-size:23px}p{color:#536376}
table{width:100%;font-size:14px;white-space:nowrap;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:right;padding:7px 12px;border-bottom:1px solid #eef1f5}td:first-child,th:first-child{text-align:left}
th{position:sticky;top:0;background:#e8f1f6}.scroll{overflow:auto;max-height:380px}svg{width:100%;font-size:12px;fill:#536376}
.viewer{display:flex;gap:26px;flex-wrap:wrap}.viewer img{width:420px;max-width:100%;object-fit:contain}.viewer div{flex:1;min-width:250px}
button{padding:8px 14px;background:#08746d;color:white;border:none;border-radius:6px;cursor:pointer}input{width:100%}
pre{white-space:pre-wrap;word-break:break-all;background:#eef4f7;padding:12px}.warning{color:#af461f}a{color:#086e7c}
"""


def write_report(folder, rows, t, windows, stats, pulses):
    meta = json.loads((folder/"metadata.json").read_text(encoding="utf8"))
    end = rows[-1]
    fault = next((r for r in rows if r["frame_id"] == t.fault), None)
    pivot = fault or min(rows, key=lambda r:abs(r["ref"]-3961))
    region = [r for r in rows if -3 <= r["sec"]-pivot["sec"] <= 2]
    save_csv(folder/"boundary.csv", region)
    core = [s for s in stats if s["span"] == 943 and s["group"] == "连续运行"]
    kind = "离线模拟数据" if meta.get("mode") != "live" else "实机记录"
    cards = [("实时样本", len(rows)), ("接收跨度", f'{end["sec"]:.1f} s'),
             ("疑似失效时参考值", f'F{fault["ref"]}' if fault else "未发现"),
             ("截图编号缺口", end["missing"]), ("保存局部图", meta.get("saved",0))]
    results = [f'<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8"><title>F01 · F02</title><style>{STYLE}</style>',
               f'<header>{kind}　/　{escape(folder.name)}<h1>费用封顶与计时精度</h1>{escape(meta["start"])}　{escape(meta["reason"])}</header>',
               '<main><div class="cards">'+''.join(f"<div>{label}<strong>{v}</strong></div>" for label,v in cards)+'</div>']
    warn = [str(meta[k]) for k in ("camera_error", "log_warning") if meta.get(k)]
    if not meta.get("saved") and meta.get("profile") != "stream":
        warn.append("没有画面证据")
    if meta.get("black_cost_patches"):
        warn.append(f'费用区域全黑 {meta["black_cost_patches"]} 张，含过场，请核对边界图片')
    if meta.get("dropped"):
        warn.append(f'截图队列丢弃 {meta["dropped"]} 张')
    if not core:
        warn.append("缺少 943 帧连续运行对照")
    if warn:
        results.append('<p class="warning">'+escape("　|　".join(warn))+'</p>')
    from diagnostics import align, read_log, FIELDS
    log = read_log(folder)
    checks = align(log, rows)
    save_csv(folder/"communication.csv", checks, FIELDS)
    mode = {"stream":"仅被动接收，无截图","capture":"被动接收和局部截图"}.get(meta.get("profile"), "历史或模拟会话")
    results.append("<section><h2>通信与采集</h2><p>"+mode+"</p>")
    if checks:
        results.append(table(["末次编号","参考帧","费用有效","匹配","后 2 秒新样本","其中有效","最大间隔 ms","末帧","覆盖 ms"],
                       [[c[k] for k in FIELDS] for c in checks]))
        results.append("<p>以复刻器诊断中的截图编号和参考帧对齐，统计 AFO 随后 2 秒的记录。覆盖不足时不能推断完整窗口。AFO 不能直接看到复刻器连接上的流量。</p>")
    elif log:
        results.append("<p>本段复刻器日志中没有可匹配的等待帧超时诊断。</p>")
    else:
        results.append("<p>本段没有复刻器日志，无法判断复刻器执行结果。</p>")
    if "encoded" in meta:
        results.append(f'<p>主动降采样 {meta["skipped_images"]} 张，实际编码 {meta["encoded"]} 张，队列丢弃 {meta["dropped"]} 张。编码队列峰值 {meta["queue_peak"]}，写盘队列峰值 {meta["disk_queue_peak"]}，最大编码排队 {meta["max_queue_ms"]} ms。</p>')
    if (folder/"health.csv").exists():
        results.append('<a href="health.csv">每秒采集状态</a>　<a href="communication.csv">超时对照表</a>')
    results.append("</section>")
    results += ["<section><h2>F01　失效边界</h2>",
                "<p>1 倍运行中持续无效 150 ms 或累计值停滞 250 ms 触发提示。触发时刻晚于异常起点。请用下方图片核对首次 99，不能只凭参考帧认定满费。</p>",
                chart([("条宽", [(r["sec"],r["raw_width"]) for r in region if r["raw_width"] is not None]),
                       ("无效样本标志 × 20",[(r["sec"],20*(1-r["ok"])) for r in region])], "像素"),
                gallery(folder, rows, t.fault) if meta.get("profile") != "stream" else "<p>通信对照组按设计关闭截图。</p>",
                "<h3>关键变化</h3>",
                table(["秒","截图编号","累计","事件","详情","原始行"], [e.values() for e in t.events
                if e["ref"] >= 3600 or "跳变" in e["kind"]]),
                '<a href="boundary.csv">边界明细</a>　<a href="events.csv">全部事件</a></section>']
    def metrics(items):
        return table(["工况","跨度 F","算法","窗口数","偏差","平均绝对误差","P95","最大绝对误差","每游戏分钟漂移"],
                     [s.values() for s in items])
    results += ["<section><h2>F02　943 帧对照</h2>",
                "<p>A 使用接收时刻，B 使用截图时刻，两者在收到新状态时切换。C 使用相邻截图的时间中点切换。误差单位为帧，正值代表偏快。纯 1 倍连续段 B、C 相同。</p>",
                metrics(core), "<h3>指定起点</h3>",
                table(["起始","结束","分组","A","B","C"], [[w["start"],w["end"],w["group"],w["A"],w["B"],w["C"]]
                     for w in windows if w["start"] in (1100,2810) and w["span"]==943]),
                "<h3>满费附近的 C 时钟续计</h3>"]
    near = [r for r in rows if r["near_C"] is not None]
    if near:
        results += [chart([("费用尺累计值（含冻结）", [(r["sec"],r["ref"]) for r in near]),
                           ("C 外推", [(r["sec"],r["near_C"]) for r in near])], "逻辑帧")]
        hit = next((r for r in near if r["near_C"] >= 4923), None)
        results.append("<p>从 F3750 附近单次锚定，满费后无真实帧数参考。"+
                       (f'估算首次跨过 F4923 在 {hit["sec"]:.3f} 秒，原始第 {hit["raw_line"]} 行。' if hit else "未估算到 F4923。")+
                       ("存在未知区间，暂停积分可能低估。" if near[-1]["uncertain"] else "")+"</p>")
    else:
        results.append("<p>未取得 F3750–3755 续计锚点。</p>")
    clean = [r for r in rows if r["ok"] and r["ref"] <= 3850]
    results += ["<h3>相对首条有效读数的累计偏差</h3>"]
    if clean:
        a = clean[0]
        results += [chart([(k,[(r["sec"],r[k]-a[k]-r["ref"]+a["ref"]) for r in clean]) for k in CLOCKS], "帧")]
    results += ["<h3>分组统计</h3>",metrics(stats),
                "<p>参考截止 F3850，窗口端点必须有对应的有效参考帧。重叠窗口来自同一局。未知状态、截图间隔超过 150 ms 的区间不积分，并标记不确定。接收间隔异常也单独分组。截图编号缺口可能来自推送合并或分析跳过。费用尺本身存在误差。</p>",
                f'<p>跳过无时间戳记录 {t.rejected} 条，重复编号 {t.duplicates} 条，未积分 {end["unknown_ns"]/1e6:.1f} ms，确认暂停 {end["pause_ns"]/NS:.2f} 秒。历史补查只供取证。</p>',
                "<h3>相邻暂停读数的推进量</h3>",
                escape(str(dict(Counter(x["delta"] for x in pulses)))),
                "<p>仅列出发生推进的短间隔暂停候选。没有按键记录时，无法确认空脉冲或区分一次和多次输入。</p>",
                '<a href="frame_samples.csv">实时样本</a>　<a href="clock_comparison.csv">误差明细</a>　<a href="pulse_candidates.csv">暂停候选</a>　<a href="summary.csv">汇总</a></section></main></html>']
    (folder/"report.html").write_text("".join(results), encoding="utf-8")
