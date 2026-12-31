# 工作交接｜首要任务是让 6-2 满 99 费后继续执行

**用户最新指令优先。尽快交付能上实机的最小版本，第一轮就用原复刻器跑 6-2 双人演习。** 用户愿意接受不影响作战的帧数跳动。先看技能是否按计划释放、作业能否继续，其他问题随实战定位。无需先做新一轮立项、长时间压力测试、精度竞赛或完善通用执行器。

## 接手后的第一件事

当前仅完成交接。F07 代理尚未实现，尚无实机证据表明 F4923 技能能自动释放。若用户让你继续，直接做下列最短路径。

1. 读本目录 [F04.md](F04.md)、[f04_clock.py](f04_clock.py) 的 Hybrid.add、[f04_replay.py](f04_replay.py) 和 [observer.py](observer.py) 的 decode。查原复刻器对帧消息、缺失字段、失效状态及越过目标的实际判断。把协议核对限制在接通这局必需的范围。
2. 优先做本机 WebSocket 代理。已只读确认原复刻器 config.json 有 ruler_ws_url，当前为 ws://127.0.0.1:2606/。费用尺保持原端口，代理另选空闲回环端口。优先使用 FrameObserver 内的复刻器独立副本和独立配置，先核实配置实际查找路径，避免副本仍写原目录。不要修改原配置。已装 vendor/websocket 是客户端，先查可用服务端依赖。若代理被协议或配置卡住，立即评估独立源码副本最小接入，不重写整套调度。
3. 正常时透明转发。首版专供这份 6-2 作业，可在 F3900 附近校准后接管，避开封顶前异常跳变。利用 captureTimestampNs、frameId、battleState 续计，暂停冻结，按真实运行状态恢复。确认复刻器实际使用 totalElapsedFrames、currentFrame、isRunning 等哪些字段，按协议保持一致，区分 snapshot 和历史 frame。保留原始流和估算标记用于诊断。别把断流、非战斗或遮挡当成满费，别在失去游戏状态时按墙钟盲跑。普通小跳动先记录，避免额外误停。
4. 只做一轮快速实战前检查。用下列历史记录验证代理输出越过 F3980 并到达 F4923，确认原复刻器能接收代理流。立即请用户在 6-2 演习实测，无需先做 F145、F153 或 F165。尽量由 Agent 做好启动和报告收集，用户负责游戏操作与观察技能。若仍中止，按第一处真正挡住执行的原因修复再跑。
5. 交付记录至少包括封顶前后原始帧与代理帧、复刻器是否继续、第三次技能是否实际释放、是否需要手动接管。按键调用和估计到帧本身都不足以证明技能释放。最后一个动作后仍暂停可先手动恢复，勿阻塞满费验证。通过后把启动方式、端口和实战结果提供给 T3 Code 的 Gemini。

## 实战资料

- 官方 Windows 客户端，1920×1080，逻辑 30 帧/秒，AFA 逐帧 30 ms。关卡 main_06-02，原作业名称线索为“6-2 双人 v2 专二 · 第三次手动”，先确认实际加载版本确有 F4923 自动技能，若缺失需取正确作业或在独立副本补齐。尚未定位确切作业文件，不能把 sample_6_2.json 当作已核实的复刻器作业。
- 初始 10 费、部署共 43 费、自然回复 1 费/秒，理论 F3960 满。历史实测 F3960 跳至 F3979，约 F3980 停止，cursorBlocked=false、currentFrame=None。F3900 到 F4923 相距 1023 帧，是预接管至目标的距离。
- [真实封顶回放轨迹](experiments/F04-20261230-230931-799055/F01-F02-20261230-114631-946967-trace.csv) 与 [原始采集目录](experiments/F01-F02-20261230-114631-946967/)。F04 在截图 44307 估到 4922.798，校正后首次报 F4923。该段没有独立真值。另有 [F05 采集](experiments/F01-F02-20261230-232807-373924/)。
- 复刻器 E:\Arknights-Tools\OperationReplicator，https://github.com/mtdxmtdx/arknights-operation-replicator
- 费用尺 E:\Arknights-Tools\CostBarRuler\ArknightsCostBarRuler，https://github.com/ZeroAd-06/ArknightsCostBarRuler
- AFA E:\Arknights-Tools\AFA，https://github.com/CloudTracey/arknights-frame-assistant
- 主项目 E:\Arknights-agent 只读，可参考 spike/e01-replicator-audit、spike/e02-frame-execution。地图资源 E:\MAA-v6.20.1-win-x64\resource。

## 边界和已冻结工作

只在 E:\Arknights-Tools\FrameObserver 内独立开发，不改三个原工具和主项目。中文沟通。使用外部画面、正常接口和输入，不注入、不改游戏内存、不接触账号凭据。不要自行重启或结束用户进程。若原复刻器和副本同时运行有冲突，先确认实际 PID 和连接。

F06-D2.1 未开始。暂停 D2 自发 R 被误判为干扰、F150 盲区及自研完整执行器。它们不应成为本轮前置条件。不要同时启动 F06-C/D2 与原复刻器。不要实时打开 AFA 日志正文，曾在临时文件实验复现写入共享冲突。健康检查如有需要仅枚举目录元数据。详见 [F06-D.md](F06-D.md)。

长期可以整合 AFA、费用尺与复刻器。近期唯一优先级是尽快让原作业在 99 费后继续执行，用实战决定下一步。
