# ZeppBridge 能力对照

[改动计划](README.md) · P1 · 状态：候选能力待验证与取舍

## 现在是什么情况

对照 [ZeppBridge 固定版本](https://github.com/lingcang728/ZeppBridge/tree/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src)。下列路径相对该源码目录。候选接口未经本账号验证。先用[已有查询](../reference/zepp-data.md#查询目录)解决问题，沿用当前登录方式，不接官方 OAuth。

## 接下来做什么

### 优先验证已有数据

1. **按变化刷新明细**　对照 `normalizer/change_marks.rs`、`storage/detail_refresh.rs` 与[当前调度](../../src/vitalis/adapters/zepp/sync_coordinator.py)。离线核对列表 `updateTime` 和最新完整明细版本。先补缺与变动，失败退避，保护旧完整值和纠错。首次、缺标记、定期复核仍按窗口。用单组改重、陈旧列表、部分明细、跨日与重启统计节省请求和漏更。
2. **[运动后心率](../reference/training.md#训练后观测与个人关联)**　区分晚报截止时已有的同设备配对和后续补齐，核对归档到达时间、短窗查询成本及私密预览。
3. **两窗比较与周心率分区**　参考 `insight/analysis/periods.rs` 和 `zones.rs`。复用训练统计及[月报口径](monthly-comparison-consistency.md)。同源、同单位和同日界比较，分别列日期、样本、有效日与覆盖。分区按时间差累计，保留模型版本，长间断留空。验收不等长窗口、多来源、换设备、缺周和边界。

### 云端候选

| 能力 | 先验证什么 |
| --- | --- |
| 饮食 | `fetcher/wellness.rs` 与 `normalizer/food.rs`。`/v2/users/me/events` 的 Food 省略 subType，先验合成参数再查地区、账户、逐餐修订、删除和跨窗重复。空响应不代表未进食 |
| 血压 | 默认不采集。`connectors/zepp/mod.rs` 的 `/users/me/bloodPressure` 和 `blood_pressure/real_data` 须核对地区、成对读数、单位、来源与日界 |
| 型号与动作 | `/device/settings/meta` 按 deviceSources 查历史型号，不代替设备身份。核对未知码及同型号多台。动作表按语言与版本审计，子集或改名不得覆盖[映射和纠错](strength-muscle-mapping.md) |
| 备注、RPE 与计划发布 | `training_plan/publish.rs` 仅作对照。远端写权限独立，先预览差异，单次确认目标、日期和覆盖范围，整周覆盖另审。结果未知先读回 |

### 本地候选

| 能力 | 边界与上游位置 |
| --- | --- |
| 训练纪录 | `storage/logbook/records.rs` 区分连续距离、整段和正式比赛，隔离[验证成绩](running-performance-model.md)。`strength_progress/exercise.rs` 核对动作、器械、自重和计重含义 |
| 路线与爬升 | `insight/analysis/route.rs`、`workout_climbs/mod.rs`。验证轨迹编码、坐标系、覆盖和海拔噪声，默认不返回坐标 |
| 计划与生活记录 | `storage/plan_adherence.rs` 只列同日同项目候选，不确认完成。从 `storage/logbook/races.rs` 起，再评估鞋里程、伤病时段和生活事件。不接睡眠手记 |
| 批量导入与纠错 | `import/mod.rs`、`storage/overlays.rs`、`export_formats.rs`。先验 FIT 去重、多来源、按批撤销和重算，再评估 GPX、Apple Health、Strava 和训记，保留原文 |
| API | `local_api/v1.rs`、`access/mod.rs`、`storage/mcp_writes.rs`。验证变更游标、删除标记、空响应与无解析结果、跨用户隔离、重放和字段授权。Hermes 与 Skill 共用 API |

`sync/probe.rs` 的心率水位不能代表账户汇总进度，也不能强制唤醒手表。[晨报时延](wake-triggered-morning.md)单独验收。`storage/hourly_steps.rs` 的布局须先通过[步数对账](zepp-opaque-decoding.md)，不以原始模式判断离床。

## 怎样算完成

逐项记录采纳或舍弃理由。选用能力须通过合成、权限、缺失、来源与时刻检查，并给出实际覆盖及请求成本。所有候选明确取舍并完成相应验收后关闭。
