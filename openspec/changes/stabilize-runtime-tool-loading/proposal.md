# Proposal

## Why

相同 Job 工具契约下，运行时审计显示 CLI 初始化偶发缺少知识库目录、检索和钉钉日程更新工具。固定版本 CLI 配合本地模拟模型可复现三个工具同时消失，导致源码核验在访问 SVN 前就已中断。

## What Changes

- 在向 CLI 提供工具清单时等价改写这三个输入结构，保留原始冻结合同和调用校验。
- 用真实 CLI 和模拟请求验证初始化、模型可见性及调用路由，并检查非法输入仍被拒绝。
- 在确认空闲后更新本机两个 Runtime 和钉钉 MCP，分别验收。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `execution-delivery` 增加固定 CLI 对知识入口及日程更新工具的注册与调用验收要求。

## Impact

涉及 Python Runtime 知识桥接、钉钉 MCP 工具清单和合同测试。保持工具身份、权限、版本和日程确认流程，沿用当前发布与数据库。管理端另建 SVN 连接的地址选择不在此次变更内。
