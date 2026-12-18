# Proposal

## Why

SVN 检出或更新后，Runtime 换关键词仍要枚举工作副本并逐个检查文件，同一次分析的缓存只能复用部分读取工作。定位同名方法的声明、实现和引用还需多轮搜索，直接影响第一次回答新问题的速度。

## What Changes

- 在同一次变更中实现全文索引和代码符号索引。由 knowledge-sync 在核验受管工作副本后构建，版本前进或回退时按文件增量维护，Runtime A/B 共享只读成果。
- Grep 对适合的查询先筛选候选，再用原搜索逻辑精确匹配。短词、复杂正则、索引不完整或不可用时保留原扫描路径。区分索引故障与授权或源码完整性失败。
- 为有权限的代码问答主执行预先派生只读工具 `lookup_source_symbol`，提供声明、定义和同名候选的位置。结合 Grep 查引用，通过 Read 复核具体分支与业务影响。
- 统一源码搜索的枚举、扫描和结果上限定义，明确主规格与当前实现的差异。保留现有调用预算、超限提示和证据要求。
- 用同题、同版本对照验证检索完整性、回答质量和用户等待时间。任何已证实的关键条件遗漏、错误结论、跨版本引用或越权读取都阻止放量。

## Capabilities

### New Capabilities

无新增主规格领域。

### Modified Capabilities

- `platform-operations` 管理受管检出对应的两类索引、增量构建、共享发布、恢复清理和质量验收。
- `execution-delivery` 扩展冻结的 Runtime 本地派生工具和受限搜索，规定候选召回、回退、原文取证与审计行为。

## Impact

- 当前 `CodeManagementExecutor` 在检出校验后登记目录，`CodeOperationExecutor` 在更新后调用 `confirm_reading`，两处都没有建立持久源码索引。`CodeCheckoutReader` 与 `SourceSearchBatch` 使用 SVN 元数据、单次分析缓存、文本预过滤及 ripgrep。现有 `code_index_task` 处理已核验的业务答案。
- 改动涉及 knowledge-sync、Runtime A/B、现有共享卷、镜像依赖、代码问答 Skill 与提示合同、合成回归及现场验收。新增 SQLite FTS5 能力检查和 Universal Ctags 构建依赖。索引包含敏感派生信息，沿用源码访问边界。
- 不改变 `builtin-tool-resource` 的环境、数字版本、前置知识检索和授权合同。不增加远程 MCP、模型任务、源码快照、业务预提取或新的向量集合，不改变 PostgreSQL 与 Qdrant 中的答案和问答历史。
