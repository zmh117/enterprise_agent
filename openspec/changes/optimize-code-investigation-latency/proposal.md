## Why

本机单次任务 320 秒，其中 16 个 Grep 区间到工具终态累计约 149 秒。线上长任务多次出现两个 Grep 约 61 秒后才返回，源码调查还出现重复准入、知识资源反复解析和长任务工具事件缺失。响应间隔含调度开销，不能直接视作工具或模型耗时。

## What Changes

- 在同一次源码分析中减少每文件重复准备和沙盒扫描，保持检索授权与真实覆盖范围。
- 在同一任务保留有界调查状态，缩短默认上下文，纠正重复操作，完整记录长任务工具事件与可用的用量。
- 复用单次知识调用中的连接，补齐代码检索和目录计时，改进模型调用策略并验证效果。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `task-file-workspace` 在授权内复用校验结果并批量申请配额。
- `execution-delivery` 保留调查进度、工具与模型观测。
- `builtin-tool-resource` 减少知识请求内的连接开销并记录阶段耗时。

## Impact

影响 Python Runtime、Knowledge MCP 及其测试。沿用现有审计字段和协议，不变更业务数据或已发布模型配置。
