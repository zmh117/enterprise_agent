# Spec Delta

## MODIFIED Requirements

### Requirement: Runtime 工具能力必须来自冻结集合与精确派生

Runtime MUST 只注册 Job 冻结 MCP 工具和代码允许的派生工具；只读资源走固定 `tool-mcp`，业务操作走对应固定业务 MCP，文件工具走 `file-service` bridge。业务 mutation 只准备受治理 Action Intent，须通过本规范逐次确认链才能产生 Provider 副作用。文件 Job 可使用受限 Read/Glob/Grep/Write/Edit；只冻结 ONES 集合查询而无文件写能力的 Job 仅派生 Read/Glob/Grep 读取结果文件。文件和 MCP 分别经过精确 hook/服务端授权，检查失败阻断。`select_sandbox_output` 依赖冻结提交能力，`scan_log_evidence` 依赖冻结物化能力与 Sandbox。Bash、Shell、NotebookEdit、WebFetch、WebSearch、任意部署、数据库写入和沙盒外操作 MUST 被拒绝。

#### Scenario: 在原 Job 内读取获准的源码

- **WHEN** 已发布的问答 Agent 获准分析代码
- **THEN** 发布明确授权代码分析的问答 Job SHALL 在原 Job 内使用固定 Knowledge MCP 的 SVN/答案工具，并预先派生受限 Read/Glob/Grep 以及仅写当前执行 work/notes 下 Markdown/TXT 的 Write；源码读取必须在成功更新/检查后取得绑定当前 invocation 的共享读取 grant，不能仅凭挂载存在访问。
- **AND** grant 只收窄已冻结来源/路径/历史上限，不增加工具、仓库或动态挂载。
- **AND** 代码只读挂载直接指向受管检出根，不经 File Service，不派生源码 Write/Edit 或 Shell；已有文件 Job 的权限保持独立。

#### Scenario: 只读查询结果文件
- **WHEN** Job 只有 ONES 集合查询工具
- **THEN** 可读取本 Job 临时只读 Markdown 结果，不获得 Write/Edit、文件提交或跨 Job 访问

#### Scenario: 派生日志扫描
- **WHEN** Job 冻结 file_prepare_materialization 且有效 Sandbox 已存在
- **THEN** 可注册 scan_log_evidence，它只扫描已物化 LOG，不新增文件来源、对象存储或网络权限

#### Scenario: 未冻结工具或任意 Server
- **WHEN** 模型尝试通过名称、URL、Header、Token 或输出数据注册另一工具
- **THEN** 精确工具策略和服务端复核在副作用前拒绝

#### Scenario: 同一问答 Job 读取源码
- **WHEN** 代码分析工具已正式发布且当前 Job 成功取得 N 版本读占用
- **THEN** 主 Agent 可在该范围 Read/Glob/Grep，调用冻结的 SVN MCP，并在满足并行调查准入时启动仅限本次授权范围的只读子 Agent。任何分支都不获得写源码能力

#### Scenario: 挂载存在但无 grant
- **WHEN** Job 尚未准入、正在 update 或读占用已结束/失效
- **THEN** 文件工具拒绝源码访问，不通过放宽 SDK 配置、热注册工具或其他目录绕过

#### Scenario: 其他任务仍在读取
- **WHEN** 本 Job 完成并释放自己的读取占用
- **THEN** 只关闭自己的读取能力，不中断其他合法同版本 Job，也不提前允许修改目录

#### Scenario: 纯代码任务写阶段笔记
- **WHEN** 代码 Job 使用派生 Write
- **THEN** 仅允许本次随机 Sandbox 的 work/notes 下 Markdown/TXT，不增加源码写入、Edit、文件提交或其他目录写能力
- **AND** 笔记不是已核验证据，Write 仍消耗工具和轮次预算，读工具审计与免计轮次不变

#### Scenario: 授权目录内批量源码定位
- **WHEN** 已取得版本 grant 的 Job 对授权目录或文件调用 Grep
- **THEN** Runtime 根据 SVN 元数据和 glob 筛选受管候选，逐一验证版本与内容并以规范化 UTF-8 只读临时副本执行搜索，返回原路径行号与有界上下文
- **AND** 主 Agent 和子 Agent 均遵守任务工作区的有界自动分批和覆盖报告要求。保留单批文件数与字节限制、最多 200 输出行、前后各 5 行及整体预算，不因第 65 个文件或第 10001 个目录项直接拒绝整次搜索
- **AND** 不读取未跟踪文件或 .svn 到模型；受限内容跳过只暴露计数和不完整标记，版本/内容变化整次失败；命中须 Read 原源码取得证据 ID

#### Scenario: 注册受控调查入口
- **WHEN** 本次执行冻结了代码分析及配套知识权限，且宿主启用并行调查
- **THEN** 主 Agent 的并行入口在首个模型请求前作为受控派生工具完成合同和提示对账，实际调用仍需有效源码授权
- **AND** 其他任务不获得入口，未知工具、合同漂移、伪造授权和通用 Agent 或 Task 调用均在执行前拒绝

### Requirement: 问答查代码不得派发独立模型任务
代码核验 MUST 由原问答主 Agent 在原标准 Job 内主持，允许所属 Runtime 在同一执行内同步等待一批受控只读子 Agent，沿用当前身份、发布、Runtime invocation、预算和审计；不要求独立提取应用或服务账号，不创建子 Job、整包构建或后台模型调查。目录忙必须快速返回，SVN 操作仅在原 Job 剩余预算内有界等待/查询；原 Job 结束或撤权后不得继续启动模型或写目录。

#### Scenario: 两个 Runtime 同时分析相同版本
- **WHEN** 两个合法问答都对同一 N 版本工作副本申请读取
- **THEN** 各自在原 Job 中并发分析，独立授权与输出。每个 Job 的分支只在该 Job 的归属实例运行，不占用另一节点的执行槽，也不等待另一 Job 的模型结果

#### Scenario: 不同版本请求
- **WHEN** A 正在读 r100 而 B 需要将同一目录更新到 r101
- **THEN** B 获得目录忙状态，不能持读等待升级、无限占槽或启动独立 Agent 等 A；A 的代码保持 r100

#### Scenario: 原 Job 到期
- **WHEN** update 或分析尚未完成而原 Job 到期/取消
- **THEN** 停止关联执行、报告未完成，确认停止后回收其占用，不将本次分析变成后台模型任务

#### Scenario: 运行中归属实例失联
- **WHEN** A 已开始调查但失去心跳，B 仍可接收新 Job
- **THEN** B 不接管这一执行或重开其分支。系统阻止原授权续用，在确认旧执行及分支停止前继续阻止冲突写入

### Requirement: ResultMessage 使用量必须形成幂等的 Job 级汇总
系统 MUST 以各独立 SDK 查询的 ResultMessage 为单次 invocation 的汇总证据，并 MUST 从 Job 下具有唯一终态身份的 invocation 重算 Job 级总耗时、API 总耗时、输入 Token、输出 Token、cache creation Token、cache read Token、按模型 usage 和估算成本。系统 MUST 优先使用覆盖完整 query 的 `modelUsage`；只有主循环 `usage` 可用时 MUST 将统计标记为 `PARTIAL`。汇总 MUST 区分 `COMPLETE`、`PARTIAL` 和 `UNAVAILABLE`，并 MUST 将 SDK 报告的成本标记为估算值。

#### Scenario: Job 首次成功完成
- **WHEN** Worker 保存一个通过合同校验的成功 ResultMessage 终态
- **THEN** 系统从唯一终态证据计算 Job 执行汇总，并返回四类 Token、总耗时、API 总耗时和估算成本

#### Scenario: Job 经历多次 Runtime invocation
- **WHEN** Job 因可重试错误产生多个具有不同 invocation 身份的终态证据
- **THEN** Job 汇总包含所有唯一 invocation 已实际消耗的可用 Token、耗时和估算成本，并保留是否重试耗尽的独立标记

#### Scenario: 终态或消息被重复投递
- **WHEN** 相同 `invocation_id + request_digest` 的终态事件被恢复或重复消费
- **THEN** 系统通过重算或幂等 upsert 得到相同汇总，不得对已有合计执行盲目累加

#### Scenario: ResultMessage 缺少完整核算字段
- **WHEN** ResultMessage 未提供 `modelUsage`、成本或某一类 Token
- **THEN** 系统将对应字段保留为未知并降低统计可用性，不得把缺失值记为零

#### Scenario: 独立查询并发且终态重放
- **WHEN** 两个子 Agent 的模型请求有时间重叠，归属实例重复送达同一终态
- **THEN** 每个实际查询的调用、用量及估算成本只统计一次，重叠区间只计入一次执行墙钟，API 耗时与墙钟分列
- **AND** 子查询缺少完整用量时标记不完整，不能只凭主查询完整就报告全部消耗已知

## ADDED Requirements

### Requirement: 并行源码调查必须有界且服从原执行策略
系统 SHALL 仅在主 Agent 已取得有效读取授权、存在独立核验点、节点有容量且能保留主任务复核和收尾预算时，允许一次 invocation 发起至多一批、每批 2 至 3 个只读子 Agent。分支 MUST 使用原模型和推理档，隔离上下文，共用原执行截止、轮次上限、工具调用上限及取消信号。不得新增 Job、独立 invocation、后台执行或嵌套分支。

#### Scenario: 两项独立规则需要源码核实
- **WHEN** 入口已经定位且有两项可独立核验的条件，主 Agent 提交合法计划
- **THEN** 两条分支可在同一实例重叠执行，主 Agent 等待汇合。子 Agent 仅能在授权源码范围定位和读取，不能调用知识、SVN、文件服务、外部操作或继续委派

#### Scenario: 简单问题或无并行余量
- **WHEN** 同版本答案已充分、核验点存在先后依赖、未启用并行、节点容量不足或无法保留收尾预算
- **THEN** 不启动分支，沿用原有回答或串行核验流程。未经授权不得以串行回退为由读取源码

#### Scenario: 多分支碰到统一上限
- **WHEN** 不同分支使用相同的局部调用编号并同时申请最后一个工具额度
- **THEN** 最多一次调用能够消耗该额度。超限在工具执行前阻断，并按原策略终止整个执行
- **AND** 审计能分别归属每个模型轮次及工具起止。纯读取轮次只豁免轮次计费，入口、混合轮次、分支结束及工具调用依原规则计入，不记录源码、指令、工具正文或凭据

#### Scenario: 分支正在等待模型或读取
- **WHEN** 主任务被取消、超时、撤权或授权代次变化
- **THEN** 停止全部相关分支及排队调用，拒绝迟到证据和保存。确认实际停止后才能清理沙盒并释放读取占用，不影响其他合法读者

### Requirement: 主 Agent 必须核实合并后的业务证据并负责唯一答复
子 Agent SHALL 仅返回有界的核验结论、适用条件、异常、覆盖情况、未知项和本次读取的证据编号。主 Agent MUST 对照问题逐项复核授权版本、关键路径与证据，负责定向补查、结论、保存和交付。模型报告、搜索命中和笔记均不得替代宿主核验的证据。

#### Scenario: 证据齐全
- **WHEN** 每条分支结论均能关联本次分支实际取得的证据，主 Agent 已核实相互依赖和业务条件
- **THEN** 主 Agent 确认所有分支退出后完成最终核验，等待在途读取结束，按既有合同形成一个逻辑保存结果和一份答复。重复事件或有界纠正不能重复入库或交付

#### Scenario: 冲突、失败或不实引用
- **WHEN** 分支超时、结果格式无效、缺少关键条件、证据冲突或引用其他执行的证据编号
- **THEN** 不采信无效证据。主 Agent 仅在当前授权和预算内补查，仍未核实时明确保留未知或冲突，不得按分支投票、静默删去异常或将部分结果索引为确定答案


### Requirement: 宿主按已核验的调查进度提示分派与关键补查
Runtime SHALL 在进入多次源码核验后检查当前授权、独立调查的可能性、节点容量和剩余预算，向主 Agent 明确提出一次并行判定，并记录安全的触发和准入结果。不能仅凭读取次数认定两项业务规则相互独立。存在关键未知时 MUST 在首次合规保存前提供至多一次有界补查机会。

#### Scenario: 入口定位后持续串行调查
- **WHEN** 主任务已取得原件证据，跨文件或反复搜索形成多个核验方向，资源允许且未分派
- **THEN** 在工具反馈中要求判断独立性，明确下一步的受控入口。无独立项可串行继续。子分支、无授权、容量不足和已分派时不重复提示，记录实际准入或未请求，不能把提示计为启动。

#### Scenario: 未知项需要定向补查
- **WHEN** 本次授权下首次有效保存含关键未知，仍能保留核验、保存和回答预算
- **THEN** 在关闭读取前将一次补查要求返回主 Agent，原请求不落库。之后确定保存必须引用补查后主 Agent 新读取的证据，继续沿用所有服务端校验。仍未核实则允许 partial 或 conflicted，不伪造已解决。

#### Scenario: 不可补查或已纠正
- **WHEN** 预算不足、无关键缺口、结束纠正中或已经提示一次
- **THEN** 不继续要求补查，不延长预算，失效授权不得复用。