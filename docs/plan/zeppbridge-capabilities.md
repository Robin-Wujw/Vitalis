# 从 ZeppBridge 补充数据与训练能力

[改动计划](README.md) · P1 · 状态：待验证和选择

## 现在是什么情况

依据 2026-12-14 核对的 [ZeppBridge 606f8eda](https://github.com/lingcang728/ZeppBridge/tree/606f8eda8dde2cfca3413c08b2fe6738ea3e640d)。下文的路径指上游实现。候选接口还没有用本账号验证。排期先看现有数据能否解决问题，再评估新增采集与授权成本。

## 接下来做什么

1. **训练明细按变化刷新**。Vitalis [当前调度](../../src/vitalis/adapters/zepp/sync_coordinator.py)按窗口刷新。对照[修改标记](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/normalizer/change_marks.rs)和[明细队列](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/storage/detail_refresh.rs)，先离线核对同一场的列表 `updateTime` 与最近一次完整明细所对应的版本。优先补缺和版本变动，失败退避，保留完整旧明细和用户纠错。缺标记、首次读取和定期复核仍走现有窗口。用只改一组重量、陈旧列表、部分明细、跨日和断点重启验收，统计少发的请求数与漏更数。只能缩短正式同步，不能加速设备上传。
2. **运动后心率回落**。复用已存的训练样本与全天心率。参考[结束后读数](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/storage/queries.rs#L419-L490)，取结束前 30 秒内最后一个有效训练心率，分别减去结束后第 1、2、3 分钟附近的同设备读数。上游允许偏差 45 秒，需先按本地采样间隔验证。保留实际偏差、来源、覆盖和缺项，禁止混合两台设备或一个样本多次配对。用暂停、跨午夜、重叠训练、混合设备和稀疏采样测试。先作为描述性变化，不能冒充手表恢复测试或参与处方。
3. **任意两段时间对比和周心率分区**。参考[两窗口](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/insight/analysis/periods.rs)与[心率区间](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/insight/analysis/zones.rs)。共用 Vitalis 已有的训练统计和[月报口径](monthly-comparison-consistency.md)，按同源、同单位和同一种日界比较，分别列出两侧日期、样本数、有效日和覆盖率。周分区按时间差累计，长间断留空，保留分区模型版本。验收窗口不等长、同名多来源、设备切换、缺一周和分区边界。

## Zepp 接口差异

| 候选 | 可以补什么 | 首次验证与限制 |
| --- | --- | --- |
| [饮食事件](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/fetcher/wellness.rs#L127-L141) | `GET /v2/users/me/events` 取 `eventType=Food`，按餐展示营养记录。 | 省略 `subType`，当前常规客户端会带上它。先用合成请求核对参数和[逐餐解析](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/normalizer/food.rs)，再看地区与账号是否有数据。按修订处理跨窗重复、删除和缺项，不把空响应当未进食。 |
| [睡眠手记](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/connectors/zepp/mod.rs#L831-L843) | `GET /v1/user/manualData.json` 的 `type=sleep`，按睡眠结束日接入睡前标签和晨起心情。 | 可能忽略日期并返回全部历史。需要专用连接器、明确采集范围和体积限制，不放宽通用原始请求的身份校验。与 Vitalis 用户反馈分开，不作醒来证明。 |
| [血压候选](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/connectors/zepp/mod.rs#L415-L441) | `GET /users/me/bloodPressure` 的日期参数，以及 `/v2/users/me/events` 的 `blood_pressure/real_data`。 | 上游也未核实有读数的账号。先验证区域、同次成对读数、单位、来源和本地日期边界。默认不采集，不以空页判定设备能力。 |
| [设备型号目录](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/connectors/zepp/mod.rs#L372-L383) | `GET /device/settings/meta` 按 `deviceSources` 查询历史训练中已解绑的型号。 | 型号码只能补型号，不能据此关联个人设备、样本或融合结果。核对未知编号和多台同型号。 |
| [力量动作目录](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/connectors/zepp/mod.rs#L545-L566) | 按语言和版本核对现有静态动作表。 | 先做版本差异审计。子集、空表和名称变化不能覆盖[已核验映射](strength-muscle-mapping.md)或用户纠错。 |
| [官方只读接口](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/official/fetch.rs#L100-L122) | 独立 OAuth 下验证 `/users/-/sleep`、`/users/-/heartrates`、分小时活动、运动与体重。 | 区分授权、覆盖和来源，不假定比现有通道早到，不能以官方睡眠 HRV 替代三项同版账户汇总。先用重叠日期比较时区、遗漏与重复。 |
| [训练备注和主观用力程度](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/connectors/zepp/mod.rs#L580-L660)、[训练计划发布](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/training_plan/publish.rs) | 在本地提示即将写入的差异，确认后才考虑写回 Zepp。 | 远端写入与读取权限分离，单次确认目标、日期和覆盖范围。遇到未知结果优先读回，不自动重发。整周覆盖风险单列。 |

## 可复用的本地实现

| 领域 | 具体差距与验收 |
| --- | --- |
| 跑步和力量 | [距离纪录](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/storage/logbook/records.rs)区分连续距离窗口、整段分段和正式比赛，接[预测验证](running-performance-model.md)时隔离独立成绩。[力量变化](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/strength_progress/exercise.rs)按相同动作、重量含义与器械对比，先核验用户纠错和自重。 |
| 路线和爬升 | [相似路线](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/insight/analysis/route.rs)与[主要爬坡段](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/workout_climbs/mod.rs)需要先验证轨迹编码、坐标系、时间覆盖和海拔噪声。默认不返回原始坐标。 |
| 训练计划与生活记录 | [计划对照](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/storage/plan_adherence.rs)只展示同日同项目的候选训练，不自动确认完成。先从[赛事记录](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/storage/logbook/races.rs)验证，再选择鞋里程、伤病时段和生活事件。 |
| 导入和纠错 | 参考[批次导入](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/import/mod.rs)、[可撤销修正](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/storage/overlays.rs)与[导出](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/export_formats.rs)。先做 FIT 文件重复导入、同场多来源、按批撤销和受影响日期重算，再评估 GPX、Apple Health、Strava 和训记。原始证据不覆盖。 |
| API 和智能体 | 参考[增量查询](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/local_api/v1.rs)、[授权范围](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/access/mod.rs)和[写入审计](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/storage/mcp_writes.rs)。为现有 API 增补变更游标、删除标记、按流区分空响应与解析无产物，验证跨用户隔离、游标重放和字段授权。Skill 和 Hermes 继续使用同一 API。 |

## 暂不照搬的判断

- [云端探测](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/sync/probe.rs)可区分最新心率是否推进及证据不足。Vitalis 的账户汇总能独立更新，心率未变时仍需查汇总。上游同样通过手机上传，未找到强制远程唤醒手表的实现。真实时延继续由[晨报验证](wake-triggered-morning.md)跟踪。
- [小时步数](https://github.com/lingcang728/ZeppBridge/blob/606f8eda8dde2cfca3413c08b2fe6738ea3e640d/src-tauri/crates/core/src/storage/hourly_steps.rs)读取固定字节布局。本账号尚未通过[日总量与分段核验](zepp-opaque-decoding.md)，不启用该算法，也不拿原始睡眠模式判断离床。
- 已有[查询能力](../zepp.md)覆盖睡眠、运动、心率、压力、血氧、体成分、PAI 与训练阈值等。优先补数据缺口，不为同一数据重复增加入口。

## 怎样算完成

选定的功能应分别通过合成样例、权限与缺失测试、来源和时间核对，再记录请求成本与实际覆盖。无需接入的项目记录取舍。所有条目完成验收或明确舍弃后移除此页和索引行。
