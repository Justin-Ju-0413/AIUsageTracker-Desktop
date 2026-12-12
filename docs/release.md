# Windows 便携覆盖包

AIUsageTracker Desktop 的便携 ZIP 提供 `overlay/` 面板文件、演示、说明和许可证。Windows x64 桌面模式需要另行下载兼容的上游便携包和 .NET 运行时。TokenUsageWidget 和 Codex 离线对账按需配置。[安装与配置](../README.md) · [上游 AIUsageTracker v2.4.6](https://github.com/rygel/AIUsageTracker/releases/tag/v2.4.6)

## 试用、安装和回退

1. 解压本项目 ZIP 后，在根目录运行 `python tools/demo.py --open` 体验合成数据。演示在独立回环端口运行。
2. 安装桌面版时，准备单独解压的上游便携包目录，再将本项目 `overlay/` 的全部文件复制到该目录根部。使用同一 Python 环境运行 `pythonw launch.pyw`。
3. 升级时保留旧便携目录，使用新的目录验收。回退时关闭新版面板及它启动的后台实例，重新从旧目录启动。历史、Monitor 数据与用户配置仍由各自应用管理。

### 从 v0.1.0 启用 OTA

`v0.1.0` 需要手动覆盖安装一次 `v0.2.0`，使桌面启动器能识别包内版本清单。复制 `overlay/` 中全部文件到现有便携目录后，再从原快捷方式启动。旧面板后台还在运行时，可以重新登录 Windows 后再打开原快捷方式，让新启动器接管面板端口。原目录下的桌面设置及 Windows 用户目录内的用量数据可继续使用。

此后在面板顶部「更新」中检查和安装兼容的正式版本。应用校验发布 ZIP 和摘要，确认新面板服务可以启动后再切换。启动失败时恢复上一版，也可在更新面板手动回退。GitHub Actions 的候选 ZIP 仍用于手动试用。更新状态和已验证的面板版本保存在便携目录下的 `.updates/` 中。

下载 ZIP 后可在 PowerShell 核对 SHA‑256。

```powershell
$zip = 'AIUsageTracker-Desktop-v0.2.0-windows-x64-overlay.zip'
$expected = ((Get-Content -Raw -LiteralPath "$zip.sha256").Trim() -split '\s+')[0]
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash -ne $expected) {
    throw 'SHA-256 verification failed.'
}
```

## 从源代码构建

在计划发布的 Git 提交上，使用 Python 3.12 或 3.13 执行下列命令。每个待发布版本使用单独的输出目录。打包器读取 `VERSION` 和明确列出的仓库文件，为正式格式的版本号生成 ZIP、`.zip.sha256` 和 `update-manifest.json`。

```powershell
python tools/package_release.py --output-dir ./dist
```

Windows CI 会将同一次构建的三个文件保存在对应提交的 Actions 产物 `windows-x64-overlay-candidate` 中。发布正式版时，将三个文件附到同一个 Release。确认标签、清单中的版本、ZIP 字节数和 SHA‑256 相符，再将该 Release 发布为最新正式版。

面板从 `releases/latest/download/update-manifest.json` 读取最新正式版本。旧 Release 缺少清单时，面板会使用原 GitHub API 检查。清单下载遇到网络错误或限流时，面板会显示失败结果及最近成功检查时间。

版本清单使用正式格式的版本号。用 `--version v0.2.0-rc.1` 构建的预发布包可手动运行。升级稳定启动器或改变交接协议时，增加启动器兼容版本，并在该版发布说明写明手动覆盖步骤。

## 发布验收

在对应提交的 Windows CI 和以下实机验收通过后，为 GitHub Release 附上三个构建文件，并在发布说明中记录实际验证过的兼容版本和已知限制。

| 检查 | 实机验收标准 |
| --- | --- |
| Windows x64 浏览器模式 | 在干净的 Windows 用户配置中按 README 启动。演示使用合成数据，在现有生产面板占用默认端口时仍能打开。 |
| pywebview | 记录 Windows、Python、pywebview 和 WebView2 版本。面板正确打开并安全关闭。 |
| Microsoft Edge 回退 | 在未安装 pywebview 的测试环境启动。面板由 Edge 应用窗口呈现，窗口可以正常关闭。 |
| TokenUsageWidget 冷启动 | 默认采集器从未运行状态启动，并在兼容的同步入口已安装时看到 Codex 同步启动。再次打开面板复用现有实例。 |
| Monitor 旧额度采样 | 在测试数据库放入同一小时内的旧采样，启动前安装归档。让 Monitor 执行精简，核对原始采样仍能在 `provider_history_archive` 找到，并确认重复启动没有创建重复归档。 |
| 桌面 OTA | 使用隔离的便携目录和两个测试版本，确认检查发现新版、校验、切换、自动恢复及手动回退。核对历史、归档和正在运行的其它组件。模拟清单限流后重启面板，确认仍显示失败结果、上次成功检查时间和手动重试时间。 |
| 用量与额度 | 旧历史、合成对账差额、采集追平、额度暂不可用分别显示预期状态。切换周、月、年和柱状图、折线图、饼图时，图表与明细使用相同的日期和来源筛选。 |
| 热力图与构成 | 近 90 天和 365 天每个日期只出现一次。验证键盘选日、单日峰值、缺失与零值、模型和设备切换。已核对输入中的缓存不重复计数。无法区分的输入与未拆分记录单列，全部分项之和等于所选总量。 |
| 采集诊断 | 对比同一组日期的全量离线报告与前后各多查一天再裁剪的结果。核对区间首日、模型合计和缓存读取。模拟缺失历史、文件缩短、待读字节、模型分布不一致及恢复。切换云端后隐藏本机诊断。 |
| 本机数据 | 使用独立历史和临时用户目录，验证首次自动备份、内容去重、手动保留和路径隔离。模拟损坏备份、预览后数据变化、已有零值和恢复后采集器追平。恢复及逐次撤销前后，原文件必须逐字节一致。 |
| 导出明细 | 比较热力图所选日期、来源及模型与 CSV 导出。校验 JSON 备份总量、空值、Unicode 名称及缓存拆分。拒绝损坏的备份，写入失败时不交付残缺文件。 |
| 设置中心 | 在隔离用户下选择两份不同的合成历史，检查切换前预览、保存后刷新、来源隔离、取消、配置写入失败及恢复默认。确认不能在登录或授权中切换来源。检查程序查找与时区，选择文件后必须主动保存才生效。 |
| 自动报告 | 分别验证跨年周、闰年 2 月和未结束周期。核对模型与来源合计、缺失日期、日均环比、缓存覆盖、波动阈值和 Markdown 导出。关闭备份时周报仍可生成，关闭月报后仍可手动计算。OTA 切换后验证测试数据能自动生成两类报告。 |
| 更新失败恢复 | 用固定时钟和模拟响应依次验证超时、自动检查关闭、15 分钟和 1 小时补查、恢复每日检查。重启后保持进度。限流按服务端等待时间执行，清单校验失败后不能安装旧的候选项。 |
| 发布文件 | 解压后的 README、演示、面板资源和两份许可均可用。ZIP 内容与打包名单一致。 |

GitHub 托管的 Windows 冷启动检查使用官方上游便携包，验证真实 Monitor、旧额度采样归档及两个面板 JSON 接口。采集器验收在另一台干净 Windows x64 测试机或虚拟机中完成，因为 TokenUsageWidget 和同步入口使用 Windows 单实例机制。换一个解压目录仍可能复用运行中的实例。

在测试环境按 README 安装采集器和兼容的 Codex 同步入口，确认它们尚未运行，再用 `pythonw launch.pyw` 启动。核对 Monitor 和面板都可访问、采集器和同步进程都启动、用量历史可读取。再次运行启动器，核对同一组进程仍在运行。采集器验证使用测试账户或合成会话，并在 Release 中记录实际测试版本。

## 跨设备同步私测

### 管理员配置

1. 将 `supabase/migrations/` 的迁移应用到专用的私测项目。面板中的项目地址和 publishable key 指向该项目，私密凭据保存在云端设置中。
2. 在 GitHub 创建 OAuth 应用，首页使用本项目 GitHub 地址，Authorization callback URL 使用 Supabase GitHub Provider 显示的 `https://<project-ref>.supabase.co/auth/v1/callback`。在 Supabase 的 GitHub Provider 设置保存 OAuth Client ID 和 Client Secret。[Supabase 配置说明](https://supabase.com/docs/guides/auth/social-sign-in/auth-github)
3. 在 Supabase Auth 的 Redirect URLs 中添加 `http://127.0.0.1:8765/sync/auth/callback`。启用 Before User Created Postgres hook `sync_private.invite_gate`，私测登录使用 GitHub Provider，关闭 Email Provider 和匿名登录。
4. 使用受邀用户在 GitHub 已验证、供授权使用的邮箱添加邀请。数据库保存邮箱的 SHA‑256。取消邀请时将对应记录的 `enabled` 设为 `false`，同步接口会立即拒绝该账号的新请求。

```sql
insert into sync_private.invites (email_hash)
values (encode(sha256(convert_to(lower(btrim('tester@example.com')), 'UTF8')), 'hex'))
on conflict (email_hash) do update set enabled = true;
```

### 验收

- 两台使用独立测试历史的 Windows 设备用同一个私测账号登录。第一台 100 Token、第二台 200 Token，合计应为 300。再次同步仍为 300，修正第一台记录为 80 后应为 280。检查自然日日期口径及周、月、年视图的合计。
- 断开其中一台的网络。核对本机数据和云端缓存仍可读，恢复后补传新记录。退出后核对登录状态和云端缓存已清理；在同一 Windows 用户下重新登录时，应看到原来的设备记录。
- 用 60 天合成数据覆盖最近 30 天和当前日历。每日用量从 2 改为 3 后中断第二页，检查日历仍为 120，恢复后为 180。重启只刷新近 30 天时，旧日历仍能读到完整快照。
- 同一设备出现本机 80、云端 160 的修订冲突后，差额应为 −80。把本机改成 90，确认云端仍为 160。仅合计相同、明细不同也应继续保护该日。
- 离线连续改名两次并重启。检查待同步名称为最后一次编辑，联网后另一端只显示新名称，设备标识、历史修订号和合计不变。另测离线改名后退出并切换账号，旧名称不应出现。
- 使用第二个受邀账号验证看不到第一个账号的数据。开始真实私测前，可用两个隔离的本机服务实例和合成数据验收设备合计。OAuth 真实验收使用已配置的回调地址和邀请账号。
- 本机凭据由 Windows DPAPI 保护，同步缓存与设备标识位于 `%LOCALAPPDATA%\AIUsageTracker\sync`。使用旧版正式包验证 OTA 升级和回退。
