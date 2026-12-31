# 运行与排障

[文档中心](README.md) · [发布与回滚](deployment.md) · [安全与隐私](../SECURITY.md)

| 现在要做什么 | 从这里开始 |
| --- | --- |
| 启动服务、处理 401 / 403 / 404 / 503 | [初始化](#初始化与进程) · [常见故障](#常见故障) |
| 手机打不开登录页、账号需重连 | [登录与续期](#zepp-网页登录与重新登录) |
| 没收到报告 | [投递排障](#投递目标与告警) · [晨报](#晨报为什么还在等) · [周报](#周报没有收到时) |
| 记录不全、分析慢、内存高 | [数据流](#数据流与训练明细) · [性能与日志](#日常分析路径与离峰任务) |
| 更正旧记录或恢复数据库 | [定向修复](#定向修复) · [离线回放](#离线回放) · [备份与恢复](#备份与恢复) |

## 初始化与进程

仅体验产品请用[合成演示](quickstart.md)。以下步骤适用于首次配置真实服务。所有进程共用数据库、密钥和时区。默认值见 [config.py](../src/vitalis/config.py)。

1. 在私密服务环境设置 `VITALIS_ENV=production`、`ZEPP_MOCK=false`、`DATABASE_URL` 和 `VITALIS_TIMEZONE`（默认 `Asia/Shanghai`）。生产拒绝合成模式。`VITALIS_TOKEN_ENCRYPTION_KEY` 须是有效 Fernet 密钥，和库分开保存。准备好[登录页地址](#zepp-网页登录与重新登录)。
2. 指向独立新库。以下 Linux 示例使用已安装的锁定环境，`owner` 换成本地用户 ID，令牌写入已有私密目录下的新文件。

```bash
vitalis db init
vitalis user create --id owner
vitalis token issue --user owner --scope read --scope manage --expires-days 1 --output /secure/zepp-setup.token
vitalis doctor
```

**启动服务**　用两个独立进程启动 `vitalis serve` 和 `vitalis worker`。默认 `HOST=127.0.0.1`、`PORT=8000`。确认 `/live` 存活、`/ready` 通过 schema 检查，再用 `vitalis doctor` 核对时区、后端、版本和 worker 心跳。

**配对**　按[连接 Zepp](zepp.md)完成配对。日常查询另签 `read` 令牌，撤销使用签发时的 digest。权限说明见[客户端](agents.md#鉴权和身份)。

## 常见故障

| 症状 | 先检查 |
| --- | --- |
| API 401 / 403 | 令牌文件、绑定用户、到期和权限。登录页另查同源及协议 |
| `/ready` 503 | 核对实际 `DATABASE_URL` 和 schema。不对未知旧库运行初始化 |
| 心跳 `not_seen` 或过期 | worker 是否独立启动、连接同一库、近期退出或耗尽内存。只有 API 的演示不会写心跳 |
| 报告 404 | 核对本地日和报告类型。确无快照时按权限申请分析并等待任务，缺报告不等于零记录 |
| 数据未刷新 | 依次查 `/api/health/token-status`、`/api/data-status`、`/api/jobs/{job_id}` 的 attempt / chunk 和 worker 日志 |
| 运动名称或设备来源有误 | 核对实际加载的 SHA、厂商码、命名空间、原始证据、已存明细和快照，再按[定向修复](#定向修复)预览 |

## Zepp 网页登录与重新登录

- 固定入口是服务源地址下的 `/zepp`。按[管理员指引](zepp.md#管理员如何发起连接)签发设备邀请。反向代理必须同时放行 `/zepp` 和 `/api/connect/zepp/`，保持原始 Host 和真实协议。邀请只在确认时消费，页面移除片段后可收藏。普通登录和 PushPlus 重连链接不授予长期设备访问。
- 邀请最长 10 分钟，认领后当前浏览器访问 30 天。检查是否允许本站 Cookie、是否换了浏览器或使用了隐私窗口。手机丢失时用 `manage` 调用 `POST /api/connect/zepp/device-revocations` 使所有设备和未用邀请失效，之后仅在可信设备重新认领。
- 生产登录页要求 `VITALIS_PUBLIC_URL` 为浏览器可达的源地址，无路径。公网用 HTTPS。私有 IP 的 HTTP 仅用于受控加密网络。反向代理保留真实协议，禁止记录配对路径和查询参数。生产提交必须同源。
- 管理令牌只发往 `VITALIS_API_BASE_URL`。在服务器用回环管理连接时可把登录交给另一受信源。远程管理用 HTTPS 且须与登录源一致。二维码只认显式配置的非本机地址，普通链接由 `ZEPP_PAIRING_TTL_MINUTES` 控制，默认 10 分钟。
- 最近一次同步为 `needs_reauth` 时，worker 每小时尝试用已有登录令牌续期。超时、限流或临时服务故障保留连接等待重试。缺令牌或明确要求重登时，已配置公开地址与 PushPlus 的服务每天最多发一次 24 小时重连链接，并记录 `credential_expired`。自然失效后的续期[仍待实测](plan/zepp-web-login.md)。

## 例行任务

以下时间按服务时区。修改调度后重启 worker 并核对实际注册的任务。

| 任务 | 默认时间或间隔 | 可调参数 |
| --- | --- | --- |
| 夜间同步 | 02:00 | `SYNC_CRON_HOUR`、`SYNC_CRON_MINUTE` |
| [训记训练刷新](reference/training.md#训记只读对照) | 每 5 分钟，默认关闭 | `VITALIS_XUNJI_AUTO_REFRESH`，须已连接真实账户 |
| 同步、分析和投递分发 | 60 秒，最多 900 秒 | `SYNC_DISPATCHER_INTERVAL_SECONDS` |
| 晨报检查 | 每分钟，快速探测 07:30～13:00 | `MORNING_WAKE_START_HOUR`、`MORNING_WAKE_START_MINUTE`、`MORNING_WAKE_END_HOUR`、`MORNING_WAKE_END_MINUTE`，结束须晚于开始 |
| 常规睡眠探测 | 900 秒，快速阶段每人每天最多 22 次 | `MORNING_WAKE_POLL_INTERVAL_SECONDS`（60～1,200）、`MORNING_WAKE_MAX_PROBES` |
| 晚报 | 23:00 | 错过时启动及每 5 分钟补查 |
| 周报 | 周一 10:00，默认关闭 | `VITALIS_WEEKLY_REPORT_ENABLED`、同前缀 `HOUR` 和 `MINUTE` |
| 月报 | 每月 1 日 10:30，默认关闭 | `VITALIS_MONTHLY_REPORT_ENABLED`、同前缀 `HOUR` 和 `MINUTE` |

## 投递目标与告警

日报只供查询。启用推送配置 `VITALIS_PUSH_USER` 和 `PUSHPLUS_TOKEN`。可选的 `PUSHPLUS_ACCESS_KEY` 仅用于查询最终状态，默认最多查 3 次、间隔 60 秒（`PUSHPLUS_QUERY_MAX_ATTEMPTS`、`PUSHPLUS_QUERY_INTERVAL_SECONDS`），查询不会重发。

1. **确定报告日期**　按本地时间核对期次和截止，数据库时间先从 UTC 换算。查 `GET /api/deliveries`、`GET /api/delivery-alerts` 和 `GET /api/reports/daily/state?day=YYYY-MM-DD`。跨午夜的晚报仍查前一天。
2. **定位中断位置**　对照[实际服务版本](deployment.md#运行验收)，从告警与投递原因追溯心跳、同步分片、分析任务、快照和渠道日志。`GET /api/product/metrics` 可查排队、计算和投递耗时。
3. **保留证据**　记录期次、失败类别、版本、合成验收及实际结果。期限内通过原任务恢复，不直接改状态。过期后保留历史，补发须有明确日期和授权。

| 状态 | 处理 |
| --- | --- |
| `missed` 或没有意图 | 依 `worker_not_running`、`snapshot_unavailable`、`delivery_not_created` 查心跳、快照和调度 |
| `deferred` | 看 `sleep_incomplete`、`stored_data_incomplete` 等原因。检查当前同步与投递资格 |
| `failed` | 查 `provider_status`、`send_attempt_count`、`next_attempt_at` 和退避。`render_failed` 要用合成数据检查含反馈链接的完整 PushService 与[运输预算](reports.md#发送前检查) |
| `accepted` | 须业务 `code=200` 且有有效流水号。HTTP 200 本身不足。未配置状态查询时只能确认受理 |
| `uncertain` | 保留原意图并向供应商核对。响应丢失且无流水号时不可自动查询，勿重置次数或新建重发 |
| `delivered` | 仅表示渠道送达，不写入反馈或目标完成 |

**独立告警**　`vitalis-alerts.timer` 每 10 分钟运行 `vitalis alerts check`。晨报目标为快速探测结束后 30 分钟（默认 13:30），晚报目标为次日零点。目标用于告警。午夜后全天检查前日晚报。未受理、明确拒绝、24 小时内分析失败或心跳中断超过 30 分钟时分别去重记录，输入变化自动重排除外。

数据停更与凭据失效由 worker 检查。事件同表保存，当前 `external_channel=unconfigured`，查 API 或 `journalctl -u vitalis-alerts`。是否接第二渠道见[待选事项](plan/delivery-alerts.md)。

### 晨报为什么还在等

晨报当日持续等完整数据，跨日只更新历史。用 `journalctl -u vitalis-worker --since 07:25 --until 13:30` 查看 `morning waiting` 与同步原因。

1. **探测主睡**　仅拉当天 band。快速时段结束或次数用完后改为 30 分钟一次。发现候选且同次心率已覆盖到醒后，静默预取 `readiness/watch_score`。预取最小间隔 5 分钟，醒满一小时后通常每 30 分钟重查，慢速阶段每小时重查。
2. **确认醒来**　醒满 60 分钟复查，按[主睡结束条件](reference/recovery.md#主睡结束)判断。正式同步日志 `reason=device_hour` 为同次心率覆盖一小时，`stable_sleep`、`stable_sleep_device` 分别为账户和单设备交叉确认。
3. **处理迟到**　主睡稳定、账户修订过早或缺项且无可用设备修订时，每 10 分钟复查。当天预取累计 30 次后恢复常规，最近探测或预取失败不加速。`band=unchanged/advanced/regressed/unknown` 只表示同一主睡的末次心率水位变化。
4. **慢速补读**　满一小时、三项预取成功且有效探测仅缺主睡连续证据时，每人每天最多额外两次。缺标记先读一次，有匹配记录从连续起点满 15 分钟复核。失败或空响应恢复常规。重启和醒来修正不重置计数。
5. **同步与放行**　通常同步昨今两天，之前 6 天训练覆盖有缺口则扩到含今天 8 天。失败或取消且无写入可立即重试一次。部分完成或仍缺数据则隔 30 分钟重试。探测引起的静默分析先让行 90 秒，正式同步期间继续让行，保护上限 15 分钟。

发送前重新核验主睡、同步成功、前 7 天训练覆盖、昨夜睡眠 HRV、睡眠静息心率和皮温偏差。皮温零值有效。缺主睡或证据失效继续等待，不发简版。

### 晚报跨午夜

晚报须有当天事实。训练覆盖不足、同步降级或迟到 30 分钟时，只发已有事实，省略建议和变化。若已配置推送且没有该日晚报同步或投递记录，worker 补建一次同步。延期与补建均在 23:00 后 90 分钟截止（通常为次日 00:30，按实际经过时长）。后到训练可由次晨补充。

### 周报没有收到时

先核对 worker 启动时的开关、时区、下次触发、推送目标和来源授权。再依次查 `trigger=weekly` 同步、`delivery_period=weekly` 分析、上一完整周的快照及 `period=weekly` 意图。核对报告结束日、`last_error`、发送次数和流水号。当前缺少跨重启补触发与无意图告警，详见[周报计划](plan/weekly-delivery-reliability.md)。

### 报告反馈链接

仅 `VITALIS_REPORT_FEEDBACK_LINKS=true` 且配置 `VITALIS_PUBLIC_URL` 时，晨晚报附 36 小时有效的一次性链接。服务只保存令牌摘要。本人提交后才记录感觉、RPE、酸痛或标签，等待重算完成后再查新报告。自动匹配不能证明按计划完成。[状态文案](plan/feedback-record-status.md)和[手机验收](plan/feedback-tags.md)仍有待办。

## 数据流与训练明细

启用训记训练刷新后，`workout_poll` 在 worker 启动时和之后每 5 分钟看一次运动摘要，只给绑定账户的变化日期创建 `workout_only` 任务。相同摘要已有任务在运行时跳过。明细迟到时，按相同变更最多排队三次，间隔至少 10 分钟。队列仍由现有分发器消费。日志仅记录排队数或错误类型。

- `GET /api/data-status` 列预期间隔、观测年龄、`freshness`、近 7 天覆盖和 `workout_details` 的完整度与超限时刻。只有索引时另查归档下载和解码。
- 每 30 分钟查周期流。超期时补最近两天，`stream_refetch_queued` 只作去重。超过预期间隔再 6 小时且距补拉至少 1 小时，仍停在同一观测则记录一次 `stream_stale`。本地午夜标记的次日上传日值按 48 小时。手动 HRV、分钟端点、训练、阈值及设备等按需流不告警。
- 例行明细每次最多 4 场，优先补缺。晨晚报跟随同步窗口，夜间和普通手动查近 28 日，显式回填用指定范围。`vitalis api sync --detail-only --detail-limit 4 --key-file PATH` 只补明细。确认任务完成且有进展后，再用新键发下一批。

## 日常分析路径与离峰任务

[日级特征](data-contracts.md#数据集与复现)随采样入库。首次需要补历史或切换时区后用 `vitalis db rebuild-features` 重建。每日 03:30 离峰任务保存前日研究结果和跟踪指标到 `shadow_results`。`POST /api/analysis-runs` 带 `day`、`refresh_research=true` 和幂等键补算，默认静默。`GET /api/intelligence/research/{kind}` 按区间读取。研究结果不改正式决策。

| 瓶颈 | 查看位置 |
| --- | --- |
| 慢同步 | worker 的 `sync chunk` 区分获取、解码、发布。`sync response` 与 `sync samples` 进一步拆分。计时有包含关系，发布耗时不等于持锁时长 |
| 慢分析 | `analysis_runs.compute_seconds`、`peak_rss_mb`。超过 30 秒或新增峰值超过 150 MB 时看 `budget_exceeded` |
| 内存与冻结 | `deploy/systemd/vitalis-worker.service` 软限 500M、硬限 640M。查 RSS、swap、cgroup 和 `high_events`。心跳中断 600 秒触发看门狗，查 journal 线程栈，未完成任务等租约过期重跑 |
| 磁盘 | 分别查库、WAL、缓存和日志。`/var/cache/vitalis-spool` 完成后清理，残留由 tmpfiles 按一天清理。勿自动全库 VACUUM。[历史快照回收](plan/historical-snapshot-storage.md)未完成 |

## 定向修复

只用已验收 release 的 Python 和服务配置。以下命令默认只预览。U 为目标用户，A、B 为本地日期，T 为带时区的截止。核对影响日期、数量、未知项和来源证明。获准写入后暂停所有写入进程，再对相同命令加 `--apply`。

```bash
python -m vitalis.zepp_mapping_refresh --user U
python -m vitalis.zepp_mapping_refresh --user U --strength-weights
python -m vitalis.zepp_source_refresh --user U --start A --end B --as-of T --timezone Asia/Shanghai
```

- **名称与类别**　只更新[目录映射](reference/zepp-data.md#运动与动作目录)。旧命名空间须已有识别来源或同用户匹配的加密 `sport_history` 证明。保留原值、逐秒样本、获取时间、覆盖和用户确认。`catalog_refresh` 包含依赖更正日的已有分析日。
- **力量重量**　同人、同模式、同训练及来源的最新完整加密明细须通过摘要和组序、代码、次数、原重量匹配。已确认、缺原文或不匹配时跳过并计数。
- **设备来源**　最多 180 日，每批最多 14 日独立事务。只重解白名单，保留训练及用户输入，抑制通知。时间、值、单位与原始证据须精确匹配，否则保留并计入 `retained_ambiguous_legacy`。

恢复服务后检查心跳、再次预览、等待受影响分析完成，核对持久化明细、快照和 API。旧快照保留，不用全窗替换来修单流。

## 离线回放

`source-journal` 默认时区为 UTC。显式指定和原分析相同的时区，回放到独立用户 R。生产读取须有授权并加 `--allow-production`。不创建来源凭据、同步尝试或投递。

```bash
vitalis replay source-journal --source-user U --target-user R --start A --end B --as-of T --timezone Asia/Shanghai
vitalis replay diff --source-user U --replay-user R --start A --end B --timezone Asia/Shanghai
```

逐表审阅增删改。`apply` 会替换原用户整个窗口（最多 14 天），仅在完整性已核实且获明确授权后将 `diff` 换成 `apply` 并加 `--confirm`。被替换行保存在 `replay_applications`。恢复用 `vitalis replay undo --application ID --confirm`。两者都重建日级特征并排分析。清理回放数据须遵守[真实记录保护规则](../AGENTS.md)。

## 备份与恢复

遵循[数据库变更决策](deployment.md#数据库变更决策)。仅破坏性迁移需要临时备份。SQLite 使用 WAL，备份和恢复均指定受控目录下不存在的新路径。

```bash
vitalis db backup --output /secure/vitalis-backup.db
vitalis db restore --backup /secure/vitalis-backup.db --database /secure/vitalis-restored.db
```

命令检查 schema、完整性、外键和 WAL/SHM。禁止直接复制运行库或覆盖当前配置库。恢复后先将 `DATABASE_URL` 指向新库执行 `doctor`，确认后启动服务。开发环境仅在明确丢弃非当前测试库时使用 `db reset --database PATH --confirm-discard-local-data`。
