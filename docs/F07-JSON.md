# F07 帧操作业 JSON 编写规范

适用版本为 [F07 v4.0.0](https://github.com/SunYu2004/auto-Arknights-tool/tree/v4.0.0)。本文写给负责求解明日方舟关卡、把模拟结果转换成可执行作业的 AI。只拿到这份文档也可以编写作业。

## 1. 给求解 AI 的交付要求

> 输出一个 UTF-8 编码的 `.json` 文件，一份文件对应一个关卡变体、一套编队和一条确定的操作时间线。只在文件中写一个 JSON 对象，不写注释、尾逗号、Markdown 围栏或省略号。若用户只要求返回 JSON，回复中也只输出这个对象。
>
> 使用游戏内的正式名称、实际地图格子和从开局累计的整数帧号。把等待、费用、冷却和敌人位置等条件在求解阶段换算为具体动作帧。F07 不会替你判断条件是否满足。
>
> 区分「仅通过格式检查」「模拟通过」「实战通过」。缺少可靠帧号、技能配置或地图数据时，指出缺失项，不要用猜测值冒充已验证作业。若用户接受候选解，在 `doc.details` 写明假设和待验证项。

## 2. 先看一份可加载的例子

以下取自普通 6-2 望单人作业的**前六步**。示例在 F660 开技能后暂停，方便检查。它不是完整通关路线。[完整 W01 作业有 40 步，最后一步是 F6177](https://github.com/SunYu2004/auto-Arknights-tool/blob/v4.0.0/F07/W01_6-2_Wang_S3_solo_v1.json)。

```json
{
  "stage_name": "main_06-02",
  "frame_replicator": {
    "version": 1,
    "speed": "1x",
    "after_last_action": "pause",
    "deferred_targets": ["棋子"]
  },
  "doc": {
    "title": "普通 6-2 望单人三技能 · 前六步验证",
    "details": "望精二90级，三技能专三，X模组3级，攻击729，部署费用12。仅演示至F660。"
  },
  "opers": [
    {"name": "望", "skill": 3}
  ],
  "actions": [
    {"type": "Deploy", "frame": 90,  "name": "望",   "location": [6, 2], "direction": "Left"},
    {"type": "Deploy", "frame": 180, "name": "棋子", "location": [5, 6], "direction": "None"},
    {"type": "Deploy", "frame": 270, "name": "棋子", "location": [8, 6], "direction": "None"},
    {"type": "Deploy", "frame": 360, "name": "棋子", "location": [3, 1], "direction": "None"},
    {"type": "Deploy", "frame": 630, "name": "棋子", "location": [5, 3], "direction": "None"},
    {"type": "Skill",  "frame": 660, "name": "望",   "location": [6, 2], "doc": "天下劫开"}
  ]
}
```

## 3. 顶层字段

解析器要求 `stage_name` 和非空的 `actions`。为便于别人复现，建议 AI 始终输出上例中的五个顶层字段。

| 字段 | JSON 类型 | 写法和实际作用 |
|---|---|---|
| `stage_name` | 字符串 | 优先填地图索引中的完整 `stageId`。普通 6-2 是 `main_06-02`。同一显示编号可能对应普通、突袭或其他变体，必须核对实际地图。 |
| `frame_replicator` | 对象 | 建议按下表完整填写。 |
| `doc` | 对象 | `title` 是作业标题，缺省使用文件名。`details` 写练度、技能专精、模组、费用、潜能、关卡条件和验证状态等实际影响复现的条件。 |
| `opers` | 对象数组 | 每名编队干员一项，填 `name` 和实际携带的 `skill` 序号，如 1、2、3。无需把棋子列为编队干员。程序用该信息区分召唤物，不会自动编队、切换技能或检查练度。 |
| `actions` | 对象数组 | 至少一项，按实际执行顺序排列。动作之间不自动插入等待费用或技能就绪的逻辑。 |

### frame_replicator

| 字段 | 推荐值 | 说明 |
|---|---|---|
| `version` | `1` | 沿用 W01 示例的格式标记。当前解析器不根据此值切换版本。 |
| `speed` | `"1x"` | 仅支持一倍速。省略时也是一倍速。 |
| `after_last_action` | `"resume"` 或 `"pause"` | 默认 `"resume"`，总控台也启用自动恢复时才会恢复。希望停在最后一步检查时写 `"pause"`。 |
| `deferred_targets` | `["棋子"]` 或 `[]` | 填可能反复出现的召唤物等目标名称，跳过部署后「同名卡仍可用」的提示。不会自动延迟执行，也不定义召唤关系。 |

## 4. 四种动作

所有动作都要写 `frame`。请显式写出 `type`，不要依赖缺省的 `Deploy`。动作中的 `doc` 是可选的说明**字符串**，与顶层 `doc` 对象不同。

| type | 除 frame 外需要填写 | 执行效果 |
|---|---|---|
| `Deploy` | `name`、`location`，建议显式填 `direction` | 从部署栏找到对应卡片，拖到格子，按朝向决定是否继续滑动。 |
| `Skill` | `name`、`location` 至少一个，建议两个都填 | 选中场上单位并按一次技能键。 |
| `Retreat` | `name`、`location` 至少一个，建议两个都填 | 选中场上单位并撤退。 |
| `Output` | 建议填 `doc` | 运行到指定帧，在日志中输出提示。没有 `doc` 时显示 `name`。不会等待用户确认。 |

例如，下面是一个独立的语法示例，假设望仍在该格。F900 先记录提示，再撤退。不要把这两步追加到 W01。

```json
[
  {"type": "Output", "frame": 900, "doc": "准备撤退望"},
  {"type": "Retreat", "frame": 900, "name": "望", "location": [6, 2]}
]
```

- **方向**取 `"Left"`、`"Right"`、`"Up"`、`"Down"`、`"None"`。省略时默认向右。`"None"` 表示不执行朝向滑动，用于棋子等确实无需选方向的单位。不能用它代替未知方向。
- **开关技能**每次按键都对应一条 `Skill`。需要手动开启、再手动关闭时，分别写两条，按帧号排序。技能等级、技能序号和「开」「关」说明不会改变按键行为。自动触发的技能无需为自然触发时间添加按键。
- **目标定位**在 `Skill` 和 `Retreat` 中，坐标优先。只写名字时，程序查询此前记录的最近一次同名部署位置。没有找到记录会报错。同时写名字和坐标时，程序不会验证该格上的单位身份，求解器要自行保证一致。
- **不支持的指令**包括 `Wait`、`SpeedUp`、`Pause`、`SkillUsage` 和条件分支等。不要依赖 `kills`、`costs`、`pre_delay`、`post_delay`、`timeout` 等字段控制执行。额外字段可能被忽略，未知动作类型会被拒绝。

## 5. 从求解器时间轴转换到 F07

1. **统一时间起点。** 一倍速每秒 30 个逻辑帧。以 F07 战斗计帧起点为 F0，不按录屏帧数、显示器刷新率或现实经过时间计数。游戏暂停期间的识别、拖动和确认不额外折算成游戏帧。
2. **输出绝对帧号。** 从 F90 再等 90 帧，应写 F180，JSON 中填整数 `180`。从开局算 3.5 秒对应 `105`。若模拟器从 1 开始计数或记录的是动作生效帧，应先对齐执行器按键帧。遇到非整数帧，按动作可用窗口选取并重新模拟，不统一四舍五入。
3. **按帧号非递减排列。** 同帧按数组顺序逐条执行，不会同时按键。若后一步依赖前一步推进游戏后才生效，必须等待到验证过的下一可用帧。暂停续跑会将当前帧及之前的全部动作视作已执行，包括同帧后续步骤。
4. **留意边界。** F0 虽然能通过解析，但开局接管可能已经晚了几帧。总控台可设严格按帧或允许晚 1 帧。满费后会用到估算帧号。若操作窗口很窄，注明必须严格按帧，并分别模拟计划帧和晚 1 帧的后果。不要为抵消费用尺误差而把整份作业统一偏移。

## 6. 坐标和召唤物

- `location` 是 **[列 x, 行 y]**，地图左上角为 `[0, 0]`，向右 x 增加，向下 y 增加。第 7 列第 3 行写 `[6, 2]`。读取地图数组时用 `tiles[y][x]`。若求解器以左下角为原点且从 0 开始，则 `y = 地图高度 - 1 - 求解器的 y`。
- 从所用资源目录的 `Arknights-Tile-Pos/overview.json` 找到对应关卡，再核对地图宽高、地面与高台、禁部署格、占用和特殊机制。不要填写屏幕像素或自行换算拖动坐标。
- 名字使用客户端实际显示名。多枚棋子都写 `"棋子"`，用位置区分，不要写成 `"棋子1"`、`"望/S3/棋子"` 等内部标识。对同名单位开技能或撤退时明确写坐标。
- 先部署召唤者，再安排召唤物。以望为例，`opers` 记录望携带三技能，`actions` 中每枚棋子单独写 `Deploy`。自动读名依赖干员资料中的召唤关系和场上部署记录；多个召唤者无法区分时可能需要人工确认。
- 求解器负责跟踪费用、可用数量、冷却、部署上限、自然退场、死亡、再部署和技能状态。部署记录不能反映所有战场变化。W01 的落子间隔仅适用于该作业，不能当成所有关卡的固定冷却。

## 7. 交付前自检

拿到发布版源码和地图资源时，可把下面代码存为仓库根目录下的 `check_job.py`。执行 `python check_job.py 作业.json 资源目录`。最后一个参数指向含 `Arknights-Tile-Pos` 的目录，例如首次自动安装后的 `F07/maa/resource`。检查不启动游戏，不发送按键。

```python
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "app"))
from f07_jobs import JobSpec
from f07_tile import LevelPack, TileProjection

job = JobSpec.load(Path(sys.argv[1]))
level = LevelPack(Path(sys.argv[2]) / "Arknights-Tile-Pos").load_level(job.stage_name)
job.check_map(TileProjection(level))
print(job.title, level.code, len(job.actions), "步，最后一帧", job.actions[-1].frame)
```

这一步检查 JSON、动作、帧序、关卡解析和坐标可见性。通过后仍需检查以下问题。

- [ ] 关卡变体、编队、技能序号和关键练度与求解条件一致。
- [ ] 每个动作帧的费用、冷却、技能、格子和目标都实际可用。
- [ ] 同帧动作的执行顺序可行，同名召唤物的位置没有混淆。
- [ ] 最后一步后的暂停或恢复符合预期。若计划自动打完，模拟已覆盖最后一步到战斗结束。
- [ ] 已注明验证范围。格式通过不代表可通关，模拟通过也不能写成实战通过。

版本依据：[作业解析与续跑](https://github.com/SunYu2004/auto-Arknights-tool/blob/v4.0.0/app/f07_jobs.py) · [关卡和坐标](https://github.com/SunYu2004/auto-Arknights-tool/blob/v4.0.0/app/f07_tile.py) · [执行器](https://github.com/SunYu2004/auto-Arknights-tool/blob/v4.0.0/app/f07_exec.py) · [召唤物识别](https://github.com/SunYu2004/auto-Arknights-tool/blob/v4.0.0/app/f07_recognition.py)
