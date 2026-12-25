# Vitalis 文档

[项目首页](../README.md) · [合成日报](examples/reports/daily.md) · [未完成事项](plan/README.md)

第一次使用，从[本地演示](quickstart.md)开始。已有服务时，可直接[连接手表账号](zepp.md#网页登录主入口)、[查看报告](reports.md#报告周期)或[排查漏发](operations.md#投递目标与告警)。

## 主题归属

### 使用与接入

| 我想做什么 | 去哪里 |
| --- | --- |
| 在本机生成并导出第一份报告 | [快速开始](quickstart.md) |
| 用电脑或手机连接账号，查看同步进度 | [Zepp 连接](zepp.md) |
| 理解晨报、日报、晚报、周报和月报 | [阅读报告](reports.md) |
| 用令牌调用 API，接入 Skill、Hermes 和 Telegram | [客户端与对话](agents.md) |
| 使用备用浏览器扩展 | [扩展配对](../clients/browser_extension/README.md) |

### 部署与运维

| 我想做什么 | 去哪里 |
| --- | --- |
| 配置服务、检查心跳、排查同步和推送 | [运行与排障](operations.md) |
| 验收候选、切换服务、处理数据库或回滚 | [发布流程](deployment.md) |
| 保护凭据、报告安全问题 | [安全与隐私](../SECURITY.md) |

### 开发与维护

| 我想做什么 | 去哪里 |
| --- | --- |
| 了解模块依赖和数据流 | [当前架构](architecture.md) |
| 查日期、单位、来源和缺失值规则 | [数据合同](data-contracts.md) |
| 选择下一项工作、核对完成条件 | [改动计划](plan/README.md) |
| 安装依赖、运行测试、更新生成文件 | [参与开发](../CONTRIBUTING.md) |
| 查仓库执行规范 | [AGENTS.md](../AGENTS.md) |
| 查第三方来源和原始许可 | [第三方声明](../THIRD_PARTY_NOTICES.md) |

### 技术参考

| 要核对的细节 | 去哪里 |
| --- | --- |
| Zepp 查询、厂商字段、设备归属与目录 | [数据源与协议](reference/zepp-data.md) |
| 个人基线、准备度、逐夜变化和体感校准 | [恢复分析](reference/recovery.md) |
| 跑步、力量、负荷、主观用力和评分限制 | [训练分析](reference/training.md) |
| 图表路由、设备对比、注释与 Hevy 导入 | [图表与外部记录](reference/charts.md) |
| 查询参数、响应结构及错误码 | [生成的 API 参考](../skills/vitalis/references/api.md) |

主指南讲操作，技术参考保留计算规则与证据，计划只列未完成事项。命令默认从仓库根目录运行。测试、systemd 模板和可选教练知识包需使用完整 Git 仓库。
