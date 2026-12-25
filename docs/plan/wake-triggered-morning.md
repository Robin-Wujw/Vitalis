# 连续七天核对晨报时机

[改动计划](README.md) · P0 · 状态：等待上线后实际验证

## 现在是什么情况

[主睡结束](../reference/recovery.md#主睡结束)有两条确认路径，长时间中途清醒仍可能误判。交叉确认时用 `wake_corroboration.revision_scope` 区分账户和设备，另查实际分钟覆盖。

## 接下来做什么

从修正规则上线后重新计连续七天，用 `vitalis api request GET health/wake-review --param from=A --param to=B` 逐日核对。

1. 对照最终醒来、探测次数、排同步与发报时的依据、运行版本、投递结果和本人收到时间。
2. 查提前、迟到、漏发及快速探测结束后发送的原因。记录主睡稳定后等待次数、最后旧版至首次新版的读取区间、匹配到同步的间隔和静默分析争用。首次读到不能代表上传时刻。

## 怎样算完成

每天证据齐全，无半截睡眠或醒后不足 60 分钟触发，缺必需数据未发简版。检查 `passes` 为真，延迟均有解释，本人确认收到时已起床。`report_created_at` 仅为投递任务创建时刻。另见[检查实现](../../src/vitalis/application/wake_check.py)和[睡眠判断](../../src/vitalis/intelligence/sleep_completion.py)。
