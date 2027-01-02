# F07 明日方舟帧操整合版

在明日方舟 Windows PC 客户端按作业帧号完成部署、开技能和撤退。费用尺、逐帧操作和头像识别在一个程序内运行。

**[下载 Windows x64 版](https://github.com/SunYu2004/auto-Arknights-tool/releases/latest/download/F07-Windows-x64.zip)** · [版本记录与文件校验](https://github.com/SunYu2004/auto-Arknights-tool/releases)

**给求解关卡的 AI**　请先阅读 [F07 帧操作业 JSON 编写规范](docs/F07-JSON.md)，再按文中的帧号、地图坐标和动作规则生成作业，并用附带的校验脚本检查。

### 第一次使用

1. 将整个 ZIP 解压到可写的本地目录，保留 `_internal` 和 `F07` 两个文件夹。双击 `F07Hub.exe`，允许管理员权限。无需安装 Python、Rust，也不用启动 AFA、费用尺或复刻器。
2. 首次打开时，选择自动从 MAA 官方 GitHub 下载地图、职业模板和 OCR 模型（约 26 MB），也可以选择已有的 MAA 安装目录或其 `resource` 目录。自动安装会校验文件，之后可以离线使用。若 GitHub 无法访问，可从 [MAA 官网](https://maa.plus/) 获取完整资源。
3. 打开游戏，选择作业并核对关卡、编队、技能和练度。请关闭其他自动操作工具。推荐 1920×1080，一倍速运行。保持游戏在前台，执行期间不要移动窗口。
4. 点击开始执行，按照总控台提示切回游戏。**按 F8 随时停止输入**。如果程序停止，先确认画面和帧号，再决定是否续跑。

### 示例与识别

附带普通 6-2 的望单人三技能示例（W01 原版 F360，精二 90 级，三技能专三，X3 模组，12 费）。其他作业可放进 `F07` 目录或从界面导入。请根据自己的编队和练度调整作业。

遇到陌生头像时，程序会在暂停中选中卡片读名，退出详情、确认原帧，再拖动部署。无法确认时会请你手动选择。已确认的头像会在本机保存。打开「识别」可更新干员资料、切换 MAA 目录或启用不写入头像的复测模式。

满费后的帧号包含估算，落点和实际游戏结果可能存在偏差。执行记录和排错截图保存在 `F07/runs`。分享日志前请检查画面和个人信息。自动化操作可能受游戏规则限制，请自行确认适用规则。

### 更新与源码

升级时请解压到新目录，先备份自己的作业、`F07/bindings.json`、`F07/recognition` 和偏好设置。请勿只替换 EXE。

GitHub 的 Code → Download ZIP 提供源码。普通用户请下载上方的 Windows 包。开发环境使用 Windows x64、Python 3.10 和 Tk，仓库已附带内置费用尺 DLL。在项目目录下用 PowerShell 执行以下命令，实战运行需要管理员权限。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app\f07_hub.py
```

重新打包时，在干净的虚拟环境中安装 `pyinstaller==6.16.0` 并运行 `python build.py`。如需重编 DLL，在 Windows x64 MSVC Rust 环境中运行 `cargo build --manifest-path native/Cargo.toml --release --locked`，将 `native/target/release/f07_ruler.dll` 复制至 `F07`。

### 来源

- 内置费用尺使用 [ArknightsCostBarRuler](https://github.com/ZeroAd-06/ArknightsCostBarRuler) 的核心代码，保留 [MIT 许可](native/LICENSE)。
- 地图与干员数据来自 [MaaResource](https://github.com/MaaAssistantArknights/MaaResource)，模板和模型来自 [MAA v6.20.1](https://github.com/MaaAssistantArknights/MaaAssistantArknights/tree/v6.20.1/resource)。这些资源由用户首次运行时选择或下载，遵循各自项目的许可。
- 作业和头像格式参考 [明日方舟操作复刻器](https://github.com/mtdxmtdx/arknights-operation-replicator)。本项目为非官方工具，与游戏运营方无关联。
