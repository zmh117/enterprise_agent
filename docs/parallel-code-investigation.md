# 同 Runtime 并行源码调查与知识检索复测

## 运行方式

启用[SVN 全文和符号索引](svn-source-index.md)后，主执行可用 `lookup_source_symbol` 查精确名称，随后用 Grep 核对引用、Read 读取原件。并行分支仅通过原 Grep 使用全文筛选，不能调用符号工具。关闭并行不影响主执行的符号定位。复测时分别记录声明、实际入口、配置、失败路径和例外，定位结果不计入证据。

一个 Job 仍由一个 Runtime 持有。A、B 可同时接不同 Job。主 Agent 先查同版知识，在证据不足且取得本次源码读取授权后定位入口。对多个独立条件，主 Agent 可调用一次本地工具 `investigate_source_branches`。工具只在当前源码能力及搜索、更新、状态、保存四项冻结合同齐全时声明，不向知识服务发起同名请求。

Compose 的 A、B 共用 `CODE_INVESTIGATION_BRANCHES`，默认 2。应用单独启动时，未配置或值无效就关闭。3 仅供独立容量测试。单路径、顺序依赖、知识已充分时按原流程回答。余时不足 45 秒、轮次或工具额度不足、容器内存余量不足时保留串行核验路径。分支开销计入原任务，真实模型并发可能提高总用量或碰到限流。

每条分支沿用主模型及推理档，独立会话、临时目录和工具编号。只可使用 Read、Glob、Grep 读取当前版本授权范围，共用本次已核验的源码索引。搜索准备按现有锁串行保护，独立模型请求可重叠。附件、文件服务、知识库、写操作、再次委派都不开放给子 Agent。仅主 Agent 可以处理文件、保存和交付。分支报告必须关联该分支实际读取的证据。汇合后主 Agent 复读核心条件，确定答案的保存请求必须引用主 Agent 的复核证据。冲突、异常或遗漏需补查，无法证实的内容保留未知。

出现错误版本、关键遗漏、无依据结论、越权、错误保存或容量回退时，先停止分配新任务并确认现有任务已结束。在仓库根目录用以下命令关闭并行，保留知识侧优化。若要持续关闭，后续 Compose 部署也须传入 0。

```sh
CODE_INVESTIGATION_BRANCHES=0 docker compose up -d --no-build --no-deps --wait python-agent-runtime-a python-agent-runtime-b
```

## 进度提示和关键补查

主 Agent 首次成功读取原件后，若最近已核验至少两个文件、做过至少两次定位或完成至少四次读取，Runtime 检查可用时间、内存和共享额度，要求判定是否存在两个独立方向。继续串行五次读取或搜索后至多再提示一次。每次执行至多分派一批。单一依赖链仍应串行处理。主模型决定分派与否。

运行审计的 `usage.branch_decision` 记录提示次数 `hints`、实际请求次数 `requests` 和准入状态。已提示但模型未请求时为 `not_requested`，容量或预算不足分别记为 `capacity`、`deadline`、`turn_budget`、`tool_budget`。分派记录需结合 `source_branches` 和模型调用时间线判断真实重叠。提示次数不能当作并行次数。

首次提交关键未知项时，若未进入结束纠正、有至少 30 秒和足够轮次与工具余量，宿主在读取关闭前返回一次 `CODE_CRITICAL_REVIEW_REQUIRED`，本次尚未远端保存。补查后要升级为确定答案，必须引用主 Agent 补查后实际读取的证据，仍需通过既有逐条证据校验。未能解决的缺口保留为 partial 或 conflicted。审计的 `usage.critical_review` 仅含状态、标志和数量。`new_evidence_cited` 表示请求已引用补查证据，实际保存和索引状态另查。

涉及跨进程处理时，主会话应复核发送和接收处理的是同一业务对象，分别说明交接与生效。若 `coverage.outcome_claims` 中有尚未核实的结果，即使遗漏关键未知项也会触发同一补查规则。补查后转为确定答案时须保留这些结果的名称，每项对应结论都要引用补查后的主会话读取证据。仅给其他结论补充证据无法通过校验。

入场操作状态查询在控制面最多等待 5 秒，首次间隔 250 毫秒，逐步增加至 1 秒，受原操作和请求截止限制。终态、余时不足或已有事务时不等待。等待期间检查 Job 和执行归属，返回前重新核对原操作、授权和版本。比较状态请求次数、首次授权和首次源码工具的实际时间，单次调用包含等待时间。

## 可重放的隔离测试

```sh
PYTHONPATH=backend:. .venv/bin/python -m pytest -q -s backend/tests/test_code_investigation_benchmark.py
PYTHONPATH=backend:. .venv/bin/python -m pytest -q backend/tests/test_code_parallel_investigation.py backend/tests/test_runtime_turn_budget.py backend/tests/test_code_answer_finalization.py backend/tests/test_code_answer_search.py backend/tests/test_knowledge_runtime_dispatch.py backend/tests/test_python_file_mcp_runtime_bridge.py
```

每次启动 pytest 重建合成目录与代码答案。目录样例含 12 个可读知识库，代码样例只发布 r100，分别检查同版命中、r99 精确未命中、r100 仅作线索。预热后运行七次，逐次核对结果一致性。只比较同环境同样例，耗时不作为单测断言。

以下命令需要已构建本机镜像。容器无外网，不挂载用户数据。真实 SDK 和 CLI 使用回环服务的固定响应，每次分支模型请求延迟 350 ms。两支各读一次合成文件。serial 仅将相同的两个查询强制顺序执行。每轮两个节点同时启动，串行和并行可重复三轮，单独运行 cancel 检查取消。

```sh
for mode in serial parallel guided cancel
do
  for node in a b
  do
    docker run --rm -i -e PROBE_MODE="$mode" --network none --cpus 2 --memory 1g \
      --read-only --tmpfs /tmp:rw,size=1g,mode=1777 --entrypoint python \
      "enterprise_agent-python-agent-runtime-$node" - < backend/tests/support/code_parallel_sdk_probe.py &
    if [ "$node" = a ]; then first=$!; else second=$!; fi
  done
  wait "$first" && wait "$second" || exit 1
done
```

## 本机隔离结果

2026-12-16 记录。以下结果只度量对应样例，不推算线上 Job 用时或真实模型的回答质量。

| 样例 | 对照 | 优化后 |
| --- | --- | --- |
| 合成目录 SQL 调用 | 575 | 221 |
| 合成目录耗时，中位数及范围 | 14.896 ms（14.698–15.949） | 8.252 ms（7.878–8.828） |
| 单点精确命中 | 8 次，0.425 ms | 8 次，0.437 ms |
| 1、7、100 个候选的单轮批量校验 | 每点 3 次 SQL | 每批 3 次 SQL |
| SDK 双查询，A/B 各三组 | 2661 ms（2499–2736） | 1645.5 ms（1526–1861） |

同负载对照中分支请求并发数从 1 到 2，墙钟中位数减少 38.2%。并发时单容器峰值最高 443 MiB，A/B 取消分别用时 49 和 56 ms，均无在途读取。单点查询没有明显收益。还需观察真实模型限流、大仓库临时盘、其他任务排队和完整业务链路。

## 第二轮本机验证

`guided` 模式先让主 Agent 读取两个合成文件，回环模型确认收到宿主提示后才请求分派。A/B 同时运行时，各收到一次提示、提出一次分派，均有两个模型请求重叠，分支完成后无在途读取。真实模型的分派意愿仍需业务任务验证。

重排保留原 CPU FP32 模型、完整查询和候选窗口。长度降序排列后，尾项比本批最长项少至少 64 个令牌且长度低于其 80% 时另起一批。按原位置返回分数和截断标记。用以下命令在仓库根目录复测，卷名对应本机 Compose 项目。

```sh
docker run --rm -i --network none --read-only --tmpfs /tmp:rw,size=128m,mode=1777 \
  --cpus=6 --memory=3g --memory-swap=3g -e OMP_NUM_THREADS=6 -e MKL_NUM_THREADS=6 \
  -v enterprise_agent_knowledge-reranker-models:/models:ro --entrypoint python \
  enterprise-agent/knowledge-reranker:local -u - < backend/tests/support/code_rerank_probe.py
```

| 固定合成输入，每组四项 | 原批次中位耗时 | 拆批中位耗时 | 最大分数绝对差 |
| --- | --- | --- | --- |
| 短文本 | 1049 ms | 1004 ms | 0 |
| 长短混合 | 4809 ms | 2132 ms | 0.0000043 |
| 较长文本 | 6631 ms | 5325 ms | 0.0000019 |

每组交替运行三对。排序、有效令牌数和截断标记均一致。短文本未拆批，小幅差异按波动处理。实际业务输入分布和接近同分时的浮点影响仍需复测。

## 测试与部署记录

- 本机回归覆盖代码问答、知识工具、Runtime、文件工作区、角色授权和协议。排除 integration 和 acceptance 后，2243 项通过，32 项跳过，97 项未选入。后续对新增的分支、审计、计时、保存、取消及合同测试分别复跑，结果通过。各轮范围有重叠，不累加数量。
- 合成串行测试对每例重新建库。r100 下固定 A 字段及审核的条件，检查独立、顺序依赖、同版缺失、异常、冲突及附件信息不足的保存状态。存在关键未知时拒绝确定保存，部分或冲突报告不得产生索引任务。该测试验证存储行为，模型能否自己发现所有条件仍需逐题核对。
- 已检查 OpenSpec 严格校验、Ruff、变更应用文件的 mypy、文档链接和 Compose 配置。实际 SDK 双节点探针使用 SDK 0.2.178、CLI 2.1.318。模拟响应只用于验证工具限制、消耗记录、请求重叠和取消。
- 本机排空后更新 API、两个 Worker、Knowledge MCP 和 Runtime A/B，核对运行镜像与构建结果一致。两个节点的就绪检查、访问文件服务和知识服务的健康检查均返回 200，检出卷为只读。队列有两个消费者。文件服务本身未改动，业务卷保留。真实授权文件操作和交付仍需带附件的 Job 验收。

## 真实业务验收

在隔离环境按优化前、仅优化知识库（分支 0）、知识库和双分支（分支 2）三组分别重复。每次从同一合成快照恢复答案、索引、源版本及检出代次，固定问题、权限、模型、推理档、预算及机器配置。每轮先验证命中状态，不清理用户业务库。直接命中与需要查源码分列，冷热状态不同单列。先以串行结果核对下表，再看提速。

| 场景 | 验收要点 |
| --- | --- |
| 同版本答案充分 | 直接复用，引用同版本证据，不更新源码或重复保存 |
| 同版缺条件、高版本线索 | 回到请求版本查缺项，高版本不得作为最终依据 |
| 独立条件与失败路径 | 分支请求实际重叠，主 Agent 复读关键行，触发条件和失败后果均有依据 |
| 顺序依赖 | 沿调用链串行核验，不提前假定后续入口 |
| 冲突、超时、伪造引用、撤权 | 未补齐不得作为确定答案保存，撤权后停止，缺口和冲突清晰可查 |
| 同名附件及双实例并发 | 仅主任务可使用自身文件授权，取消或重启一侧不影响另一侧，交付和保存各至多一次 |

只收集允许的指标及证据元数据，不记录原始业务消息、源码正文或凭据。每组列样本数、中位数、范围和失败数。

- 从创建分别计至成功和交付，另计排队、首个有效源码读取、源码阶段墙钟和文件工具用时。时间区间重叠时按并集统计。
- 运行审计用量中的 `source_branches` 包含分支状态、工具和证据数量及耗时。`branch_wall_ms` 为本批总墙钟。按模型调用编号前缀分主子调用，核对 SDK 轮次、`turn_budget`、合计用量、估算成本和 `branch_accounting`。子项已计入总量，缺测保留未知。
- 源码索引复用率为同口径搜索的 `sum(reused_files) / sum(scanned_files)`。同时列出这两个值及新增校验数。分母为零时记为不适用。
- 按 `knowledge_timings` 区分工具等待、远端调用和总耗时，通过可用的 MCP 调用编号关联服务端计时。核对授权、资源、历史答案、候选批次、向量检索、重排和再次复核。阶段可嵌套，不能直接相加。工具失败和缺测单列。
- 检查证据版本、行范围、复核引用归属、结论覆盖、异常、未知项以及保存状态。实际调用加速和内容质量需要新 Job 逐项验收。
