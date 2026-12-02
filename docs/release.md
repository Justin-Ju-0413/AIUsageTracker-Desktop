# Windows 便携覆盖包

AIUsageTracker Desktop 的便携 ZIP 提供 `overlay/` 面板文件、演示、说明和许可证。Windows x64 桌面模式需要另行下载兼容的上游便携包和 .NET 运行时。TokenUsageWidget 和 Codex 离线对账按需配置。[安装与配置](../README.md) · [上游 AIUsageTracker v2.4.6](https://github.com/rygel/AIUsageTracker/releases/tag/v2.4.6)

## 试用、安装和回退

1. 解压本项目 ZIP 后，在根目录运行 `python tools/demo.py --open` 体验合成数据。演示在独立回环端口运行。
2. 安装桌面版时，准备单独解压的上游便携包目录，再将本项目 `overlay/` 的全部文件复制到该目录根部。使用同一 Python 环境运行 `pythonw launch.pyw`。
3. 升级时保留旧便携目录，使用新的目录验收。回退时关闭新版面板及它启动的后台实例，重新从旧目录启动。历史、Monitor 数据与用户配置仍由各自应用管理。

下载 ZIP 后可在 PowerShell 核对 SHA‑256。

```powershell
$zip = 'AIUsageTracker-Desktop-v0.1.0-windows-x64-overlay.zip'
$expected = ((Get-Content -Raw -LiteralPath "$zip.sha256").Trim() -split '\s+')[0]
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash -ne $expected) {
    throw 'SHA-256 verification failed.'
}
```

## 从源代码构建

在计划发布的 Git 提交上，使用 Python 3.12 或 3.13 执行下列命令。打包器按固定名单读取仓库文件，生成 ZIP 和 `.zip.sha256`。

```powershell
python tools/package_release.py --version v0.1.0 --output-dir ./dist
```

Windows CI 也会保留同一次构建的 ZIP 和 SHA‑256，可在对应提交的 Actions 运行中下载 `windows-x64-overlay-candidate`。候选包用于实机验收。正式发布记录以 GitHub Releases 为准。

## 发布验收

在对应提交的 Windows CI 和以下实机验收通过后，为 GitHub Release 附上 ZIP、SHA‑256、实际验证过的兼容版本和已知限制。

| 检查 | 实机验收标准 |
| --- | --- |
| Windows x64 浏览器模式 | 在干净的 Windows 用户配置中按 README 启动。演示使用合成数据，在现有生产面板占用默认端口时仍能打开。 |
| pywebview | 记录 Windows、Python、pywebview 和 WebView2 版本。面板正确打开并安全关闭。 |
| Microsoft Edge 回退 | 在未安装 pywebview 的测试环境启动。面板由 Edge 应用窗口呈现，窗口可以正常关闭。 |
| TokenUsageWidget 冷启动 | 默认采集器从未运行状态启动，并在兼容的同步入口已安装时看到 Codex 同步启动。再次打开面板复用现有实例。 |
| Monitor 旧额度采样 | 在测试数据库放入同一小时内的旧采样，启动前安装归档。让 Monitor 执行精简，核对原始采样仍能在 `provider_history_archive` 找到，并确认重复启动没有创建重复归档。 |
| 用量与额度 | 旧历史、合成对账差额、采集追平、额度暂不可用分别显示预期状态。切换周、月、年和三种图表时，图表与明细使用相同的日期和来源筛选。 |
| 发布文件 | 解压后的 README、演示、面板资源和两份许可均可用。ZIP 内容与打包名单一致。 |

GitHub 托管的 Windows 冷启动检查使用官方上游便携包，验证真实 Monitor、旧额度采样归档及两个面板 JSON 接口。采集器验收在另一台干净 Windows x64 测试机或虚拟机中完成，因为 TokenUsageWidget 和同步入口使用 Windows 单实例机制。换一个解压目录仍可能复用运行中的实例。

在测试环境按 README 安装采集器和兼容的 Codex 同步入口，确认它们尚未运行，再用 `pythonw launch.pyw` 启动。核对 Monitor 和面板都可访问、采集器和同步进程都启动、用量历史可读取。再次运行启动器，核对同一组进程仍在运行。采集器验证使用测试账户或合成会话，并在 Release 中记录实际测试版本。
