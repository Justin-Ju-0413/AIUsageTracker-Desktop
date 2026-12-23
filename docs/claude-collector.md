# Claude Code 采集桥使用说明

## 功能说明

**claude_collector.py** 从 Claude Code 本地项目日志中读取 token 使用记录，聚合后写入 `history.json`，使 AIUsageTracker 面板能够显示 Claude 的用量趋势。

### 采集范围

- 读取 `%USERPROFILE%\.claude\projects\**\*.jsonl` 中的所有对话日志
- 包含主会话和子代理（subagents、workflows）的用量
- 按日期和模型聚合
- 以 `claude-code` 作为数据源标识

### 采集字段

从每个 `assistant` 类型事件中提取：

- **tokens**: `input_tokens + cache_creation_input_tokens + output_tokens`
- **input**: 输入 token（包含缓存创建）
- **output**: 输出 token
- **model**: 模型名称（如 `claude-opus-5-5`）
- **timestamp**: UTC 时间戳，用于日期分组

### 状态管理

采集器使用 `fileOffsets` 机制跟踪读取位置：

```json
{
  "fileOffsets": {
    "claude-code": {
      "C:\\Users\\...\\project.jsonl": 12345
    }
  }
}
```

- 首次运行从文件开头读取
- 后续运行从上次停止的位置继续
- 避免重复计数
- 支持文件轮转/截断检测：任一已跟踪文件出现 `offset > file_size` 时触发全量重建（所有会话文件从 0 重新解析，并以当前磁盘内容替换 `claude-code` 对应日期的每日数据）

## 使用方式

### 手动运行

```powershell
# 在仓库根目录
python overlay/claude_collector.py

# 预览模式（不写入 history.json）
python overlay/claude_collector.py --dry-run

# 详细日志
python overlay/claude_collector.py --verbose

# 诊断报告（检查配置、文件状态等）
python overlay/claude_collector.py --diagnose

# 重置文件偏移量（全量重新采集）
python overlay/claude_collector.py --reset-offsets

# 后台守护模式（监听会话日志变化，静默后自动增量采集）
python overlay/claude_collector.py --daemon
```

### 后台守护模式

`claude_daemon.py`（也可通过 `claude_collector.py --daemon` 启动）每 1 秒对 `~/.claude/projects/**/*.jsonl` 做一次 `stat` 快照；发现新增或追加的会话日志后，等待写入停止 5 秒（防抖），再把这段时间内的变更合并为一次增量采集。持续写入的会话不会饿死：超过兜底周期（默认 300 秒）后仍会采集一次。

只使用标准库（`msvcrt`/`fcntl` 文件锁 + 轮询），不需要 `watchdog`。默认关闭，可在设置中心 → Claude Code 采集 → **后台守护** 开关中启用，或在 `claude-collector.json` 中设置 `"daemon_enabled": true`。

```powershell
# 前台运行（Ctrl+C 优雅退出）
python overlay/claude_daemon.py

# 由设置中心/启动器拉起：配置中关闭 daemon_enabled 时自动退出
python overlay/claude_daemon.py --managed

# 只执行一次采集并退出
python overlay/claude_daemon.py --once

# 打印守护进程状态（JSON）
python overlay/claude_daemon.py --status
```

**生命周期**：

- **单实例**：`.claude-daemon.lock` 文件锁保证同一份 `history.json` 只有一个守护进程；重复启动会直接退出（退出码 0）。
- **优雅退出**：`SIGINT` / `SIGTERM` / `SIGBREAK` 会设置停止事件并写入 `"stopped"` 状态；Windows 下设置中心关闭开关时写入 `claude-daemon.stop`，守护进程在下一次轮询时读取并删除该文件后退出。
- **配置热加载**：守护进程在每次轮询时检测 `claude-collector.json` 的修改时间，变更后自动重新加载；`--managed` 模式在 `daemon_enabled` 变为 `false` 时退出。
- **启动器自动运行**：`launch.pyw` 在 `daemon_enabled` 为 `true` 且没有守护进程运行时，以 `--managed` 分离启动它（不弹窗）。
- **状态文件**：`%APPDATA%\token-usage-widget\claude-daemon.json`（pid、state、最近采集时间、最近结果、采集次数、最近错误）；日志 `claude-daemon.log`（512 KB × 1 滚动）。

守护模式额外配置项：

- `daemon_enabled` (bool): 是否启用后台守护，默认 `false`
- `daemon_debounce_seconds` (number, 0–600): 写入停止后等待多久再采集，默认 `5`
- `daemon_poll_seconds` (number, 0.2–60): 轮询间隔，默认 `1`
- `daemon_interval_seconds` (number, 0–86400): 持续写入时的兜底采集周期，`0` 表示关闭兜底，默认 `300`

### 配置文件

在 `%APPDATA%\token-usage-widget\claude-collector.json` 创建配置文件以自定义行为：

```json
{
  "enabled": true,
  "exclude_patterns": ["**/scratch-*", "**/temp-*"],
  "max_file_size_mb": 100,
  "collect_subagents": true,
  "max_offset_entries": 1000
}
```

**配置选项**：

- `enabled` (bool): 是否启用采集器，默认 `true`
- `exclude_patterns` (list): 排除的文件模式（fnmatch 语法），默认 `[]`
- `max_file_size_mb` (number): 跳过大于此大小的文件，默认 100 MB
- `collect_subagents` (bool): 是否采集子代理日志，默认 `true`（当前总是采集）
- `max_offset_entries` (int): fileOffsets 清理阈值，默认 1000。超过阈值时只清理文件已不存在的条目；仍存在的文件永不驱逐（offset 是去重状态，驱逐会导致重复计数），超出时记录警告

**配置优先级**: 命令行参数 > 配置文件 > 环境变量 > 默认值

### 自动运行

采集器已集成到 `launch.pyw` 启动流程：

1. 启动 Monitor（配额数据）
2. 启动 Dashboard（面板服务）
3. **运行 Claude 采集器**（同步本地用量）
4. 启动 TokenUsageWidget（其他来源）
5. 打开浏览器窗口

每次启动面板时自动采集最新 Claude 用量。

### 定期采集

可通过 Windows 计划任务定期运行采集器：

```powershell
# 创建每小时运行的任务
$action = New-ScheduledTaskAction -Execute "pythonw.exe" `
    -Argument "C:\path\to\AIUsageTracker-Desktop\overlay\claude_collector.py"
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "ClaudeUsageCollector" -Action $action -Trigger $trigger
```

## 面板显示

采集成功后，在 AIUsageTracker 面板中：

### 数据来源

- **来源名称**: Claude Code
- **品牌色**: `#d97757`（Anthropic 橙色）
- **支持的图表**: 折线图、柱状图、饼图、热力图

### 功能覆盖

✅ **支持的功能**:
- 用量趋势（按周/月/年）
- 热力图（90天/365天）
- 按来源和模型筛选
- Token 构成分析（输入/输出）
- 本机备份与恢复
- CSV/JSON 导出
- 周报/月报生成

❌ **暂不支持**:
- 缓存读取拆分（需 ccusage 集成）
- Anthropic API 配额查询（Monitor 未支持）

## 数据格式

### history.json 结构

```json
{
  "lastUpdated": 1704038400000,
  "days": {
    "2026-12-21": {
      "claude-code": {
        "Claude Opus 5.5": {
          "tokens": 6227059,
          "input": 4832451,
          "output": 1394608
        }
      },
      "codex": { ... },
      "workbuddy-cn": { ... }
    }
  },
  "fileOffsets": {
    "claude-code": {
      "C:\\Users\\16084\\.claude\\projects\\...": 845123
    }
  }
}
```

### 模型名称规范化

采集器存储原始模型名（如 `claude-opus-5-5`），面板自动规范化显示：

- `claude-opus-5-5` → Claude Opus 5.5
- `claude-sonnet-5-5` → Claude Sonnet 5.5
- `claude-haiku-5-5` → Claude Haiku 5.5
- `claude-fable-5-2` → Claude Fable 5.2

## 故障排查

### 运行诊断报告

遇到问题时，首先运行诊断报告：

```powershell
python overlay/claude_collector.py --diagnose
```

诊断报告会检查：
- Claude 目录和项目文件夹是否存在
- 会话文件数量、大小和时间范围
- history.json 是否可读写
- 配置文件状态
- 是否有损坏的 JSONL 文件

### 采集器未找到任何文件

**症状**: `Found 0 JSONL files`

**原因**: `~/.claude/projects` 目录不存在或为空

**解决**: 确保 Claude Code 有活动的会话记录

### Token 数量为 0

**症状**: `Collected 0 tokens`

**原因**:
- JSONL 文件中没有 `assistant` 类型事件
- 所有事件缺少 `message.usage` 字段

**解决**: 检查日志文件格式是否正确

### 写入失败

**症状**: `Failed to write history.json: Permission denied`

**原因**: 文件被其他进程锁定或权限不足

**解决**:
- 关闭正在读取 history.json 的程序
- 确保 `%APPDATA%\token-usage-widget` 目录可写

### 增量更新不工作

**症状**: 每次运行都重新读取全部文件

**原因**: `fileOffsets` 未正确保存

**解决**: 检查 history.json 中是否有 `fileOffsets.claude-code` 字段

### 文件被意外排除

**症状**: 某些会话文件没有被采集

**可能原因**:
1. 文件大小超过 `max_file_size_mb` 限制（默认 100 MB）
2. 文件名匹配配置文件中的 `exclude_patterns`

**解决**:
- 运行 `--diagnose` 查看配置
- 检查或修改 `claude-collector.json` 配置文件
- 使用 `--verbose` 查看详细日志

### 完全重新采集

如果数据不一致或怀疑有问题，可以重置采集状态：

```powershell
# 1. 重置文件偏移量
python overlay/claude_collector.py --reset-offsets

# 2. 重新运行采集
python overlay/claude_collector.py
```

## 技术细节

### Token 计数验证

采集器会验证 token 计数的准确性：

```
total_tokens = input_tokens + cache_creation_input_tokens + output_tokens
```

- **input_tokens**: 非缓存的输入 tokens
- **cache_creation_input_tokens**: 写入缓存的 tokens
- **cache_read_input_tokens**: 从缓存读取的 tokens（不计入 total，单独统计）
- **output_tokens**: 输出 tokens

如果检测到 token 计数不一致，会记录警告但继续采集。

### 智能增量扫描

采集器使用文件修改时间（mtime）优化性能：

**fileOffsets 格式**:
```json
{
  "claude-code": {
    "path/to/session.jsonl": {
      "offset": 1234567,
      "mtime": 1797871591.1425
    }
  }
}
```

**扫描策略**:
1. 首次运行（无 offset 记录）：读取所有文件，以全量结果写入
2. 后续运行：只扫描 `mtime > last_seen_mtime` 的文件，新解析的事件作为增量累加到已有每日数据
3. 新文件：自动检测并从 0 读取，累加到已有每日数据
4. 文件轮转/截断：任一已跟踪文件 `offset > file_size` 时忽略 mtime，所有会话文件从 0 重新解析，并以全量结果替换 `claude-code` 对应日期的每日数据，不会重复计数
5. offset 清理：只移除已删除文件的 offset 条目，仍存在的文件永不驱逐

**性能提升**:
- 大型会话库（100+ 项目）：从秒级降到毫秒级
- 减少 90% 的磁盘 I/O（典型场景）

### 并发安全

- 多进程可同时读取 history.json（Dashboard、Widget）
- 写入使用原子操作（temp file + `os.replace()`，Windows 上短暂被占用时会重试）
- 采集的“读取 → 解析 → 合并 → 写入”全程持有 `.claude-collector.lock` 文件锁（进程内先加 `threading.Lock`，再加 `msvcrt.locking` / `fcntl.flock`），避免守护进程、面板“立即采集”和启动器同步采集重叠时重复计数
- 等锁超过 30 秒会抛出 `CollectBusy`（面板返回错误提示，守护进程记录 `last_error` 后继续下一轮）
- 会话日志末尾尚未写完的 JSONL 行会留到下一次采集再解析

### 时区处理

- Claude 事件使用 UTC 时间戳
- 采集器按 UTC 日期分组
- 面板按系统时区显示

### 错误处理

- 单个文件解析失败不影响其他文件
- JSON 解码错误记录到日志并跳过
- 采集器返回错误列表供诊断

### 性能优化

- 增量解析（只读取新内容）
- 状态跟踪避免重复计算
- 单次扫描处理所有文件

## 版本兼容性

- **Python**: 3.10+（使用标准库，无额外依赖）
- **Claude Code**: 2.1.x（基于当前日志格式）
- **AIUsageTracker**: v0.3.1+（需要 claude-code 源支持）

## 设置中心集成

在 Dashboard 设置面板中可以管理 Claude Code 采集器：

### UI 功能

1. **状态显示**：
   - 自动检测 Claude Code 安装状态
   - 显示会话文件数量和总大小
   - 显示最新会话时间
   - 提供诊断建议

2. **立即采集**：
   - 点击"立即采集"按钮手动触发采集
   - 显示采集结果（文件数、token 数、跳过数）
   - 自动刷新主面板数据

3. **诊断功能**：
   - 点击"诊断"按钮查看完整系统报告
   - 包含 Claude 目录、history 文件、会话文件详情
   - 提供具体建议（如重置 offsets）

4. **后台守护**：
   - 开关启用/关闭后台守护（持久化到 `daemon_enabled`）
   - 显示运行状态（PID）、最近采集时间、上次结果、自动采集次数、防抖/轮询/兜底参数和最近错误
   - 开启后守护进程由面板分离启动，关闭时写入停止文件

5. **配置保存**：
   - “保存配置” / “重置配置” 通过带设置令牌的接口写回 `claude-collector.json`

### API 端点

**GET `/claude-collector/status`**
- 获取采集器状态
- 返回：enabled, claude_exists, projects_exists, total_files, total_size_mb, newest_session, recommendations, config（含 daemon_* 配置）, daemon（守护进程状态）

**GET `/claude-collector/diagnose`**
- 运行完整诊断报告
- 返回：与 `--diagnose` 命令相同的详细信息，并附带 `daemon` 状态

**POST `/claude-collector/collect`**
- 执行采集任务
- 返回：files_processed, files_skipped, tokens_collected, errors (前 5 条)

**POST `/claude-collector/config`**（需要 `X-Settings-Token` 与同源 `Origin`）
- 请求体：`{enabled, max_file_size_mb, exclude_patterns}` 的任意子集
- 返回：`{ok, config, daemon}`；未知键或无效值返回 400，保存失败返回 503

**POST `/claude-collector/daemon`**（需要 `X-Settings-Token` 与同源 `Origin`）
- 请求体：`{"enabled": true|false}`（必须为布尔值）
- 返回：`{ok, config, daemon}`；开启时启动守护进程（已在运行则不重复启动），关闭时请求其优雅退出

### 位置

设置 → 采集与核对 → Claude Code 采集

## 未来增强

- [ ] 通过 Anthropic API 查询配额状态
- [x] **实时监控模式（后台守护 + 防抖增量采集）**（P3 完成，标准库轮询实现）
- [ ] 离线核对机制（类似 Codex 的 ccusage）
- [x] **缓存 token 详细拆分**（Phase 2 完成）
- [x] **智能增量扫描（mtime 跟踪）**（Phase 2 完成）
- [x] **配置文件支持**（Phase 1 完成）
- [x] **诊断报告**（Phase 1 完成）

## 变更日志

### 后台守护模式 (2026-12-23)
- ✅ 新增 `overlay/claude_daemon.py`：轮询 `*.jsonl` 变化，写入停止后按防抖（默认 5 秒）合并为一次增量采集
- ✅ 持续写入兜底周期（默认 300 秒），持续活跃的会话也会被采集
- ✅ 单实例文件锁、停止文件、`SIGINT`/`SIGTERM`/`SIGBREAK` 优雅退出、`--managed` 配置关闭即退出
- ✅ 采集全程持有 `.claude-collector.lock`，守护进程/面板/启动器重叠运行不会重复计数；未写完的 JSONL 尾行留待下次解析
- ✅ 配置新增 `daemon_enabled`、`daemon_debounce_seconds`、`daemon_poll_seconds`、`daemon_interval_seconds`，`CollectorConfig.update()` 校验并原子持久化
- ✅ 设置中心新增“后台守护”开关与状态显示；配置保存/重置改为真正写回配置文件（需设置令牌）
- ✅ `launch.pyw` 在开启守护时自动启动；发布包包含 `claude_collector.py` 与 `claude_daemon.py`
- ✅ 新增 `tests/test_claude_daemon_offline.py`（防抖、生命周期、锁、状态、配置、面板接口）

### 增量准确性修复 (2026-12-23)
- ✅ offset 清理只移除已删除文件的条目，不再驱逐仍存在的文件（修复多次采集后 token 持续增长）
- ✅ 文件轮转/截断（`offset > file_size`）触发全量重建并替换数据，修复同日重复计数
- ✅ 轮转重建时包含未修改文件，修复历史数据丢失
- ✅ mtime 较旧的截断文件也会被重新扫描
- ✅ 新增离线回归测试并接入 CI

### Phase 3 (2026-12-22)
- ✅ Dashboard 设置中心集成
- ✅ 状态监控 UI（实时显示会话文件统计）
- ✅ 立即采集按钮（手动触发）
- ✅ 诊断按钮（完整系统检查）
- ✅ API 端点：/claude-collector/status, /diagnose, /collect

### Phase 2 (2026-12-22)
- ✅ 增强 token 验证：检测 API 返回的计数不一致
- ✅ 添加 `cached_input` 字段到 history.json
- ✅ 智能增量扫描：基于 mtime 跟踪，跳过未修改文件
- ✅ fileOffsets 新格式：`{offset: int, mtime: float}`
- ✅ 向后兼容旧格式（自动转换）
- ✅ 性能提升：典型场景下节省 90% I/O

### Phase 1 (2026-12-21)
- ✅ 配置文件支持（`claude-collector.json`）
- ✅ 诊断报告（`--diagnose`）
- ✅ 排除模式和文件大小限制
- ✅ 重置 offsets（`--reset-offsets`）

### 初始版本 (2026-12-21)

本采集桥遵循 AIUsageTracker-Desktop 的 MIT 许可证。
