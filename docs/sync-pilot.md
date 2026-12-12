# 跨设备同步私测的历史设计

以下是 v0.3.0 候选分支的开发记录，仅用于后续独立验收。v0.3.1 正式版没有云端项目配置，不提供登录、启用同步或上传入口。下列私测流程不能直接在正式版执行。请在后续专用构建中单独评审服务连接与凭据配置。

### 管理员配置

1. 将 `supabase/migrations/` 的迁移应用到专用的私测项目。后续私测客户端需显式连接测试项目，私密凭据仅保存在服务端。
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
