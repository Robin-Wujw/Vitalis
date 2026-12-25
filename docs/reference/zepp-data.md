# Zepp 数据源与协议

[文档中心](../README.md) · [账号连接](../zepp.md) · [数据合同](../data-contracts.md) · [API 参考](../../skills/vitalis/references/api.md)

查本地有什么用[查询目录](#查询目录)，解释缺口看[补充数据与可取性](#补充数据与可取性)，判断样本来自哪里看[多设备来源核对](#多设备来源核对)。支持某个字段不代表账号有记录，合成用例不能证明真实设备可用。

## 登录与同步边界

网页登录采用两步协议，先换取 `access` 再换取应用令牌。仅当 `result=ok` 且 `app_token`、`login_token`、`user_id` 齐全才接受。两种令牌加密保存，`AuthToken.refresh_token` 保存后者。仅使用账号返回且获准的 HTTPS `api-mifit*.zepp.com` 或 `api-mifit*.huami.com` 源，拒绝凭据、路径、查询和任意端口。区域主机不能证明国家代码。未保存到期时间时 `token_expires_at` 为空。[真实续期仍需验证](../plan/zepp-web-login.md)。

[同步任务](../zepp.md#同步与任务)冻结时区，恢复执行时仍用原时区。HRV 请求按包含两端的本地日期转换 UTC 毫秒。逐样本记录保留原观测时间，合成日聚合不能证明设备级覆盖。

| 目的 | `POST /api/sync-jobs` 参数 |
| --- | --- |
| 完整同步 | 不传 `streams`。查任务状态与覆盖分别用 `/api/jobs/{job_id}` 和 `/api/data-status` |
| 指定流 | 例如 `{"days":7,"streams":["sleep","workouts"],"decode_dense_files":false}`。名称取自目录，顺序不影响幂等身份。拒绝空、未知或与专项模式混用 |
| 补训练明细 | 用 `detail_only`、`detail_limit` 分批，摘要专项不顺带拉明细。单场先落盘再流式解析，超过 32 MB 或 25 万样本记 `resource_limit` |

## 查询目录

普通查询需 `read`，只读已保存事实。`GET /api/sources/zepp/schema` 提供运动代码、圈段列、单位、资格及 14 项 MCP 映射。`GET /api/health/catalog` 列字段与仅保留原文的流。下表省略 `/api` 和默认 GET。

| MCP 工具 | HTTP 路径 | 内容 |
| --- | --- | --- |
| `daily_summary` | `/health/daily-summary` | 日总量、可选小时和分钟步数、活动码 |
| `heart_rate` | `/health/heart-rate` | 分钟序列、空槽、均值、极值和覆盖 |
| `sleep` | `/health/sleep` | 主睡、午睡、阶段和睡眠窗样本。另列同日 readiness、ODI |
| `list_workouts` | `/workouts` | 按类型、家族、来源过滤，limit/offset 分页 |
| `workout_detail` | `/workouts/{id}/sections` | 选读摘要、圈段、分段、流及轨迹 |
| `body_composition` | `/health/body-composition` | 本人测量，按日期和游标分页 |
| `training_thresholds` | `/health/training-thresholds` | 事件与运动估值、VO₂max、负荷历史 |
| `health_metrics` | `/health/summary/{category}` | 9 类指标、日统计、趋势及样本 |
| `workout_stats` | `/workouts/statistics` | 分组趋势和区间纪录 |
| `period_summary` | `/health/period-summary` | 活动、睡眠、运动、恢复及各自覆盖 |
| `profile` | `/sources/zepp/profile` | 档案和可公开设备字段 |
| `describe_schema` | `/sources/zepp/schema` | 完整目录 |
| `raw_request` | `POST /sources/zepp/raw-requests` | 另需 `source_raw`，按 `result_url` 取结果 |
| `auth_status` | `/health/token-status` | 凭据元数据与验证状态，不含令牌 |

独立来源的睡眠、样本和日事实分别读 `/health/sleep-records`、`/health/metrics/{metric}`、`/health/daily-metrics`。`no_data` 仅说明本地缺记录。

### 查询预算与原文

- 健康摘要可查超过 730 天的历史，窗口须能转为服务时区对应的 UTC 区间，倒置或溢出返回 422。分钟活动最多 31 天。按截止选最新来源日版本，完整窗口按来源算趋势。
- 单请求限 5 万条紧凑记录、5 万个指标来源日单元、200 万次样本读取、16 MiB 紧凑输入和 32 MiB JSON 输出。周期摘要健康部分共用预算，重复读取也计数。训练部分另限 1 万场，超出标 `truncated`。超预算 413，缩窗结果只代表局部。
- 原始请求只允许已认证区域主机上的有界 GET，本人路径用 `users/me`，禁止覆盖主机、身份或凭据。worker 使用幂等键、租约和账号隔离，原文加密，输出递归去除凭据。展开 JSON 最多 2 MiB，待完成 202、超限 413、失败 502。`/raw-records` 先列元数据，每次最多 100 条，再按 ID 读取。未核实编码保持 `raw_unverified`。Hermes 无原文权限。

## 补充数据与可取性

### 活动与睡眠

- **日汇总**　步数、距离、热量和活动分钟按来源、设备、单位及资格汇总。同日多候选总量为空并标 `ambiguous_daily_records`。`activity_modes` 按原码累计，距离只计已知部分，重叠阶段不给确定总量。3 字节活动须 1,440 槽位、时区、整日和时段总量均对账才开放步数。8 字节及未对账布局保留未知。
- **目标**　`burningDurationGoal` 与 `totalBurningDuration` 对应燃脂心率区间（资源 `goal_fatbure_daily`、`goal_set_fatbure_tip`），后者仅接受 0～1,440 分钟。通用活动仅认 `activeMinutes`。[历史来源修复](../plan/daily-metric-provenance-repair.md)不能用单流覆盖完整窗口。
- **主睡**　`dt` 为 REM，`is`、`lb` 为入睡潜伏与醒后离床分钟，`obt`、`ebt` 相对醒来日当地午夜。两侧时间关系误差各在 1 分钟内才派生 UTC 上下床时刻、卧床分钟和效率（睡眠分钟 ÷ 卧床分钟）。直接返回的入睡潜伏独立保留。派生项记录 `calculation_method` 和 `calculation_source_fields`。同一事实重取不刷新年龄，评分与效率不累加。
- **午睡**　`slp.odd_stage` 独立写入 `sleep_supplements`。空数组可确认无记录，缺字段保持未知。连续分段合并，中间清醒不拆场。未知阶段保留原码，不虚构主睡。
- **心率与 HRV**　`hrv` 是手动 SDNN，夜间 RMSSD 来自 `wellness/hrv_rmssd`。`heart_rate/minute_endpoint` 为空还可查 band、SEC_HR 和 ACTIVE_ORIGIN_DATA。`data_hr` 逐本地分钟换算 UTC，优先冻结时区，缺失才用可用的原偏移。同次水位只看该响应。

### 厂商指标与体成分

| 字段 | 解释与限制 |
| --- | --- |
| SPORT_LOAD | `currnetDayTrainLoad` 为日负荷，`wtlSum` 为七日累计，`wtlSumOptimalMin/Max/Overreaching` 为对应区间。零有效，-1 或非法值未知，不跨字段回退 |
| exertion | ATL、CTL 分别为近 7、42 天加权平均，TSB = CTL − ATL，可为负。六项保留 `vendor_load` 与 `vendor_estimate_unvalidated`。`_total` 对应统计选项与权重未核实，不能相加。依据为 `phn_exertion_atl_and_ctl_text`、`phn_training_status_formula` |
| readiness | `value.timestamp` 定观测日，`item.timestamp` 定修订。同日同设备取最新完整修订，旧值不能覆盖新值，255 撤回分量并保留修订标记 |
| Charge | total、physical、mental 分别验值。首末同刻冲突时未知，日峰值与均值趋势分开。ODI 的有效性码仅原样展示 |
| 体重 | `members/-1/weightRecords` 用秒时间戳，只认 `memberId=-1`。BMI 与同期身高、体重差 ≤ 0.15 才采用，否则保留 `vendor_bmi`。不猜 `muscleRate`、`oneFootMeasureTime` 的单位 |
| 体成分分页 | 默认最新，`before` 含当天，`from/to` 可缩窗。沿 `next_cursor` 读取，同刻测量不拆项。翻完本地页不证明云端同步完整 |

Charge stress/insight 与 readiness watch_score_data 以 `retained_raw` 加密保存。未验证内容、AFib 占位值和空响应不进入分析。其它原始探测须分别确认账号有记录、设备支持与编码可解释。[剩余验证](../plan/zepp-opaque-decoding.md)

## 多设备来源核对

`aliases` 只认同一设备目录条目明确关联的 ID、MAC、序列号。`device_type` 不能指定任意设备。`count,device` 段须在过滤无效测量前按顺序展开，总长度不符保持未知。DailyHealth、Charge 的已核实占位和对齐的 `N,app` 不能套用到其他事件。`band_source_records` 按日期、类型、来源、范围和设备保留各路事实。

### App 最终结果与贡献设备

以下证据来自 Zepp 10.8.7-play，基础 APK 摘要 `322c37d71a525db026975a60af7852c063218804a5b3258e91299499122acbcf`。

| 数据 | 可采信的证据 |
| --- | --- |
| band | `MergeStrategy.r` 写 `summary.isMerged=1` 证明心率和活动融合。睡眠、午睡独立检查 `summary.slp.isMerged=1`。账户结果 `device_id=null`，响应头设备仅记 `contributing_device_id` |
| readiness | `qnx0` 与 `bey0` 的 App 分支要求 `readiness/watch_score`、`deviceId=app`、整数 `deviceSource=2`，可选 `deviceType` 也须为整数 2，才归 `user_summary` |
| 压力 | `PressureRecord` 按时槽和主设备优先级选值。`all_day_stress` 为 `user_summary/vendor_selected`，日头只标贡献设备，不能还原被舍弃的样本 |
| 呼吸 | `ct01.a2` 只上传 `measurements` 和时区分段。同分钟后值覆盖前值。完整日 1,440 字节，第 i 字节在 UTC 事件时刻后 i 分钟，缺测不移位。按[主睡窗口](recovery.md#仅供展示的读数)跨 UTC 日裁切，不能借同刻血氧或睡眠猜设备 |

呼吸回读的 `VDevice` 与 Health Connect 的设备类型都不能区分具体硬件。缺证据保留 `unknown`。另见[夜间轨迹对照](https://github.com/lingcang728/ZeppBridge/blob/f0b4de5fdae3f336585fef9dad49734e66fc3f8d/src-tauri/crates/core/src/storage/night_tracks.rs#L81-L96)和[图表选源](charts.md#设备与账户汇总分开查看)。

**归档**　完整同步为窗口内相关归档建分片。仅有 SEC_HR 索引、仅取元数据或 `fileInfo` 单次达到 2,000 项均属部分覆盖。ACTIVE_ORIGIN_DATA 保留有证据的心率及原始活动、睡眠模式。模式与概率不能代替最终分期或压力。空 SN、虚拟来源保持未知。

## 运动与动作目录

- `/run` 按云端目录，分运动入口按设备目录。保留 `vendor_type_id` 与 `vendor_type_namespace`，两者不跨表回退。自由训练、公开水域游泳、户外徒步的设备码 5、7、15 分别对应云端 16、15、22。[运动目录](../../src/vitalis/adapters/zepp/data/sport_modes.json)收录 208 项，排除 -1 占位。无分类证据时归 other，家族 unknown。
- 自动识别只接受明确布尔，`sport_title` 保留标题，`te` 的 0～50 编码除以 10，`heart_range` 保留秒数和上界。`data.summary[].rpe` 仅接受 1～10 非布尔有限数值，依据为 `HistoryRecord.rpe` 和 `manualRPE_`。[RPE 汇总](training.md#用户反馈与主观用力)与厂商估计分开。
- 阈值事件和运动估计分别算同资格首尾差，少于两天或端点歧义时未知。`family_partitions` 按来源和家族聚合，保留配速分母。区间极值不当终身纪录。

### 力量记录

[动作目录](../../src/vitalis/adapters/zepp/data/strength_exercises.json)按 `lap_62[28] → strengthTrainType → actionType` 映射 1,133 个非占位代码。代码 0 和目录外代码保持未知。普通与流式解析共用行解析器。名称、规范动作身份、厂商部位、用户确认和处方资格分别判断。

- `mainPositions/subPositions` 对应 `STBodyPositionView.c` 的 46 个图层，与八类菜单 `levelId` 分开。只解有文字依据的区域。原数组保留重复编号，每组同部位只汇总一次。
- `my91` 与 `p6c0.u` 对应 `lap_62[21/22/23]` 的重量、次数、单位。编码 0/1 为 kg/lb，11/12 先除以 10 再验范围。lb 乘 0.45359237 转 kg。13/14 为 RM/RPE。原值与解码值分开，未知编码不默认 kg。
- `tc20.g` 的自重显示要求有效原值 ≤ 0，且编码为 15 或已核实动作 `selfWeightType=1`。非法哨兵不补零。正重量仍保留负重。详见[力量容量](training.md#力量容量肌群和单次回顾)。

### 更新目录

原始证据留在受控位置，仓库只提交映射和摘要。在仓库根目录核对生成物。

```bash
uv run --locked --extra dev python tools/extract_zepp_sport_catalog.py --assets /secure/zepp/assets --apk /secure/zepp/base.apk --app-version 10.8.7-play --output src/vitalis/adapters/zepp/data/sport_modes.json --check
uv run --locked --extra dev python tools/extract_zepp_strength_catalog.py --catalog /secure/zepp/muscle-zh_CN.json --apkm /secure/zepp/app.apkm --output src/vitalis/adapters/zepp/data/strength_exercises.json --check
```

首次生成去掉 `--check`。运动资源须与 APK 成员逐字节一致。力量目录响应摘要变化时先复核字段、重复编号、占位、语言和全量覆盖，再更新生成器认可的摘要。旧快照需[定向刷新与重算](../operations.md#定向修复)。

协议参考包括 [zepp-mcp](https://github.com/DhavalBhimani44/zepp-mcp/tree/904cc301d63a64da6f633dd8a75b2a612e67240a)、[ZeppBridge](https://github.com/lingcang728/ZeppBridge/tree/a6a805dce7fba941af544e36d251c6d6026a1a21)和 [zepp-dashboard](https://github.com/J-solan/zepp-dashboard/blob/main/docs/zepp-api.md)。来源和许可见[第三方声明](../../THIRD_PARTY_NOTICES.md)。
