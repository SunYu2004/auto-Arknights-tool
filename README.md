# Auto Arknights Frame Proxy & Native Hub（F07） · v3.0

面向《明日方舟》PC 官方客户端的**全内存直连原生帧操执行器 + 桌面一体总控台 + 置顶悬浮帧窗 + 全关卡通用 99 费续帧引擎**。

**v3.0 彻底摆脱原版 `OperationReplicator (repl-app.exe)`**：内置完整作业执行器（部署 / 技能 / 撤退 / 召唤物延迟绑定 / 末动作闭环恢复），帧流从 2606 接入后直接在 Python 内存里驱动执行，**永久消除 `repl-app.exe` 在 Windows 下的 `SO_RCVTIMEO = 2ms` 内核死锁（「分析已停滞」）与任务管理器杀不死的 `0.1 MB` 残壳**。100% 兼容原有 `.json` 作业格式，已实机连续两局通关 24 动作《6-2 天下劫三人演习》（48/48 动作零失误）。

> **零侵入设计**：全部在 `FrameObserver` 内独立运行，**不修改**原费用尺、AFA、复刻器及主项目，不注入游戏进程、不读写游戏内存，也不打开 AFA 日志文件。

---

## v3.0 核心升级（彻底取代 `repl-app.exe`）

### v3.0 新增模块与能力（相对 v2.0.1）
1. **原生内置执行器（[f07_exec.py](f07_exec.py)）——内存直连，告别内核死锁与残壳**
   - 直接订阅 [f07.py](f07.py) 内存回调（`add_snapshot_listener`），彻底移除 2607 阻塞 TCP 链路和 `repl-app.exe`；
   - **防双发超调步进 + AFA 冷却防撞车**：刹车确认 `1x_paused` 后留 `350 ms` 冷却、步进脉冲间隔 `250 ms`、`≥180 ms` 才判 `delta=0` 重试，外加 `140 ms` 失控紧急补刹车与可选 **`步进 +1 帧容差`**（实机成功扛住 AFA 偶发 `delta=+2` 抖动，不再因多走 1 帧白白作废整局）；
   - **开局精准暂停 + 选人界面直连**：结合 `before_or_after_battle` 与 MAA `BattleOfficiallyBegin.png` 提前捕捉暂停图标，支持在选人界面先点「▶ 开始执行」再点“开始行动”，自动停在开局接管并全程托管；
   - **执行日志自动落盘**：完整记录到 `F07/f07_exec.log`。
2. **精确 3D 透视坐标投影（[f07_tile.py](f07_tile.py)）**
   - 移植 `Arknights-Tile-Pos` 4×4 Unity 透视相机矩阵（正常视角用于技能/撤退、侧视角用于拖拽部署 + 自动读取注册表 `uiScaler`），实机 9 组 `main_06-02` 坐标校验误差 **`0–1 px`**。
3. **无侵入部署栏视觉与头像库（[f07_vision.py](f07_vision.py)）**
   - Win32 `PrintWindow` 截客户区（不与费用尺 WGC 冲突）+ OpenCV `TM_CCOEFF_NORMED` 扫描部署栏，直接复用 `F07/bindings.json` 已有 60×60 头像（`望 / 塔露拉 / 黍 / 棋子` 等开箱即用，匹配度 `0.93–1.00`）；遇到未绑定干员或延迟出现的召唤物自动弹出可视化缩略图点选框。
4. **原生触控部署与 AFA 热键适配（[f07_input.py](f07_input.py)）**
   - Win32 `InitializeTouchInjection` / `InjectTouchInput` 三次 Hermite 缓动拖拽 + 朝向越界纠偏（不移动鼠标指针、不触发 `cursorBlocked`）；
   - 自动读取 UTF-16LE / UTF-8 `AFA Settings.ini` 全部热键（键盘 + `XButton1/XButton2` + 滚轮）。
5. **一体化桌面总控台升级（[f07_hub.py](f07_hub.py)）**
   - 自动扫描 `F07/*.json` 作业下拉选择、实时动作高亮队列、`▶ 开始执行 / ■ 中止执行`、`手动绑定头像`、「开局自动暂停」「末动作自动继续」「步进+1帧容差」开关，且默认仅拉起 **AFA + 费用尺**（不再启动 `repl-app.exe`）。

### v2.0.1 稳定性加固（已全部继承）
1. **重启费用尺防复刻器停滞（单调递增 `frameId` 偏移）**：[f07.py](f07.py) 自动检测原费用尺重启导致的 `frameId` 归零回退，动态叠加 `fid_offset`，复刻器无需重启即可无缝续接，不再误报 `not_in_battle (分析已停滞)`。
2. **零句柄泄漏拉起 + 0 线程残壳过滤 + 优雅关闭（[f07_supervisor.py](f07_supervisor.py)）**：
   - 改用原生 Win32 `CreateProcessW(bInheritHandles=False)` 拉起工具并立即 `CloseHandle`，彻底消除总控台钉死子进程空壳的问题；
   - 改用 `CreateToolhelp32Snapshot` + `is_process_alive()` 过滤已死亡的 Windows 内核残壳，不再把 `0.1 MB` 残壳误报为活僵尸；
   - 「重启复刻器」先发 `WM_CLOSE` 优雅退出，减少强杀堆积新残壳。
3. **预编码本地秒回 `getSnapshot` + 轮询门控智能看门狗 + 黑匣子事件落盘**：
   - 本地预编码 WebSocket 帧秒回（`<0.1 ms`，不冲击 2606），降低复刻器 `SO_RCVTIMEO=2ms` 空等超时率；
   - 仅在复刻器主动轮询 `getSnapshot`（`waiters > 0`，`ruler.rs` 每 2 ms 自动 flush Pong）时探活，步进间隙与部署零误杀，同时将连接/断开/自愈 RST 事件落盘到 `proxy-*.jsonl`。
4. **实机定位并规避原版 `repl-app.exe` 内核态死锁**：详见下方「问题与解决方案 #6」（**关闭代理软件 TUN 模式**即可立即恢复稳定）。

### v2.0 新增特性（相对 v1.1）
1. **桌面一体总控台 + 置顶迷你悬浮帧窗（[f07_hub.py](f07_hub.py) / [F07_Hub.cmd](F07_Hub.cmd)）**
   - 单次双击 `F07_Hub.cmd`（单次 UAC 提权）同时托管代理与全部外部工具，不再开黑窗。
   - **取代满费后卡死的原费用尺 GUI**：可一键「隐藏尺子」并切换「迷你悬浮」模式（置顶可拖动，满 99 费后持续显示 `MM:SS:FF`、`Fxxxx`、`RAW / EST` 状态与战局状态，永不定格）。
   - 实时 5 端状态灯（明日方舟 / AFA / 费用尺 2606 / F07代理 2607 / 复刻器），内置「补齐工具」「清僵尸」「重启尺子」「重启复刻器」一键排障按钮。
2. **全关卡通用零配置满费接管（默认 `AUTO`，去掉 `F3900` 硬编码）**
   - 新增 **`auto_jump` 瞬时跳变拦截**：实时检测 `≤100 ms` 内物理不可能的 `delta ≥ 8` 跳帧（覆盖不同阵容满费跳变，如 `3960→3979`、`4111→4129`、`5851→5869`），当帧即丢弃跳变并回滚到跳变前最后干净帧无缝续计；无跳变失效由 `100 ms` `auto_cap` 兜底。
   - **完整支持满费后再部署 / 开技 / 撤退**：穿越 `deploying_operator / adjusting_operator_facing / 短暂 not_in_battle` 时稳守锚点；即便满费后部署花掉费用使原费用尺从落后帧复活，代理也坚持锁定准确进度不倒退。
3. **进程托管与僵死自检模块（[f07_supervisor.py](f07_supervisor.py)）**
   - 轻量 Win32 `EnumWindows` + `tasklist` + `netstat` 异步巡检，自动发现重复占口 `ruler-app` 与无窗口幽灵 `repl-app`。
4. **移除误伤步进的默认 Ping/RST 踢断**：实机排查确认 `repl-app` 在步进间隙 `waiters==0` 时不会 `flush` 自动 `Pong`，默认关闭主动 Ping/RST，保留全局持久时钟跨重连保锚与一键「重启复刻器」。

### 核心能力总览
- **100% 兼容原版 JSON**：无需修改作业格式，直接加载任意 1x 作业（参考 [6-2_F07.json](F07/6-2_F07.json) 与 [C_6-2_Talulah_S3_AUTO.json](F07/C_6-2_Talulah_S3_AUTO.json)）。
- **AFA 30 ms 逐帧步进精确 +1**：暂停严格冻结，短时 `paused → running → paused`（≤100 ms）单步脉冲精确结算 `+1` 帧（实机满费后连续 20/20 全部 `delta=1`）。
- **高频 `getSnapshot` 轮询本地吸收 + 16 KB 非阻塞背压保护**：避免冲击 `2606` 与 TCP 双向死锁。
- **末动作闭环自动继续（[f07_resume.py](f07_resume.py)）**：三重安全门禁校验后自动补发 `Space` 并闭环确认切回 `1x_running`。
- **纯 Python 3.10 标准库运行**：零额外服务端 pip 依赖，自带 `--test`、`test_f07*.py` 与通用 `--report`。

---

## 需要哪些工具一起协同

| 工具 | 作用 | 默认接口 / 说明 |
|---|---|---|
| **《明日方舟》Windows 官方客户端** | 运行游戏本体 | 1920×1080 客户区，1 倍速（30 逻辑帧/秒），窗口保持完整可见 |
| **[ArknightsCostBarRuler（费用尺）](https://github.com/ZeroAd-06/ArknightsCostBarRuler)** | 识别费用条并推送战斗状态与截图时间戳 | 监听 `ws://127.0.0.1:2606/`（由总控台自动拉起，可一键隐藏） |
| **[AFA（Arknights Frame Assistant）](https://github.com/CloudTracey/arknights-frame-assistant)** | 接收热键完成精准暂停、恢复、30 ms 单帧步进、暂停开技与撤退 | 由总控台自动拉起；只读其 `Settings.ini` 热键配置 |
| **Python 3.10+** | 运行 `f07_hub.py` 与原生执行器模块 | 依赖 `numpy`、`opencv-python`、`Pillow` 及标准库 `tkinter` |
| **MAA 资源目录** | 提供 `Arknights-Tile-Pos` 关卡投影数据与 `BattleOpersFlag / BattleOfficiallyBegin` 模板 | 在 `F07/config.json` 的 `maa_resource_dir` 中配置 |

> 原版 `OperationReplicator (repl-app.exe)` 在 **v3.0 中已不再需要**（2607 代理端口仍保留向后兼容）。

### v3.0 数据流架构

```text
明日方舟 (1920×1080, 1x)
   │  WGC 截图
   ▼
费用尺 ruler-app (ws://127.0.0.1:2606/，可隐藏)
   │  单条异步 IOCP 持久连接 ~60 Hz
   ▼
F07 v3.0 原生帧操总控台 f07_hub.py（管理员，单入口）
   ├─ 置顶迷你悬浮帧窗（满 99 费后持续更新，替代原费用尺 GUI）
   ├─ 全局持久 ContinuationClock（全关卡通用 AUTO 拦截跳变 / 满费后再部署保锚 / AFA 步进 +1）
   └─ 内存直连 NativeExecutor（0 TCP 跳、0 SO_RCVTIMEO 死锁）
        ├─ f07_tile.py   (Arknights-Tile-Pos 4×4 Unity 透视投影)
        ├─ f07_vision.py (PrintWindow + OpenCV 部署栏头像跟踪 + 可视化绑定)
        └─ f07_input.py  (Win32 InjectTouchInput 缓动拖拽 + AFA 热键调度 + 末动作闭环恢复)
   ▼
AFA + 明日方舟
```

---

## 我们遇到过的问题与解决方案

1. **99 费封顶前跳帧与封顶后停帧（`3960→3979`、`4111→4129`、`5851→5869`）**
   - **解决**：利用 `captureTimestampNs` 与 `battleState`，通过 `auto_jump`（`≤100 ms` 内 `delta ≥ 8` 瞬时回滚拦截）+ `auto_cap`（无效读数 ≥100 ms 兜底）实现任意关卡/阵容免配置平滑续计。
2. **满费后再部署导致原费用尺复活、帧号落后**
   - **现象**：6 人新作业在 `F5940` 满费后部署干员花掉费用，原费用尺从 `5870` 复活并落后真实进度 89 帧（`raw=6031` vs `sent=6120`）。
   - **解决**：部署期间穿越多种 UI 状态时保持锚点不复位，且一旦接管便锁定锚点直到战斗结束，杜绝回退到落后的原尺读数。
3. **复刻器目标前逐帧步进的停滞与超调风险**
   - **解决**：识别短时 `paused → running → paused`（≤100 ms）单步脉冲，精确按 `+1` 帧结算；实机两局满费后合计 **34/34 全部 `delta=1`**。
4. **高频 `getSnapshot` 轮询死锁 & 主动 Ping/RST 误伤步进**
   - **现象**：复刻器每 2 ms 狂发 `getSnapshot` 易填满 TCP 缓冲造成死锁；另外 `repl-app` 在步进间隙 `waiters==0` 时不会 `flush` 自动 `Pong`，短超时 Ping/RST 反而会在步进间隙误杀连接并触发 Winsock `Bound` 假死。
   - **解决**：代理层本地吸收 `getSnapshot` + 16 KB 非阻塞背压；默认关闭主动 Ping/RST，保留全局持久时钟跨重连保锚与总控台一键「重启复刻器」。
5. **费用尺多实例占口、无窗口幽灵复刻器 & 末动作强制暂停**
   - **解决**：通过 [f07_supervisor.py](f07_supervisor.py) 实时检测并一键清理僵尸进程/重启单实例尺子（`v2.0.1` 进一步改用原生快照过滤内核残壳 + `CreateProcessW` 零句柄泄漏拉起）；通过 [f07_resume.py](f07_resume.py) 在末动作确认后 ~480 ms 闭环自动按 `Space` 恢复运行。
6. **原版 `repl-app.exe` 开局运行一阵后随机「分析已停滞」且任务管理器残留杀不死的 `0.1 MB` 进程**
   - **现象**：代理与费用尺仍在正常 60 fps 推帧，但复刻器突然停止收帧；即便是代理主动断开（`netstat` 已进入 `CLOSE_WAIT`）或任务管理器点“结束进程”也无法唤醒或清理。
   - **根因**：原版 `repl-app.exe` 使用阻塞式 Winsock `SO_RCVTIMEO = 2ms`，每秒在 `127.0.0.1` 取消数百次内核 `AFD_RECV` IRP，与代理/加速软件的 **TUN 虚拟网卡 / WFP 内核网络过滤驱动**（如 Clash Verge TUN 模式）冲突导致线程永久挂死在内核态。
   - **解决**：**运行帧操前关闭 Clash Verge 等工具的 TUN 模式**（已实机验证关闭后立刻恢复全程稳定，零卡死、零新残壳）；同时 `v2.0.1` 在代理层补充了预编码秒回与轮询门控智能看门狗。

---

## 快速使用指南

### 1. 首次准备独立复刻器副本
1. 将原版 `OperationReplicator` 中的 `repl-app.exe`、`bindings.json` 复制到 `F07/` 目录。
2. 复制 `F07/config.example.json` 为 `F07/config.json`，按本机修改 `maa_resource_dir`，确保 `"ruler_ws_url": "ws://127.0.0.1:2607/"`。

### 2. 日常一键启动（v3.0 推荐，彻底无需原版复刻器）
1. 先启动 **明日方舟（1920×1080, 1x）** 并进入关卡编队/选人界面。
2. 双击 **`F07_Hub.cmd`**（点一次 UAC“是”）：
   - 自动弹出 **F07 v3.0 原生帧操总控台**，并自动补齐未运行的 **AFA** 与 **费用尺**；
   - 确认 4 盏灯全绿，在「作业」下拉框选择 JSON（如 `D4_6-2_Wang_S3_v1.json`、`C_6-2_Talulah_S3_AUTO.json`、`6-2_F07.json`）；
   - 点击 **`▶ 开始执行`** → 切回明日方舟点击“开始行动”，总控台将自动接管并全程执行至末动作自动恢复运行！
   - 首次遇到未保存头像的干员或召唤物时会自动暂停并弹出卡片缩略图点选框，点一下即可永久保存到 `F07/bindings.json`。

> 仍保留纯命令行入口 `F07_Auto.cmd`（控制台版）与 `F07.cmd`（纯代理无自动继续）。

### 3. 测试与复盘命令
```powershell
# 历史真实封顶数据回放验证（默认 AUTO 模式）
python -B f07.py --test

# 全套单元测试（通用自动接管 / 满费后再部署 / 步进脉冲 / 托管巡检 / 自动恢复 / 环回 WS）
python -B -m unittest discover -p "test_f07*.py" -v

# 汇总最新一局代理轨迹与复刻器日志
python -B f07.py --report
```

---

## 实机验收记录（完整明细见 [F07.md](F07.md)）

- **v1.0（11:19 · 6-2 专三双人）**：首通 99 费续帧，`F4983` 第 3 次技能自动释放（7/7 `delta=1`），吸收 `39,229` 次轮询零超时。
- **v1.1（11:53 · 6-2 专三双人 4 技能）**：满费后跨 `os error 997` 断连 1 秒无损保锚；`F4983` + `F7158` 合计 14/14 `delta=1`；末动作确认后 **`482.8 ms`** 自动按 `Space` 通关至 `F7243`。
- **v2.0（16:07 · `C_6-2_Talulah_S3_AUTO.json` 6 干员 10 动作）**：
  - 全关卡 `AUTO` 零配置在新满费点 **`F5851`**（原尺跳变 `5869`）瞬间触发 `auto_jump` 平滑接管；
  - 满费后依次精准完成 **`F5940` 部署赤刃明霄陈**（穿越 6 种状态稳守锚点，部署后原尺复活落后 89 帧仍零倒退）→ **`F6030` 克莱门莎三技能** → **`F6120` 撤退赤刃明霄陈**，20/20 步进全部 `delta=1`；
  - 末动作确认后 **`482.7 ms`** 自动恢复运行至 `F6363` 结算，`minor_gaps=0`、`faults=[]`、0 断连、0 超时。
- **v2.0.1（17:09 · 关闭 Clash TUN 后 `C_6-2_Talulah_S3_AUTO.json` 全程实机复测）**：
  - 全程 10/10 动作零卡死通关至 `F6120`，所有巡航段（含满费后 `F5340→5934→6023→6113`）帧率误差均在 **`±0.8 帧`（±0.026 s）** 以内，0 断线、0 看门狗误触发、0 新增内核残壳。
- **v3.0（18:56 & 19:06 · 原生执行器连续两局 `D4_6-2_Wang_S3_v1.json` 24 动作演习）**：
  - **零启动 `repl-app.exe`**，连续两局 **48/48 动作全部完成**（含 15 次望的召唤物「棋子」部署与两次天下劫手动停止，头像匹配度 `0.93–1.00`）；
  - 第 2 局 `F4650` 遇 AFA 偶发 `delta=+2` 抖动，内置 `+1 帧容差` 平稳接管未中止；两局均在 `F5281/F5282`（原尺 `5299`）触发 `auto_jump` 续计至 `F6936`，末动作闭环恢复 `1x_running`，全程 `57,120` 帧 `0` 断连、`0` 故障、`0` 新增残壳。

---

## 版本历史与参考文档

- **`v1.0`**：首版 99 费续帧代理、AFA 步进适配、轮询吸收与背压保护。
- **`v1.1`**：新增末动作自动恢复（`--auto-resume`）、全局持久时钟跨重连保锚与一键提权脚本。
- **`v2.0`**：新增桌面总控台 + 置顶迷你悬浮帧窗（替代满费定格的原费用尺 GUI）、进程托管与僵死清理、全关卡通用 `AUTO` 跳变拦截与满费后再部署防倒退，并移除误伤步进的默认 Ping/RST。
- **`v2.0.1`**：重启费用尺单调 `frameId` 偏移、Win32 零句柄泄漏拉起 + 0 线程残壳过滤 + 优雅关闭、预编码本地秒回 `getSnapshot` + 轮询门控智能看门狗 + 黑匣子事件落盘，以及 Clash TUN 内核死锁排障说明。
- **`v3.0`**：内置原生内存直连执行器（`f07_tile / f07_vision / f07_input / f07_exec`）与总控台深度整合，彻底摆脱原版 `repl-app.exe` 内核死锁、残壳堆积与步进双发超调问题。
- **前期研究资料**：[F01-communication.md](F01-communication.md)、[F01-live-TCP.md](F01-live-TCP.md)、[F04.md](F04.md)、[F07.md](F07.md)、[HANDOFF.md](HANDOFF.md)。
