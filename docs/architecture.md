# 当前架构

[文档中心](README.md) · [数据合同](data-contracts.md) · [参与开发](../CONTRIBUTING.md)

Vitalis 在同一仓库中运行两个进程。API 接收请求、读取已保存结果，worker 负责调度、同步、分析与投递。Hermes 和 PushPlus 可独立停用。

## 数据流

```mermaid
flowchart TD
    S[Zepp 同步] --> F[原始响应与标准化事实]
    F --> A[分析任务]
    U[用户反馈、纠错和偏好] --> A
    A --> R[AnalysisRun]
    R --> B[报告快照]
    B --> V[公开视图与导出]
    B --> D[投递意图]
    D --> P[PushPlus]
    R --> C[恢复回顾]
    C --> H[API 与 Hermes]
```

1. **采集**　同步任务按用户、来源账号和凭据代次隔离。worker 使用分块、租约、幂等键和覆盖账本。`source_mode` 跟随数据集，真实、合成和回放记录分开。
2. **重算**　事实、反馈与纠错在同一事务内记录影响日期、信号域和输入版本。同步写入只重排今天及此前 7 天的目标，用户反馈和纠错仍按影响窗口重算。历史重算不能回退当前事件。
3. **发布快照**　确定性引擎处理与数据库会话分离的输入。提交时在用户写锁下核对影响范围的输入版本和配置摘要，防止旧计算覆盖新结果。报告、训练决策与恢复回顾使用同一运行 ID。
4. **读取**　报告 GET 不访问 Zepp，也不触发重算。更新或失败时仍能读取同日上次成功快照（`last_good_snapshot`），并看到新鲜度和任务状态。投递仍需当前快照，渠道排版只读取已保存的展示内容。

## 修改哪一层

以下目录相对 [src/vitalis](../src/vitalis)。[bootstrap.py](../src/vitalis/bootstrap.py) 负责装配依赖。

| 改动 | 入口与职责 |
| --- | --- |
| 登录、权限、HTTP 错误 | [entrypoints/api](../src/vitalis/entrypoints/api) 处理请求及 Bearer 权限，CLI、MCP 和 Skill 共用 [HTTP API](agents.md) |
| 定时任务与消费 | [entrypoints/worker.py](../src/vitalis/entrypoints/worker.py) 启动 [scheduler](../src/vitalis/scheduler)，API 不启动调度器 |
| 设备、观测和训练对象 | [domain](../src/vitalis/domain) 定义值和约束，独立于 HTTP、数据库及厂商 |
| 操作用例与事务 | [application](../src/vitalis/application) 组织同步、分析、查询和投递资格，通过端口访问数据 |
| 个人基线、事件、建议与报告 | [intelligence](../src/vitalis/intelligence) 计算事实和决策，生成展示内容 |
| 厂商协议与存储 | [adapters/zepp](../src/vitalis/adapters/zepp) 解析来源，[adapters/persistence](../src/vitalis/adapters/persistence) 管理 schema、任务和快照 |
| 推送 | [adapters/notifications.py](../src/vitalis/adapters/notifications.py) 处理 PushPlus 运输和状态，详见[报告与渠道](reports.md) |

## 跨层边界

- **统计与展示**　`HealthAnalytics` 和 `WorkoutStatistics` 从 `HealthReader` 取数，把统计交给分析层。`recorded_context.py` 汇总补充观测，`report_recorded_context.py` 仅组织文字。客户端不另算趋势或目标达成。
- **近期状态调查**　[恢复回顾](reference/recovery.md#28-晚恢复回顾)按睡眠日保存跨周变化。Hermes 能[按需独立复核](agents.md#逐夜回顾与独立复核)，不能据此改写健康事件或训练限制。
- **研究与决策**　准备度和身体信号参与当日限制。离峰研究模型和候选单次评分单独验证，不参与正式决策。详见[训练分析](reference/training.md)与[离峰任务](operations.md#日常分析路径与离峰任务)。
- **客户端与生成件**　[api_client.py](../src/vitalis/api_client.py) 是标准库 HTTP 客户端的唯一源码。Skill 副本和 API 参考按[生成流程](../CONTRIBUTING.md#更新文档)同步。
