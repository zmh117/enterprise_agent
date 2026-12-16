## ADDED Requirements

### Requirement: 文件运维识别文档处理汇总和组件探测

文件运维 SHALL 按返回的文档处理状态展示监控信息。整体就绪状态 MUST 使用服务端的文档处理判断，不能从在线数、槽位或单项依赖推断。

#### Scenario: 文件服务返回多实例汇总

- **WHEN** Worker 状态提供预期、在线、符合条件的实例数及槽位统计，没有 components
- **THEN** 页面展示实例数和槽位使用、隔离情况，并保留队列、积压和处理记录，不虚构单个组件的状态
- **AND** 解析不可用时，运维仍可查看这些指标

#### Scenario: 回退到组件探测

- **WHEN** Worker 状态提供 RabbitMQ、File Service 和 Docling 组件探测结果
- **THEN** 页面按各组件实际状态展示，并保留其他运维信息

#### Scenario: 返回格式无效

- **WHEN** 返回无法按上述两种形态解析
- **THEN** 页面提供中文错误提示和重新加载入口，不直接显示校验器输出
