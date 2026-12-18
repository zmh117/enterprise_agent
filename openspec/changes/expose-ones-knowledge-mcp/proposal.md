# Proposal

## Why

Cursor 等外部客户端需要通过一个 URL 获取 ONES 入库文档的重排结果。当前内部 Knowledge MCP 依赖运行中的 Job 和短期身份，已有 HTTP 共享只提供存储及向量化接口。

## What Changes

- 按需启动独立的匿名只读 MCP，默认仅本机访问，可显式绑定虚拟机的内网 IPv4。只提供 ONES 目录和单库搜索，复用已发布资源和文档重排。
- 允许连接者读取所有已启用、已发布且可用的 ONES 库，不要求身份、任务、角色或 ONES 逐项核验。保留平台内原有校验。
- 提供 Cursor 配置、启动和停用说明，用真实协议验证重排、错误和来源隔离。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `builtin-tool-resource` 明确外部快照查询的独立边界、结果和失败合同。
- `platform-operations` 提供可单独启停、默认不启动且可选择内网地址的入口。

## Impact

涉及知识检索应用层、MCP 服务、Compose、测试及接入说明。不修改已有工具合同、资源发布、数据库结构、索引或用户权限。任何能连接新端口的客户端都可以读取快照片段。
