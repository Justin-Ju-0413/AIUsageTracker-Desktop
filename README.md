<p align="center">
  <img src="overlay/logo.png" width="112" alt="AIUsageTracker Desktop 标识">
</p>

<h1 align="center">AIUsageTracker Desktop</h1>

<p align="center">在 Windows 上集中查看 AI 用量和订阅额度。按日期、来源和模型回看本机 Token 记录。</p>

<p align="center">
  <a href="#快速开始">快速开始</a> · <a href="#数据来源与配置">数据来源与配置</a> · <a href="#许可证">MIT 许可证</a>
</p>

<p align="center">
  <img src="docs/assets/dashboard-demo.png" width="460" alt="AIUsageTracker Desktop 界面，显示 Token 用量概览、订阅额度、七天趋势和模型排行">
  <br><sub>实际面板截图，使用合成示例数据。</sub>
</p>

## 功能

- **用量趋势**支持今日、近 7 天、近 15 天和近 30 天视图。可以按来源筛选，也可以点选图表中的日期查看当日明细。
- **明细分析**可在来源与模型视图间切换。记录包含输入和输出 Token 时，可展开模型查看拆分用量。
- **订阅额度**集中显示本机 Monitor 提供的额度状态，并在数据可用时显示剩余比例和重置时间。
- **桌面体验**支持无边框窗口和置顶，也可直接在浏览器打开。面板每分钟自动刷新，支持手动刷新。

## 快速开始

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

<details>
<summary>计划任务与旧版启动方式</summary>

`start-monitor.vbs` 调用已配置的 `AIUsageTracker` Windows 计划任务。`start-silent.vbs` 提供使用上游 WPF Tracker 的旧启动方式。

</details>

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

面板服务仅监听 `127.0.0.1:8765`。Monitor 的数据库、设置和日志位于 `%LOCALAPPDATA%\AIUsageTracker`，采集器在 `%APPDATA%\token-usage-widget` 保存历史与配置。面板的窗口状态、日志和 Edge 用户数据位于启动脚本所在目录。

## 验证状态

已使用合成数据检查首页、额度转换、30 天分析，以及历史缺失时的接口响应。浏览器检查覆盖了 7 天趋势、来源筛选、按日查看和展开模型明细。原生窗口、Edge 回退和真实账号采集仍待实机联调。

## 许可证

本仓库的桌面面板、启动脚本及文档采用 MIT 许可证。[本仓库许可证](LICENSE)

上游 AI Usage Tracker 独立发布，本仓库保留其许可声明。TokenUsageWidget、Microsoft Edge 和 pywebview 按各自项目的许可提供。[上游项目](https://github.com/rygel/AIUsageTracker) · [上游 MIT 许可证](upstream/LICENSE)
