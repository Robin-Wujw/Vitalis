# 反馈页的训练记录状态

[改动计划](README.md) · P1 · 状态：待修正含义与文案

## 现在是什么情况

[反馈服务](../../src/vitalis/application/feedback_links.py)的 `plan_completed` 只按训练类型匹配。[页面](../../src/vitalis/entrypoints/api/routes/feedback.py)却据此判断整份安排是否完成。

## 接下来做什么

统一接口与页面用语。只说“已记录到同类训练”或“暂未记录到匹配训练”。没有适用安排时省略判断。打开页面、沉默或类型匹配不能写入推荐完成。

## 怎样算完成

`tests/test_feedback_links.py` 覆盖无计划、缺记录、不同类型、同类但时长或组数不符及晚到。保持一次性、过期、用户隔离和明确提交规则。目标测试与 backend 通过，预览确认后发布。[手机提交](feedback-tags.md)单独验收。
