## MODIFIED Requirements

### Requirement: 每次 MCP 调用必须校验 Job 和精确工具合同
平台 Runtime 的内部 MCP 调用 MUST 绑定有效 RUNNING Job，逐次校验当前用户、业务应用或直接 Agent 的使用授权、当前数据范围、Job 冻结 Tool Snapshot、server/identifier/schema hash 及执行元数据。Application Tool 子集、Agent Publication、角色授权和 Job Snapshot MUST 同时允许；历史 Routing Context 或目标字段不得扩大当前调用权限。

#### Scenario: 精确合同一致
- **WHEN** 当前用户、Job、Publication、Tool 与目标范围均有效且精确匹配代码合同
- **THEN** 调用才可继续资源解析和策略校验

#### Scenario: schema 漂移或未授权
- **WHEN** Job 未冻结该 Tool、schema hash 已变化或当前授权已撤销
- **THEN** 系统在受治理上游访问前失败关闭，不静默升级旧快照

#### Scenario: 独立的外部 ONES 快照查询
- **WHEN** 外部客户端连接显式启用的匿名 ONES 快照服务
- **THEN** 仅该服务的只读快照查询独立于平台 Job、应用授权和内部 Knowledge MCP 双重授权；内部服务的身份、角色、任务和来源可读性要求保持不变

## ADDED Requirements

### Requirement: 外部 ONES 快照服务只提供目录与重排检索
独立服务 SHALL 通过标准 Streamable HTTP 提供匿名只读的 `knowledge_list_bases` 和 `knowledge_search`。查询范围为当前已启用、已发布且配置及索引有效的 ONES 入库快照，不要求用户、应用、Job、令牌或个人 ONES 可读性，不得触发在线回源。服务 MUST 保持现有知识检索的候选、重排、时间、片段、结果容量及修订复核边界。

#### Scenario: 发现目录及直接查询
- **WHEN** 客户端仅配置 URL 并初始化、列出工具和调用目录
- **THEN** 只能发现两个只读工具，目录分页只返回 ONES 库的安全标识、编码、名称及可用性，不返回正文
- **AND** 搜索可直接指定一个资源编码或知识库 ID，接受 1–2000 字符非空查询及 1–20 的 top_k，默认 10，单次总时限最多 360 秒

#### Scenario: 按重排顺序返回快照
- **WHEN** 排序模型提升原召回靠后的文档
- **THEN** 结果以文档重排后的连续 rank 为准，在重排后截取 top_k，返回 ranking_method=cross_encoder、模型指纹、原召回分、工单引用、标题、状态、时间和每项最多三条已入库证据片段
- **AND** 明示 offline、ingested_snapshot、matched_chunks 及部分结果标记，零命中返回正常空列表

#### Scenario: 拒绝越界调用
- **WHEN** 指定代码库、停用或未发布资源、覆盖来源或存储等额外字段、调用其他工具
- **THEN** 拒绝调用，不执行相关检索、源码分析或写操作；不存在与不可查询的资源不泄露其他库的信息

#### Scenario: 中途变化及故障
- **WHEN** 检索中资源停用、发布绑定或候选修订变化，或向量化、向量查询、重排失败
- **THEN** 丢弃结果并返回安全错误，不回退召回顺序，不伪装成空列表，不在日志中记录查询、正文或凭据
