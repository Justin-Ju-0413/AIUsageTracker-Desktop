<p align="center">
  <img src="overlay/logo.png" width="112" alt="AIUsageTracker Desktop 标识">
</p>

<h1 align="center">AIUsageTracker Desktop</h1>

<p align="center">在 Windows 上集中查看 AI 用量和订阅额度。按日期、来源和模型回看本机 Token 记录。</p>

<p align="center">
  <a href="#快速开始">快速开始</a> · <a href="#分析用量">分析用量</a> · <a href="#核对-codex-用量">核对 Codex 用量</a> · <a href="docs/release.md">便携包与回退</a> · <a href="#许可证">MIT 许可证</a>
</p>

<p align="center">
  <img src="docs/assets/dashboard-demo.png" width="460" alt="AIUsageTracker Desktop 界面，显示 Token 用量概览、订阅额度、按年折线图和模型排行">
  <br><sub>实际面板截图，使用合成示例数据。</sub>
</p>

## 功能

- **用量趋势**支持快捷区间和自然周、自然月、自然年。自然周从周一开始，周和月按日显示，年视图按月汇总。可以切换到历史期间，按来源筛选，或点选日期和月份查看明细。
- **图表类型**支持柱状图、折线图、饼图和热力图。饼图可按来源或模型查看占比。热力图可按来源、模型筛选近 90 天或 365 天的用量，点击峰值或任意一天查看明细。
- **Token 构成**分别展示已核对的缓存读取、非缓存输入、缓存情况未知的输入、输出和未拆分用量。可以展开单个模型核对。
- **订阅额度**集中显示本机 Monitor 提供的额度状态，并在数据可用时显示剩余比例和重置时间。
- **采集诊断**显示历史记录更新时间及 Codex 文件读取进度。启用离线对账后，可逐日核对最近 29 个完整自然日的模型用量，单独查看今天的采集差额。
- **桌面体验**支持无边框窗口和置顶，也可直接在浏览器打开。面板每分钟自动刷新，支持手动刷新。
- **软件更新**在桌面模式每天检查 GitHub 正式版。可以查看版本说明、手动安装更新或回退到上一可用版本。
- **跨设备用量**候选版提供受邀 GitHub 登录和按设备查看用量的入口，可核对冲突日期、离线修改本机名称。真实账号的双端联测仍待完成。

## 快速开始

### 合成数据演示

用 Python 3.12 或 3.13 在仓库根目录启动。演示在独立的本机端口生成跨年度的合成用量、额度和缓存读数。

```powershell
python tools/demo.py --open
```

### 浏览器模式

在 Windows 上安装 Python 3 后，克隆仓库并启动面板。面板服务使用 Python 标准库。

```powershell
git clone https://github.com/Justin-Ju-0413/AIUsageTracker-Desktop.git
cd AIUsageTracker-Desktop
python overlay/dashboard.py
```

在浏览器打开面板。页面会读取正在运行的本机 Monitor 和已存在的兼容 `history.json`。两路数据可分别接入。[打开本机面板](http://127.0.0.1:8765)

### 桌面模式

1. 下载并解压上游 Windows x64 便携包 `AIUsageTracker_v2.4.6_win-x64.zip`，为 Monitor 安装 ASP.NET Core 10 Runtime。[上游 v2.4.6 发布页](https://github.com/rygel/AIUsageTracker/releases/tag/v2.4.6)
2. 将 `overlay/` 下的所有文件复制到便携包根目录，与 `Monitor/` 和 `Tracker/` 同级。
3. 如需无边框窗口，在当前 Python 环境运行 `python -m pip install pywebview`。启动器优先尝试 pywebview，并以 Microsoft Edge 应用窗口作为回退。
4. 需要 Token 趋势时，可另行安装 TokenUsageWidget，或用 `AI_USAGE_TRACKER_HISTORY` 指向已有的兼容历史文件。
5. 在便携包根目录，用同一 Python 环境启动面板。

   ```powershell
   pythonw launch.pyw
   ```

`launch.pyw` 启动或复用 Monitor 和面板服务，并在检测到 TokenUsageWidget 时启动采集器。pywebview 窗口可通过 `Ctrl+Alt+W` 关闭。

默认采集器冷启动时，如果 `%APPDATA%\token-usage-widget\codex-sync\StartTokenMonitor.exe` 已安装，启动器会通过它同时启动 Codex 同步。自定义采集器路径优先。

<details>
<summary>计划任务与旧版启动方式</summary>

`start-monitor.vbs` 调用已配置的 `AIUsageTracker` Windows 计划任务，任务应运行 `pythonw launch.pyw`。`start-silent.vbs` 先通过同一启动器准备 Monitor，再打开上游 WPF Tracker。这个入口使用 PATH 中的 `pythonw.exe`，也接受 `AI_USAGE_TRACKER_WIDGET_PYTHON` 指定的解释器。

</details>

### 软件更新

用桌面启动器打开面板后，点击顶部的「更新」。面板默认后台检查正式版本，也可以关闭自动检查。看到更新后，点击「更新并重启面板」并确认安装。新版通过启动检查后，当前窗口会自动重新加载。需要时可以在同一处回退到上一版。

更新检查优先读取正式 Release 附带的版本清单。手动连续检查时，面板可复用一分钟内的成功结果，并标注本机缓存。检查失败时会显示上次成功检查时间。GitHub 限流时，面板按本机时间显示最早重试时间。

网络连接中断、超时、域名解析失败或更新服务暂不可用时，开启自动检查的面板会在 15 分钟后补查一次，若仍失败则再等 1 小时补查。持续失败时恢复每天检查，成功后重置重试次数。较短的手动等待时间和预计自动检查时间分开显示。关闭自动检查后不会自动补查，手动检查仍可用。安全连接或清单校验失败时不会加快请求频率。

更新文件直接从本项目的公开 GitHub Release 下载，用量、订阅额度和本地配置保留在原位置。OTA 覆盖面板代码和资源，更新期间 Monitor、TokenUsageWidget 和 Codex 同步进程可继续运行。涉及桌面启动器或上游依赖的升级按发布说明手动安装。[安装、升级与回退](docs/release.md)

### 用量同步私测

在面板顶部打开「同步」，用受邀的 GitHub 账号登录。核对历史日期范围和设备名称后，点击「确认开启同步」。用同一个账号连接另一台独立采集的 Windows 电脑，在「统计设备」里切换本机、所有同步设备或单台设备。

同步数据包括设备、日期、来源、模型和 Token 汇总。云端合计按各设备采集时记录的自然日计算。面板服务运行期间每五分钟同步一次，也可以点「立即同步」。断网时可打开本机用量和上次完整收到的云端快照。同步窗口显示最近一次成功拉取和最早可重试的时间，日历标明当前区间实际使用的缓存时间。

- **核对用量**。点击「同步」里的「待核对用量」，查看日期、原因、本机和这台设备的云端汇总。差额按本机减云端计算。例如本机 80、该设备云端 160，则差额为 −80。「—」表示缺少可比较的记录，已测得的零用量会显示为 0。
- **保护冲突日**。修订冲突只允许查看。该日的本机记录再次变化时仍暂停上传，其他日期照常处理。完整拉取确认同一设备当天的来源、模型、Token 总量和输入输出明细全部相符后，自动恢复这一天的同步。
- **更改本机名称**。填写 1 至 64 个字符并点「保存名称」。离线时保留最后一个名称并显示「待同步」。重新联网后自动提交，其他设备刷新后可见。改名不会复制设备或重算历史。

退出同步会清理本机的登录状态、设备名称、待提交的改名和云端用量缓存。设备标识及按账号隔离的每日修订号和摘要保留，用于防止重复上传和覆盖冲突记录。已同步的云端历史归所属账号管理。[私测部署与验收](docs/release.md#跨设备同步私测)

## 数据来源与配置

| 面板内容 | 数据来源 |
| --- | --- |
| 订阅额度与重置时间 | 本机 AI Usage Tracker Monitor 的 `http://localhost:5000/api/usage/grouped` |
| Token 趋势与明细 | TokenUsageWidget 或其他工具提供的兼容 `history.json` |

| 环境变量 | 用途与默认值 |
| --- | --- |
| `AI_USAGE_TRACKER_HISTORY` | 兼容的历史 JSON 文件，默认为 `%APPDATA%\token-usage-widget\history.json`。 |
| `AI_USAGE_TRACKER_COLLECTOR` | TokenUsageWidget 可执行文件，默认为 `%LOCALAPPDATA%\Programs\TokenUsageWidget\token-usage-widget.exe`。 |
| `AI_USAGE_TRACKER_WIDGET_PYTHON` | 若 pywebview 安装在单独环境，可指定该环境的 `pythonw.exe`。 |
| `DOTNET_ROOT` | 指定 Monitor 使用的 .NET 目录。启动器也会查找 `%LOCALAPPDATA%\dotnet`。 |
| `AI_USAGE_TRACKER_CCUSAGE` | 可选。已安装的兼容 `ccusage.exe` 完整路径，和下一个变量一起开启 Codex 对账。 |
| `AI_USAGE_TRACKER_CODEX_TIMEZONE` | 可选。历史采集所用的 IANA 时区，例如 `Asia/Shanghai`。Windows、采集器和对账应使用相同的自然日边界。 |

面板服务仅监听 `127.0.0.1:8765`。Monitor 的数据库、设置和日志位于 `%LOCALAPPDATA%\AIUsageTracker`，采集器在 `%APPDATA%\token-usage-widget` 保存历史与配置。面板的窗口状态、日志和 Edge 用户数据位于启动脚本所在目录。

日历视图读取本机已保存的历史，当前期间统计到今天。日期或月份没有记录时，折线图保留断点。仪表盘顶部的「今日 Token」和「近 15 天累计」是全来源概览。

### Monitor 旧额度采样归档

桌面启动器会在启动 Monitor 前，把已有额度采样复制到 `usage.db` 内的 `provider_history_archive` 表。归档初始化后，Monitor 更新或精简原表时，SQLite 会在同一次事务中保留被修改或删除的原始值。相同记录重复启动只保存一次，Monitor 仍按上游规则维护在线表。

归档与 Monitor 数据库一起保存在本机，适用于找回被精简的额度采样。可以用 SQLite 打开 `usage.db` 并查询 `provider_history_archive`，按 `fetched_at` 查看原始采样时间，按 `archived_at_utc` 查看归档时间。候选版从启用时仍存在的记录开始归档。若要防止整个数据库文件损坏或被删除，还需要独立的 SQLite 备份副本。

如果现有数据库的归档初始化失败，启动器会把原因写入便携目录下的 `dashboard.log`，面板和 Token 采集仍可启动。使用面板启动器可确保归档初始化先于 Monitor 的精简过程。

## 分析用量

在「用量趋势」中选择「热力图」，再选近 90 天或近 365 天。两个区间均含今天。浅色到深色表示用量从低到高，灰色方格表示已记录零用量，虚线框表示没有记录。点击「单日峰值」直接定位到峰值当天，如果并列则选最近的一天。也可以用左右键切换周、上下键切换日，按回车选择日期，点击「返回区间」取消选择。

- **记录日均**只统计筛选后有记录的日期，包含明确记录为零的日期。旁边的天数显示数据覆盖程度。顶部今日和近 15 天累计仍保留所选设备全部来源的概览。
- **日均环比**截至昨日。90 天视图比较最近 7 天与之前 7 天，365 天视图比较相邻的两个 30 天。每段都按有记录的天数计算日均。任一段无记录或上期均值为零时，面板不显示变化百分比。
- **Token 构成**跟随日期、来源及模型筛选。展开「用量明细」里的色条，可查看各项精确数值和占当前总量的比例。下方切到「模型」再展开某个模型，可查看该模型的构成。

例如某条记录有 100 Token，输入 90，输出 10，其中缓存读取 80。面板将其拆为 80 缓存读取、10 非缓存输入和 10 输出。缓存读取占总量的 80%，占这条记录已核对输入的 88.9%。两个比例使用不同的分母，缓存只计入总量一次。

当输入和输出之和与总量不符，或缺少可靠的输入输出字段时，这条记录的总量保留在「未拆分」中。缺少可核对缓存数据的输入单独列出。云端汇总没有缓存字段，不会把本机的缓存比例套用到其他设备。

## 核对 Codex 用量

切到「本机」，展开顶部的「采集诊断」。仅查看历史更新时间和 Codex 文件进度无需安装额外工具。

| 面板提示 | 如何判断 |
| --- | --- |
| 历史超过 5 分钟未更新 | 空闲期间可能没有新记录。如果仍在使用 Codex，可继续查看文件进度和离线核对结果。 |
| 文件还有字节待读 | 采集器尚未处理完已写入文件的内容。字节数不能直接换算为 Token。 |
| 已读到文件末尾 | 采集器已读完当前文件。如果离线报告仍持续领先，请检查 Codex 同步程序及采集时区。 |
| 无可核对的读取位置 | 兼容历史可能没有记录标准同步文件的读取位置。此时仍能使用历史统计。 |

文件进度只比较历史中登记的读取位置与历史目录下 `codex-sync/feed/rollout-ccusage.jsonl` 的大小。诊断不读取该文件的事件正文，也不会自动重启采集器。切换到云端统计时，面板隐藏本机诊断。

同时配置 `AI_USAGE_TRACKER_CCUSAGE` 和 `AI_USAGE_TRACKER_CODEX_TIMEZONE` 并重启面板服务后，面板每分钟在后台发起一次 `ccusage codex daily` 离线对账。所用版本需支持 `--offline`、`--no-cost`、`--timezone`、`--json` 和日期范围。[ccusage Codex 数据源](https://github.com/ccusage/ccusage/blob/main/docs/guide/codex/index.md)

今天首次出现正差额时，面板会等待下一轮复核。如果各模型都已追平上次的离线读数，只剩新产生的用量待采集，面板显示「采集中」。连续两轮离线总量较高且至少一个模型尚未追平前次读数时，才提示「数据落后」。面板始终使用采集历史的总量。

离线命令在目标区间前后各多查一天，完整校验报告后按自然日裁剪。启用对账后，每次启动和跨日后的首次核对会读取近 365 天的报告，为长区间保留分模型的缓存拆分。其余每分钟的查询只取近 30 天。首次长区间查询失败后，下一轮按 30 天恢复。缓存拆分仅保存在当前进程内存中。

历史核对仍只统计最近 29 个完整自然日。只有至少一侧有记录的日期才计入分母。差异表的正数表示离线报告高于采集历史，负数表示低于采集历史。横线代表缺少记录，0 代表实际记录为零。总量相同但模型分布有差异时也会列出该日。核对结果只供查看，不会改写历史。

Codex 总 Token 包含缓存读取。只有同日、同模型的总量对上后，面板才显示该记录的缓存读取拆分。旧历史或覆盖不全的统计区间会显示「无数据」。订阅额度由 Monitor 独立读取。

## 验证状态

Windows CI 使用 Python 3.12 和 3.13 检查汇总跨日、旧数据兼容、Codex 对账、接口独立失败、启动回退、额度采样归档、JavaScript 语法和便携包可复现性。桌面实机与发布验收见便携包说明。[Windows 验收与打包](docs/release.md)

## 许可证

本仓库的桌面面板、启动脚本及文档采用 MIT 许可证。[本仓库许可证](LICENSE)

上游 AI Usage Tracker 独立发布，本仓库保留其许可声明。TokenUsageWidget、Microsoft Edge 和 pywebview 按各自项目的许可提供。[上游项目](https://github.com/rygel/AIUsageTracker) · [上游 MIT 许可证](upstream/LICENSE)
