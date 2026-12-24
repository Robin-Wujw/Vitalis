# Vitalis

[English](README.en.md) · [看一份晨报](docs/examples/reports/morning.md) · [快速开始](docs/quickstart.md) · [文档中心](docs/README.md)

**Vitalis 是一套可自托管的 Zepp 个人健康分析工具。** 它把你的睡眠、活动和训练记录放在一起，帮你看清哪些指标偏离了平时的水平，变化又持续了多久。

核心分析和报告可在本地运行。需要定时推送时接入 [PushPlus](docs/reports.md)，想用自然语言追问时接入 [Hermes](docs/agents.md)。

## 从周五到周一，发生了什么？

周报在周日结束，身体的变化可能延续到周一。下图展示了合成数据中连续 14 晚的记录。8 月 7 日到 10 日，睡眠心率变异性（HRV）降低，睡眠静息心率和皮温偏差同时升高。**28 晚恢复回顾**把分属两周的这四晚连起来看。

![合成数据，8 月 7 日到 10 日连续四晚，睡眠 HRV 为 40 毫秒，静息心率为每分钟 69 次，皮温偏差为正 0.8 摄氏度。虚线分隔两个自然周。](docs/examples/recovery-review.svg)

> **只算第一周，那几晚各睡了多久？**
>
> 周五到周日分别睡了 7 小时 22 分、7 小时 14 分、7 小时 06 分。周一的 6 小时 58 分属于下一周。

启用 [Hermes 双 Agent 复核](docs/agents.md#逐夜回顾与独立复核)后，遇到这样的变化，一个角色定位值得细看的日期，另一个独立核对可能影响解释的因素，比如睡眠记录有无缺口、训练发生在变化之前还是之后。只问昨晚睡了多久时，Hermes 可以直接读记录。

## 按问题选报告

以下示例都由合成数据生成，点击即可阅读。

| 想了解什么 | 对应的报告示例 |
| --- | --- |
| 今天怎么安排训练？ | [晨报](docs/examples/reports/morning.md) · 哪些夜间指标影响了今天的训练建议 |
| 今天到底练了多少？ | [日报](docs/examples/reports/daily.md) · 两场力量训练分别为 45 和 15 分钟，合计 1 小时 |
| 和上次相比有进步吗？ | [晚报](docs/examples/reports/evening.md) · 同样重量和组数下，二头肌弯举多做了 6 次 |
| 上周有哪些变化？ | [周报](docs/examples/reports/weekly.md) · 比较两个完整自然周的睡眠、活动与训练 |
| 上个月主要练了什么？ | [月报](docs/examples/reports/monthly.md) · 上一个完整自然月的训练频率与项目分布 |
| 睡眠记录缺了怎么办？ | [数据不足示例](docs/examples/reports/insufficient-data.md) · 列出可用晚数，说明为什么暂时无法比较趋势 |

## 在本机生成这六份示例

准备 Python 3.11–3.13 和 uv 0.12.9，在仓库根目录执行。首次安装依赖需要联网。生成示例使用临时数据库，无需 Zepp 账号、API 令牌或模型密钥，也不会发送通知。

```sh
uv sync --locked --extra dev
uv run --locked --extra dev python tools/generate_report_examples.py --output .tmp/vitalis-preview
```

看到 `generated 6 report examples; no notifications sent` 后，用浏览器打开 `.tmp/vitalis-preview/morning.html`。同目录的 `daily.charts.html` 可查看图表，`daily.md` 可直接阅读或复制。再次执行会更新该目录的示例文件。

想自己调用 API、导出某天的报告，或换成自己的设备记录，请继续看[快速开始](docs/quickstart.md)。

## 数据如何流转

1. **采集与分析**　后台 worker 同步 [Zepp](docs/zepp.md) 记录，按来源、设备、单位和日期核对数据，保存分析时能看到的事实和个人参照。
2. **读取与推送**　API、报告和可选的 PushPlus 推送共用已保存的分析结果。迟到的数据会触发相关日期重算，缺失记录保留为空。没有训练记录的日子不能直接算作休息日。
3. **对话与隐私**　Hermes 通过有权限范围的 API 读取记录。启用模型复核会把最多 28 晚的相关指标发给配置的模型服务。只有你明确要求记录时，Hermes 才会写入反馈。

Vitalis 处于预发布阶段，用于观察个人趋势。穿戴设备读数无法确定病因或确认康复。事后回顾发现变化，也不能证明当时已发出提醒。

## 深入了解

- **使用与部署**　[连接 Zepp](docs/zepp.md#网页登录主入口) · [报告与渠道](docs/reports.md) · [接入 Hermes](docs/agents.md) · [运维与排障](docs/operations.md)
- **开发与发布**　[当前架构](docs/architecture.md) · [数据合同](docs/data-contracts.md) · [改动计划](docs/plan/README.md) · [参与开发](CONTRIBUTING.md) · [发布流程](docs/deployment.md)
- **安全与许可**　[安全报告](SECURITY.md) · [第三方声明](THIRD_PARTY_NOTICES.md)。Vitalis 项目本身尚未声明许可证。
