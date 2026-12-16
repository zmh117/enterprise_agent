## Why

文件运维接口优先返回多实例文档处理汇总，缺少汇总时返回单个 Worker 的组件探测结果。前端强制校验 components，导致正常的汇总响应拦住整页显示。

## What Changes

- 文件运维支持这两种实际返回格式，展示对应的处理进程、槽位或依赖状态。
- 保留后端的整体就绪判断。无效响应显示可重试的中文提示，避免展示校验器原文。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `platform-operations` 明确文件运维页面对汇总和组件探测结果的展示要求。

## Impact

影响管理前端的文件运维查询、运行记录及共用该查询的应用详情。接口、权限与文档处理调度保持不变。
