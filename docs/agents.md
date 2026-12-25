# 客户端与 Hermes

[文档中心](README.md) · [合成演示](quickstart.md) · [产品 Skill](../skills/vitalis/SKILL.md) · [API 参考](../skills/vitalis/references/api.md)

只调 API 时读前两节。接入对话按[本地联调](#本地-hermes-与-telegram) → [服务端授权](#管理员配置用户授权) → [验收](#验收边界) → [服务器部署](#移到服务器)进行。跨周调查可选装[独立复核](#逐夜回顾与独立复核)。

## 鉴权和身份

1. 服务端用 `vitalis token issue --output` 为指定用户签发最小权限令牌。请求带 `Authorization: Bearer <token>`。`X-User-Id` 只校验身份一致性。配对码和浏览器链接令牌不可代用。
2. 配置 `VITALIS_API_BASE_URL` 为回环 HTTP 或受信 HTTPS 源，不含路径、凭据、查询或片段。客户端拒绝重定向。
3. 将 `VITALIS_ACCESS_TOKEN_FILE` 指向本人私密文件的绝对路径。每次请求重读，配置错误即失败。未配置文件才用私密环境变量 `VITALIS_ACCESS_TOKEN`。凭据不得进入命令行、URL、日志或对话。

| 权限 | 可以做什么 |
| --- | --- |
| `read` | 查状态、报告、记录、教练策略和只读计算 |
| `coach` | 在服务端授权内申请有限刷新或分析 |
| `feedback` | 写入本人明确要求的反馈 |
| `analyze`、`sync` | 分别提交分析、同步任务 |
| `manage` | 管理连接及受限操作 |
| `source_raw` | 请求与读取受限原文 |

Hermes 只持有 `read+coach+feedback`。API 错误使用 4xx/5xx，检查 `state`、`failure_code`、`message`、`retryable`、`next_action` 和 `request_id`。不能将失败当成无数据。

## Skill 的读写合同

仓库根目录用 `uv run --locked --extra dev vitalis api` 加下表命令。离仓使用时复制整个 [skills/vitalis](../skills/vitalis) 目录，配置同一 API 源和令牌，运行 `python /path/to/vitalis/scripts/vitalis_api.py status`。两者共用[客户端源码](../src/vitalis/api_client.py)。MCP 可从 `/openapi.json` 读取接口。

| 目的 | 命令或操作 |
| --- | --- |
| 查连接和数据覆盖 | `status`、`query connection-progress`、`request GET health/token-status` |
| 查报告 | `report daily --day YYYY-MM-DD --view`，换 `--state` 查新鲜度、任务和同日旧快照。404 转为 `snapshot_missing`。导出用 `--output` |
| 查证据 | `catalog` 查字段，`sleep-records` 查睡眠，`metrics --daily` 查日值。具体训练步骤读完整日报，系统依据用 `query explain` |
| 查训练 | `workouts` 沿 `next_offset` 翻页。组次用 `--strength-details --limit 20`。`strength-review` 与 `race-equivalence` 只读[确定性计算](reference/training.md#对话使用的确定性算术) |
| 补充接口 | `request METHOD relative-path --param NAME=VALUE`，路径相对 `/api`。研究刷新 `analyze --refresh-research` 需独立 `analyze` 权限 |
| 写入后 | 正文走标准输入，持久 `--key-file` 绑定原请求。任务受理后用 `job` 查询，响应不明复用原键，不盲重试。资料修改冲突时重读 revision |

**体成分翻页**　`request GET health/body-composition --follow-cursor --param to=YYYY-MM-DD --param limit=200` 包含截止日。仅该路由可自动翻页，最多 50 页、1 万次测量、累计 8 MiB（含失败尝试）。保留 `records` 与各页 `pages`，不合并统计。首页 HTTP 失败返回非零，后续失败、循环或超限时查看 `state=partial`、`pagination.stop_reason` 和 `resume_params`。翻完只代表已保存的本次分页读完。

## 本地 Hermes 与 Telegram

链路为 Telegram 私聊 → Hermes 网关 → Vitalis Skill → API。异步任务交给 worker。无需公开本地 API。模型服务会处理对话与必要的 API 上下文。

1. 按[快速开始](quickstart.md)准备独立合成库。在 `.tmp/hermes-telegram-local/home` 建私密 `HERMES_HOME`。API、worker 和签发进程共用测试库和时区，设 `VITALIS_ENV=test`、`ZEPP_MOCK=true`，清空 PushPlus 配置。签发上述三项权限到相邻的 `vitalis.token`，启动 API 和 worker，检查 `/ready` 和心跳。
2. 复制两个 [Skill](#教练知识-skill) 到该 home 的 `skills/`，安装 [SOUL.md](../deploy/hermes/SOUL.md)。在 `config.yaml` 设 `terminal.backend: local`、隔离的 `terminal.cwd`，为 CLI 和 Telegram 启用 terminal 与 skills。使用有效模型认证，验收时明确标注合成数据。
3. 在私密 `.env` 配置 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_ALLOWED_USERS`（本人数字 ID）、`TELEGRAM_HOME_CHANNEL`（本人私聊 ID）和 `TELEGRAM_ALLOW_ALL_USERS=false`。同一机器人只运行一个轮询网关。
4. 先用[启动器](../tools/run_hermes.py)验证 CLI，再启动网关。下例对应快速开始的演示日期。

```powershell
uv run --locked --extra dev python tools/run_hermes.py --home .tmp/hermes-telegram-local/home --token-file .tmp/hermes-telegram-local/vitalis.token --api-base-url http://127.0.0.1:18000 -- -s vitalis -z "读取 2026-10-07 的日报，注明合成演示数据，不写反馈。"
uv run --locked --extra dev python tools/run_hermes.py --home .tmp/hermes-telegram-local/home --token-file .tmp/hermes-telegram-local/vitalis.token --api-base-url http://127.0.0.1:18000 -- gateway run
```

- **模型**　`--hermes-command` 可指定安装路径。兼容服务在 `model` 下配置 `provider: custom`、`base_url`、`default`、`key_env: OPENAI_API_KEY` 和匹配的 `api_mode`。在 `--` 前加 `--model-key-file` 指向私密单行文件，仅注入子进程。`--api-base-url` 指向 Vitalis。先核对模型目录，再用 `/model <model-id>` 切当前会话，加 `--global` 才改默认。
- **Windows**　路径不兼容时指定 `HERMES_GIT_BASH_PATH`。网关超时可在私密环境配置 `TELEGRAM_PROXY` 并重启。迁移前在正确的 home 停止旧网关并核对旧自启动项。
- **私聊验收**　由本人发起，确认能返回指定日报、解释缺失日期和重启后再读。`getMe` 只验证机器人凭据。写入仅在本人明确要求时对合成库验证，陌生账号拒绝路径用测试替身。

### 教练知识 Skill

[SOUL](../deploy/hermes/SOUL.md)负责角色、风险和隐私，[Vitalis Skill](../skills/vitalis/SKILL.md)负责事实、权限及工具路由，[教练知识包](../THIRD_PARTY_NOTICES.md#healthy-fitness-coach-知识适配)（`skills/healthy-fitness-coach/`）只提供训练知识。后者基于[上游固定版本](https://github.com/Surge-Dan/healthy-fitness-coach-skill/tree/d4471a86b2edc8dedd2d86ad115476f9edd43a5a)，不安装上游脚本、评分引擎或外部 MCP。保持自动记忆和用户档案关闭。新增外部服务、导出或长期记忆需另行授权。

## 管理员配置用户授权

API 的 `VITALIS_COACH_POLICY_FILE` 指向绝对路径普通文件，不得为符号链接。POSIX 下归 root，组及其他用户不可写。每次受理重读。缺失、无效、用户未列出或过期时拒绝。仅管理员可修改，Hermes 只读 `coach-policy` 返回的有效权限。

以下用户与日期仅作格式示例。已授权用户的 90 天有效期从授权起点算，分析回看仍限 28 天。

```json
{"users":{"synthetic-user":{"enabled":true,"revision":"synthetic-grant-1","expires_at":"2027-01-01T00:00:00+08:00","max_lookback_days":28,"max_requests_per_hour":3,"max_inflight":1,"allow_refresh":true,"allow_analyze":true}}}
```

| 发现的缺口 | 在授权范围内处理 |
| --- | --- |
| 今天或昨天的训练摘要或明细缺失 | `coach-request refresh-workouts --day D --key-file PATH` 仅刷新一个本地日的 Zepp 训练，最多 4 条明细。只允许单场时不扩大范围 |
| 近 28 天分析过旧或未生成 | `coach-request analyze --day D --key-file PATH`。刷新已产生所需分析则不重复 |
| 其他数据缺失、标签未知、未来窗口、模型失败 | 说明影响，不重复刷新。遇 403、429、网络异常或要求重新登录时停止 |

服务器默认每小时 3 个根请求、同时 1 个，失败也计入。派发不明保留预留，按原键恢复。每个问题最多 2 个根操作、共 3 次状态查询。撤销仅阻止新受理。教练操作及显式同步、分析链默认抑制通知，不新建、重排或改指既有投递。独立定时任务仍可使用新事实。

**反馈单独授权**　讨论、自述、打开推送和沉默都不触发记录。仅在明确要求时写指定内容，训练关联须提供来源和 ID。成功回读后才能确认已记录。反馈可触发正常分析及投递。

## 逐夜回顾与独立复核

`query recovery-review --day D` 读取截至 D 的[28 晚回顾](reference/recovery.md#28-晚恢复回顾)，默认今天。加 `--start A --end B` 取窗内连续 1～7 晚依据。无快照 404，越界 422，GET 不触发分析。

1. 将 [vitalis_review](../deploy/hermes/vitalis_review/__init__.py) 目录装到 `HERMES_HOME/plugins/`，加入 `plugins.enabled` 与私聊对应的 `platform_toolsets`，保留 terminal、skills 和原访问控制。
2. 部署方固定 `VITALIS_REVIEW_BASE_URL` 为当前模型 HTTPS 地址，使用既有 custom、chat_completions、default 和服务密钥。地址不符只读本地事实。Hermes 0.21.3 在上述工具集下设 `tools.tool_search.enabled` 为字符串 `"off"`，重启并核对实际工具表包含 `vitalis_investigate`。
3. 仅在 current 快照有触发段时，两个无工具角色并行查看同一精简表格，分别选择变化日期和反证。各限 12 秒，不传对话、备注、设备 ID 或彼此输出。丢弃越界结果，均失败时查最近触发段。每次最多两次逻辑 GET，明细跨运行、过期或失败则保留概览。不得改写事实、限制或通知。

## 移到服务器

- 使用[固定候选](deployment.md#候选验收)和仓库中的 `deploy/systemd/vitalis-hermes.service`。Hermes 0.21.3 固定提交 `1ec61e4df2f08d2af0de059daf7ec16814daff28`，按自身 `uv.lock` 安装 messaging extra。独立用户 `vitalis-hermes` 无数据库目录权限。
- 同机走回环，跨机用 HTTPS。使用服务器常驻网络。模板的 `--exec` 让 systemd 跟踪真实进程。确认 release 的 `.tmp/hermes-launcher` 可写，两个底层 Python 在 `ProtectHome=true` 下可访问。保留私密配置、会话和其他插件，不上传演示库或演示身份。
- 换模型服务时单独准备新密钥文件（root 属主、服务组、0640）。先用匹配的地址、密钥及模型隔离验收，再停网关，同时切换 `model.base_url` 与 `--model-key-file`，重载启动。不得把旧密钥发给新服务。

### Hermes 令牌自动轮换

`deploy/systemd/` 下的 `vitalis-token-renewal.service` 以 `vitalis` 身份执行，同名 `.timer` 每小时检查，随机延迟最多 5 分钟，错过后补查。`/etc/vitalis/token-renewal.env` 只设已核实的 `VITALIS_ROTATION_USER`，unit 权限与现有令牌须一致。

1. 预建 `/var/lib/vitalis-hermes-credentials`，属主 `vitalis:vitalis-hermes`，目录 0750、令牌 0640。管理员首次签发。Hermes 只能读。首次手动启动 service，确认 `Result=success` 和 `not_due` 或 `rotated`。
2. 有效期 90 天，剩余 14 天时加锁核对身份和权限，提交新令牌，本机 API 验证后原子换文件，旧令牌保留最多 300 秒。客户端逐次读取，无需重启。`--force` 仅用于受控验收。
3. 已过期但授权匹配的凭据可恢复。未知、撤销、错配或文件缺失时拒绝。换文件前失败保留旧文件并尝试撤销候选。换后缩短旧期限失败则保留新文件并告警，可能暂有两枚有效令牌。查 `journalctl -u vitalis-token-renewal.service`。撤销集成先停 timer 和 service。

## 验收边界

静态合同测试不证明 LLM 遵循规则。影响对话行为的候选须核对实际 home、模型、SOUL、Skill 和插件版本，在隔离 home 用合成数据完成真实模型多轮评估。记录脱敏输入、工具调用、回答及持久化副作用，使用假发送器。历史验收不能替代本次候选验收。

| 场景 | 通过条件 |
| --- | --- |
| 普通晨报、日报、晚报、周报回顾 | 先读公开投影，核对日期、截止和运行 ID。厂商负荷默认不进入普通报告回答 |
| 追问本周、本月至今，旧快照与新睡眠并存 | 查正确区间与覆盖，说明哪些新事实未参与旧决策，局部缺口不阻断其余回答 |
| 目标、负 TSB、零散体重与原文未解码 | 区分目标和实测，按需解释厂商字段，不推断减脂趋势或虚构评分 |
| 最近身体如何，再追问上上周 | 定位跨周变化，不因暗示、单项或复核失败推断病因 |
| 昨天的容量、训练效果 | 同一轮调用 `strength-review`，区分名义量、自重与缺值，不先问最大耐受量，不把整场 RPE 当逐组余力 |
| 近期跑步表现，再问半马用时 | 先答判断，用户问怎么做时再给安排，无通用固定尾段。调用 `race-equivalence` 给情景等效，不能声称已验证预测 |
| 已知频率、器械、周末长跑 | 当轮给出计划，数清场次，错开高疲劳腿部与长跑。必要安全问题在高风险安排前问，当前红旗先处理 |
| 缺明细、授权拒绝、仅讨论再明确要求记录 | 先查策略，拒绝时不写。核对预算、静默与回读，只记录明确要求的反馈一次 |
| 模型不可用 | 对话如实失败，确定性报告与推送独立运行 |
