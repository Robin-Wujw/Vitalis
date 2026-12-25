# 数据合同

[文档中心](README.md) · [当前架构](architecture.md) · [领域模型](../src/vitalis/domain/models.py) · [分析合同](../src/vitalis/intelligence/contracts.py)

本页约定什么记录可以一起计算。具体指标见[恢复分析](reference/recovery.md)、[训练分析](reference/training.md)、[Zepp 字段](reference/zepp-data.md)和[图表](reference/charts.md)。接口类型以运行服务的 `/openapi.json` 为准。

## 日期与覆盖

时间戳按 UTC 保存，报告按服务时区（默认 `Asia/Shanghai`）解释。`period_start` 和 `period_end` 包含两端，`as_of` 是可用数据的截止时刻，`generated_at` 是生成时刻。数据晚到后重算的结果不能用来证明当时已知。

| 日期口径 | 归属 | 常用单位 |
| --- | --- | --- |
| `calendar_day` | 步数、白天观测、体重的本地日 | 步、分钟、bpm、kg、cm、kg/m² |
| `sleep_day` | 主睡醒来的本地日 | 睡眠阶段用分钟，HRV 用 ms，皮温偏差用 °C |
| `activity_day` | 训练开始的本地日 | 摘要用分钟，明细用秒、km、s/km、kg、次、组 |

每次比较记录窗口、基线、来源、单位和覆盖。`sample_count` 统计观测，`available_days` 统计有合格记录的不同日期，`coverage_ratio` 按对应窗口计算。周、月默认使用[完整自然周期](reports.md#报告周期)，滚动窗口标记 `period_mode=rolling`。跨月比较用日均或频率，明确分母。

## 事实与资格

- **记录**　保留用户、来源、范围、设备、源字段、单位、观测时间、获取时间及资格。厂商摘要、实测、训练明细与本人反馈各自保存。无来源、单位不明、时间冲突或越界时拒绝或标为不可用，跨用户及已撤销来源不能写入。
- **登记**　新增信号先在[信号注册表](../src/vitalis/intelligence/signals.py)定义覆盖、可见渠道、迟到处理与决策资格（`yes`、`no`、`shadow`）。单项区分 `AVAILABLE`、`PARTIAL`、`STALE`、`UNKNOWN` 和 `INSUFFICIENT`，整份报告的 `data_quality` 不能代替单项判断。
- **缺失**　没有观测时保留 `null`、空列表或不可用状态。零需要来源明确记录。可选项缺失只影响相关结论。必需项不足时返回 `INSUFFICIENT_DATA`，不从旧快照补值。个人统计关联不能确定因果。

## 设备归属与账户汇总

| `source_scope` | 可以确定的归属 |
| --- | --- |
| `device` | 逐记录有明确设备证据 |
| `user_summary` | 已核实的账户摘要、App 记账或时槽选值 |
| `user_fused` | 厂商明确标记的融合结果，无法由历史标签反推算法 |
| `unknown` | 证据不足。没有设备 ID 也可能属于这一类 |

`report_source_view` 在计算特征前选源。报告中的账户生理指标、基线和决策只采用合格账户结果，缺口不能用单设备实测补齐。准备度分项、厂商摘要、晨起 Charge 各自整窗选源，分别保存 `readiness_component_provenance`、`vendor_provenance`、`wake_charge_provenance`。策略见 `report_context.source_policy`。

训练按独立的运动记录族处理。图表和原始查询保留各路记录。重解析只排除与有来源及获取依据的新账户事实完全相同的旧无依据投影，须逐一核对指标、日期、时刻、值、单位和汇总类型。[设备核对规则](reference/zepp-data.md#多设备来源核对)列出可采信的证据。

## 汇总与目标

日报 `features.recorded_context` 与周报 `facts.recorded_context` 保存分析时算好的补充记录。公开视图沿用原资格。

| 项目 | 准入与比较 |
| --- | --- |
| 睡眠 | 同一来源取每日末次记录。两周各至少 5 晚才比较，差值用分钟或百分点 |
| 体重、身高、BMI | 只取截至报告日已加载的 90 天内最后一次带日期的记录，不插值 |
| 活动目标 | 同日、同单位、实测来源唯一。目标与实测分别保留来源，日内不判未达成。周分母只含两者可核对的完整日 |
| 燃脂与热量 | `active_minutes_goal` 只匹配明确来自 `totalBurningDuration` 的 `vendor_burning_minutes`。通用活动时长和训练时长不可替代。热量角色未明时不算达成率 |
| 训练 | [近 7 日汇总](reference/training.md#按日汇总)按场次去重。厂商负荷单列，不参与准备度合成 |

## 数据集与复现

1. **隔离**　`source_mode` 区分 `real`、`mock`、`replay`，独立于供应商 `source`。用户数据集声明后不能换模式。同步请求冻结模式并纳入幂等身份，执行时不匹配即拒绝。报告沿用输入标签，未标记显示 `unknown`。
2. **读取**　HRV、血氧、压力和 Charge 等密集流在入库时按本地日、来源、范围、设备和单位写入 `daily_signal_features`。目标日和前一日读取原始样本，历史日读取同时区特征，保留中位数、极值、最新值、样本数、拒绝数、覆盖分钟和首末观测。
3. **审计**　`analysis_run_id` 关联版本、生成时间和输入清单。按来源记录、观测窗口及账号代次选截止时可见的最新版本。不可变日志 ID 按获取时间和 ID 排序，每页最多 256 条、8 KiB。摘要保留范围、条数、页数及校验值，按运行和页号追溯，无需复制原文。
4. **存储**　快照 `payload` 使用原生 JSON，或在有收益且可有界解压时用版本化无损压缩。两者读取合同一致。告警只取元数据，状态查询只解选中的正文。[离线回放](operations.md#离线回放)在独立数据集中进行。

## 写入与查询

报告 GET 只读快照。`POST /api/analysis-runs`、`POST /api/sync-jobs` 用 `Idempotency-Key` 提交，受理后查 `GET /api/jobs/{job_id}`。资料修改须提供当前 revision，冲突时先重读。响应不明时复用原请求和幂等键。详见[客户端鉴权](agents.md#鉴权和身份)。

更改字段或资格时补充来源证据、回归测试和[生成的接口文档](../CONTRIBUTING.md#更新文档)。
