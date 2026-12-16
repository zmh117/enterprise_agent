# 源码调查历史保留到读取授权结束

## Why

当前 Runtime 仅记住最近 48 次源码阅读、32 次检索和 12 次大范围扫描。长任务会遗漏早期证据、低估重复阅读行数，也可能把重复检索当成首次定位。

## What Changes

- 在同一 Job、同一读取授权、同一调查分支内，保留所有已核验文件的路径摘要、行范围和证据编号，以及检索与大范围扫描的摘要。
- 用完整历史判断是否已覆盖、计算重复行数并提示重复检索。保留重新核验、补读、分支隔离、资源预算及输出上限。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `execution-delivery` 规定源码调查期间的历史保留范围和复用边界。

## Impact

涉及 Python Runtime 的 `CodeInvestigation` 及本地测试。沿用现有授权生命周期，不增加源码缓存、持久化、跨任务共享或文件服务调用。
