# AIUsageTracker Desktop

面向 Windows 的中文 AI 用量桌面面板。它将 AI Usage Tracker Monitor 提供的额度与 TokenUsageWidget 采集的本地 token 历史集中展示，支持按日期、来源和模型查看用量。面板可以在浏览器中打开，也可以作为无边框桌面窗口运行。[上游 AI Usage Tracker](https://github.com/rygel/AIUsageTracker)

## 快速开始

在 Windows 上使用 Python 3。在仓库根目录运行以下命令，然后打开浏览器中的 [用量面板](http://127.0.0.1:8765)。Dashboard 服务使用 Python 标准库。

```powershell
python overlay/dashboard.py
```

额度来自本机 Monitor 的 `http://localhost:5000/api/usage/grouped`。趋势及模型明细来自 TokenUsageWidget 的 `history.json`。运行对应的数据来源后，面板会在刷新时读取数据。

### 桌面模式

1. 从上游下载并解压 Windows x64 便携包 `AIUsageTracker_v2.4.6_win-x64.zip`。为 Monitor 安装 ASP.NET Core 10 Runtime。[上游 v2.4.6 发布页](https://github.com/rygel/AIUsageTracker/releases/tag/v2.4.6)
2. 把 `overlay/` 下的六个文件复制到解压后的根目录，与 `Monitor/`、`Tracker/` 等目录同级。
3. 如需无边框窗口，在当前 Python 环境运行 `python -m pip install pywebview`。启动器优先使用 pywebview，失败时尝试用 Microsoft Edge 应用窗口打开面板。
4. 如需本地 token 历史，可另行安装 TokenUsageWidget，或将已有的兼容 `history.json` 路径设为 `AI_USAGE_TRACKER_HISTORY`。
5. 在便携包根目录使用同一 Python 环境启动。

   ```powershell
   pythonw launch.pyw
   ```

`launch.pyw` 启动或复用 Monitor 和 Dashboard，并在发现 TokenUsageWidget 时启动采集器。pywebview 窗口支持通过 `Ctrl+Alt+W` 关闭。`start-monitor.vbs` 可调用已配置的 `AIUsageTracker` Windows 计划任务。`start-silent.vbs` 提供使用上游 WPF Tracker 的旧启动方式。

## 本地配置与数据

| 环境变量 | 用途与默认值 |
| --- | --- |
| `AI_USAGE_TRACKER_HISTORY` | 兼容的 token 历史 JSON 路径，默认为 `%APPDATA%\token-usage-widget\history.json`。 |
| `AI_USAGE_TRACKER_COLLECTOR` | TokenUsageWidget 可执行文件路径，默认为 `%LOCALAPPDATA%\Programs\TokenUsageWidget\token-usage-widget.exe`。 |
| `AI_USAGE_TRACKER_WIDGET_PYTHON` | 若 pywebview 安装在单独环境，可指定该环境的 `pythonw.exe`。 |
| `DOTNET_ROOT` | 指定 Monitor 所用的 .NET 目录。启动器也会查找 `%LOCALAPPDATA%\dotnet`。 |

Dashboard 只在本机 `127.0.0.1:8765` 监听。上游 Monitor 将数据库、设置和日志写入 `%LOCALAPPDATA%\AIUsageTracker`。采集器在 `%APPDATA%\token-usage-widget` 下保存历史与配置。面板的窗口状态、日志和 Edge 用户数据与启动脚本存放在同一目录。

## 验证

合成数据测试覆盖了 Dashboard 首页和 JSON 接口、额度转换、30 天分析、无记录日期与历史读取失败时的响应。浏览器测试覆盖了 7 天趋势、来源筛选、按日查看和展开模型明细。Windows 原生窗口、Edge 回退和真实账号采集仍待联调。

## 许可证

本仓库的桌面面板、启动脚本及文档采用 MIT 许可证。[本仓库许可证](LICENSE)

上游 AI Usage Tracker 独立发布，许可声明随本仓库留存。TokenUsageWidget、Microsoft Edge 和 pywebview 按各自项目的许可提供。[上游发布页](https://github.com/rygel/AIUsageTracker/releases/tag/v2.4.6) · [上游 MIT 许可证](upstream/LICENSE)
