# 业务覆盖与源码检索隔离验证

本记录只包含合成数据、隔离镜像和本地测试。真实同题验收见[待办](../../../docs/acceptance-backlog.md#代码知识与-svn)与[复测方法](../../../docs/svn-source-index.md#业务覆盖与大范围搜索同题复测)。

## 本地回归与 SDK

从仓库根目录运行以下测试。共 27 个文件，856 项通过，0 失败，0 跳过。变更的 Python 文件通过 Ruff 格式与规则检查，变更的应用模块通过 mypy。

```sh
PYTHONPATH=backend .venv/bin/python -m pytest -q --disable-warnings --tb=short \
  backend/tests/test_python_agent_runtime.py \
  backend/tests/test_runtime_http_client.py \
  backend/tests/test_mcp_tool_runtime.py \
  backend/tests/test_knowledge_mcp_contract.py \
  backend/tests/test_knowledge_runtime_dispatch.py \
  backend/tests/test_knowledge_save_diagnostics.py \
  backend/tests/test_python_job_sandbox.py \
  backend/tests/test_runtime_turn_budget.py \
  backend/tests/test_python_runtime_run_audit.py \
  backend/tests/test_python_runtime_internal_architecture.py \
  backend/tests/test_svn_source_index.py \
  backend/tests/test_code_source_search.py \
  backend/tests/test_code_source_runtime_v2.py \
  backend/tests/test_code_parallel_investigation.py \
  backend/tests/test_code_answer_finalization.py \
  backend/tests/test_code_answer_presentation.py \
  backend/tests/test_code_answer_store.py \
  backend/tests/test_code_answer_indexing.py \
  backend/tests/test_code_answer_search.py \
  backend/tests/test_code_investigation_benchmark.py \
  backend/tests/test_code_on_demand_schema.py \
  backend/tests/test_code_on_demand_bridge.py \
  backend/tests/test_code_analysis_store.py \
  backend/tests/test_code_operations_store.py \
  backend/tests/test_code_svn_access.py \
  backend/tests/test_code_resources.py \
  backend/tests/test_code_result_recorder.py \
  --maxfail=5 -rs
```

- 在 Runtime 的 SDK 钩子与知识工具桥接测试中，模拟准入、排队和获权。按符号工具可用、关闭、不可用、部分覆盖等条件，串联目录纠错、Grep、Read、触发一次关键补查、必要重读、保存和退出。缺证据保留部分报告，补齐后才能确定保存。完整旧知识直接复用、同一请求重放、索引任务去重与存储事务由相应独立用例验证。
- 覆盖空清单、缺字段、规范化冲突、删改目标、无效结论、异版本证据、补查后删项、回退扫描、取消、撤权、并行汇合及审计脱敏。保存排空测试使用真实准入绑定与预检。结构校验不能判定未申报的业务路径或引用的语义相关性。
- 在禁网、只读 Runtime 中运行实际 SDK 和 CLI，使用合成模型响应、授权与工具后端。验证授予指引可见，按名称建议 1 次，实际符号调用 1 次，并行验证读取 2 次，检索复用 6 次。GB18030 匹配、笔记权限、目录恢复、范围反馈和缓存清理均通过。观察到 13 轮，其中 5 轮计入轮次预算，8 轮豁免。未连接真实模型。该脚本检查提示和工具链，实际索引筛选与 SVN 操作由下述独立探针验证。

```sh
docker run --rm --network none --read-only --user 10002:10002 --tmpfs /tmp:rw,size=256m,mode=1777 \
  -v "$PWD/backend/tests/support:/smoke:ro" \
  --entrypoint python ea-index-runtime:verify -Bu /smoke/claude_code_notes_search_smoke.py
```

## 同卷 SVN 和双索引对照

执行 `SOURCE_INDEX_COMPARE_BASELINE=1 sh scripts/verify_svn_source_index.sh`，退出码 0。基线为本次实施前包含上一轮导航优化的工作树，候选为本次实现。镜像 ID 前缀分别为 `ea-index-runtime:coverage-base`（2ee141570e06）、`ea-index-runtime:verify`（1d4cff31bac5）。另建 `ea-index-init:verify` 和 `ea-index-sync:verify`。使用临时卷，运行容器禁网，Runtime 只读挂载，完成后脚本回收临时卷。

- 本地生成 SVN 仓库，包含 600 个干扰文件、C++、JavaScript、Vue 及非业务干扰项。首次建库 1.046 s，r1 到 r2 增量 0.067 s，回到 r1 为 0.068 s，重建 1.074 s。双节点读取、取消排空、重命名、回退和重建后核验均通过。实际符号查询返回同名声明及实现共 3 项，覆盖状态为 `partial`，不生成读取证据。
- 基线、候选依次读取同一重建后的 r1。各自每题轮换开关顺序，以关闭时的原扫描校验渲染结果、定位和中止原因，全部断言通过。表中仅比较两版都开启双索引的数值。箭头左为基线，右为候选。单值表示扫描成本相同。冷态是新会话首次执行，未清空宿主文件缓存。暖态另跑 30 次，P95 取升序第 29 项。
- 墙钟从 Runtime 搜索前置处理到原生 rg、结果映射和清理结束。扫描字节按进入搜索批次的文件计算，包含缓存复用，不代表物理磁盘读取量。高频样例受原有界扫描限制，保留中止状态，不能据此认定完整覆盖。

| 合成样本 | 扫描文件 | 扫描字节 | 冷态 ms | 暖态中位 ms | 暖态 P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 低频文字 | 1 | 105 | 33.85 → 30.86 | 34.52 → 31.03 | 65.51 → 32.65 |
| 无匹配 | 0 | 0 | 29.70 → 27.67 | 28.65 → 28.66 | 30.43 → 29.84 |
| 高频文字 | 64 | 2702048 | 82.10 → 83.81 | 48.04 → 46.63 | 59.04 → 48.43 |
| 单文件 | 1 | 52 | 10.29 → 5.80 | 6.06 → 5.24 | 7.36 → 6.28 |
| 调用形式 | 605 → 2 | 27019300 → 104 | 566.85 → 34.90 | 127.04 → 31.89 | 139.17 → 34.75 |
| 多分支 | 605 → 3 | 27019300 → 209 | 488.71 → 33.04 | 145.03 → 32.49 | 176.57 → 33.51 |
| 两字短词 | 605 | 27019300 | 461.02 → 423.30 | 75.54 → 74.80 | 98.37 → 82.78 |

- 调用形式 `\bsubmitWeight\s*\(` 命中 1 处。暖态墙钟中位数下降 74.9%，准备阶段从 124.83 降至 29.59 ms，冷态准备从 564.69 降至 32.14 ms。
- 多分支 `\bsubmitWeight\b|\bWeight::accept\b` 命中 3 处。暖态墙钟中位数下降 77.6%，准备阶段从 142.19 降至 29.87 ms，冷态准备从 486.02 降至 30.46 ms。
- 两字短词保持回退，暖态准备中位数 73.20 → 72.43 ms。高频样例冷态略升，无匹配暖态中位数相差 0.01 ms。小差异不足以判断稳定收益或退化。
- 此轮耗时测量为单次串行搜索，锁等待中位数均为 0 ms。无法量化真实并发排队收益。授权 RPC 使用本地替身。未测现场首条证据、有效定位机会、真实模型轮次、网络与端到端交付。两类选择性正则的收益只适用于本次合成样本，真实业务正确性和整体提速仍待同题验收。
