# 图表与外部记录

[文档中心](../README.md) · [阅读报告](../reports.md) · [数据合同](../data-contracts.md)

## 查询图表

下列请求使用绑定用户的 `read` Bearer，不能将令牌拼进链接。GET 不启动同步、分析或投递。

| GET 路径 | 范围与结果 |
| --- | --- |
| `/api/charts?from=A&to=B&mode=intraday` | 从已保存观测读取分钟或分时图，最多 7 个本地日 |
| `/api/charts?from=A&to=B&mode=daily` | 每日趋势与肌群图，最多 366 个本地日 |
| `/api/reports/{kind}/charts?day=D` | 该报告保存的图表 JSON，缺报告返回 404 |
| `/api/reports/{kind}/charts.html?day=D` | 完整交互页，可切换图表与来源 |
| `/api/reports/{kind}/charts/{chart_key}.svg?day=D` | 同一快照的单图，私有且不可缓存 |

日期使用 `YYYY-MM-DD`。合成 HTML 示例可下载到本地打开。

| 示例 | 可查看的内容 |
| --- | --- |
| [晨报](../examples/reports/morning.charts.html) | 睡眠分期、可用 HRV，主睡和午睡分开 |
| [日报](../examples/reports/daily.charts.html) | 分钟心率、压力、睡眠、Charge、训练心率与肌群 |
| [晚报](../examples/reports/evening.charts.html) | 日内曲线、训练、关联的 Hevy 组次和注释 |
| [周报](../examples/reports/weekly.charts.html) | 每日睡眠、心率、皮温、呼吸、步数与训练 |
| [月报](../examples/reports/monthly.charts.html) | 每日趋势、厂商七日负荷和肌群接触 |

## 设备与账户汇总分开查看

JSON 和单图 SVG 支持 `route=zepp:account`、`route=all` 或返回的 `routes[].id`。路线存在但没数据时返回空序列和不可用状态，未知路线返回 422。HTML 读取完整快照。

- 同单位曲线可叠加，不能据此平均或融合。RMSSD 与 SDNN 分开。每条路线注明样本数和末次观测。未知设备保留未知，详见[来源选择](../data-contracts.md#设备归属与账户汇总)。
- `ChartBundle 1.0` 保存用户、运行 ID、绝对时间点、时区、日期区间和截止时间。各系列保存源字段、范围、设备、单位、样本数、聚合方式、获取时间和资格。渲染只算坐标。
- 日级和分钟缺口用 `null`，压力绘制 0～100 散点。微图与完整序列分开保存。只用已有预览及观测范围，不以概览桶起点代替末次采样。缺少安全可用的图时保留文字。
- 睡眠时间带只覆盖主睡。人体图分主要和辅助参与，未知动作不染色，热身不计，不把重量容量分摊成肌肉受力。

## 注释、自动活动核对与 Hevy

以下操作以 `/api/chart-inputs` 为前缀。读取用 `read`，写入需要 `feedback`、`Idempotency-Key` 和 `confirmed=true`。更新带当前 revision，冲突返回 409。写入与受影响日期的分析任务同事务保存，本链路抑制通知。

| 路径 | 行为和限制 |
| --- | --- |
| `annotations` | 支持跨日注释及明确删除。个人描述不能证实原因 |
| `activity-reviews` | 支持 classify、ignore、restore，只改展示，不覆盖 Zepp 事实或训练决策 |
| `activity-rules` | 最多 50 条精确规则，仅作建议，冲突保留歧义 |
| `hevy-imports` | 用户提交 CSV，最多 1 MiB、2,000 行、100 场。外部 ID 相同但内容变化时拒绝，不连接 Hevy 账号 |
| `external-workouts/{external_id}/candidates`、`external-workouts/{external_id}/link` | 同用户、时间重叠或同日的候选需要本人选择。一场 Zepp 训练最多关联一场外部训练 |
| `external-workouts/{external_id}/sets` | 逐组明确主要、辅助肌群与侧别后才进入人体图。关联场次不重复计数 |

记录按截止时刻选用可见版本。当前不支持解除或修改关联，关联出错时停止操作，勿重复导入。完整参数见[API 参考](../../skills/vitalis/references/api.md)。
