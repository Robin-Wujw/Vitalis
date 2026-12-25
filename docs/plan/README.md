# 改动计划

[文档中心](../README.md) · [仓库规范](../../AGENTS.md) · [发布流程](../deployment.md)

**当前优先解决 Zepp 账号连接。** 首次用专属链接认领，之后从收藏的 `/zepp` 查看状态或重连。普通用户无需安装插件、复制凭据或操作服务器。

**P0** 先确认日常可用，**P1** 修可靠性和内容问题，**P2** 等待条件或选择。优先级不代表交付日期。

## 需要改代码

| 优先级 | 事项 | 下一步 |
| --- | --- | --- |
| P0 | [固定连接页与同账号重连](zepp-web-login.md) | 验证首次认领、收藏回访与失效恢复，清理旧插件链路 |
| P1 | [同步写入与心跳](sync-write-transactions.md) | 量实际锁等待和心跳间隔 |
| P1 | [周报漏发补偿](weekly-delivery-reliability.md) | 确定补发期限，复现跨时刻重启 |
| P1 | [月报比较一致性](monthly-comparison-consistency.md) | 统一摘要与正文选源 |
| P1 | [反馈页的训练记录状态](feedback-record-status.md) | 区分同类记录与计划完成 |
| P1 | [图表与推送呈现](report-chart-validation.md) | 私下核对改版预览与设备来源 |
| P1 | [历史 DailyHealth 来源](daily-metric-provenance-repair.md) | 支持单流差异和局部修正 |
| P1 | [历史快照空间回收](historical-snapshot-storage.md) | 准备独立空间验证无损转换 |
| P1 | [ZeppBridge 能力对照](zeppbridge-capabilities.md) | 先核对训练明细、心率回落及比较窗口 |
| P1 | [跑步能力模型](running-performance-model.md) | 补验证统计与独立成绩 |
| P2 | [原始流与分钟步数](zepp-opaque-decoding.md) | 核对编码、时区与完整日总量 |

## 功能已有，等实际验证

| 优先级 | 事项 | 尚缺的证据 |
| --- | --- | --- |
| P0 | [晨报时机](wake-triggered-morning.md) | 连续 7 日记录及本人确认 |
| P0 | [Hermes 调查与教练对话](hermes-model-availability.md) | 候选多轮评估与本人私聊回读 |
| P1 | [力量动作、负重和评分](strength-muscle-mapping.md) | 常用动作与实际案例对照 |
| P1 | [身体信号与体感](feeling-calibration.md) | 独立自评、提前量和漏报 |
| P2 | [手机反馈](feedback-tags.md) | 本人自愿提交、重算及防重复 |

## 等用户选择

| 优先级 | 事项 | 当前选择 |
| --- | --- | --- |
| P2 | [第二告警渠道](delivery-alerts.md) | 只记录，不外发 |

## 维护方式

一项工作一份计划，只写现状、下一步和完成条件。用户可见的报告内容或版式改动应先私下预览确认。真实记录、凭据和原始响应留在私密环境。

按条件分别核对实现、实际验收和发布。完成后把长期规则放回[主责文档](../README.md#主题归属)，删除计划及索引行。历史查 Git。
