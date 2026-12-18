# 本地隔离验证记录

## 5.1 四种索引状态

在仓库根目录运行 `.venv/bin/python -m pytest -q backend/tests/test_svn_source_index.py -k navigation_to_partial`，4 项通过。合成 r7 工作副本使用 SQLite 索引与受管文件读取，符号解析器、SDK 工具序列、授权登记和远端保存使用测试替身。保存请求经知识桥、关键补查与结果结构校验，持久化另由答案存储测试覆盖。

| 场景 | 符号定位 | Grep 使用全文索引 | 工具尝试次数 | 宿主登记 Read | 保存请求的支持状态 |
| --- | --- | --- | ---: | ---: | --- |
| 限定到已覆盖文件 | indexed | 是 | 9 | 2 | partial |
| 关闭索引 | 未派生 | 否 | 8 | 2 | partial |
| 范围含未覆盖文件 | partial | 是 | 9 | 2 | partial |
| 缺少有效索引摘要 | unavailable | 否 | 9 | 2 | partial |

四组均核实合成规则中的严格模式和阈值条件。目录拒绝后在合法目录继续，压缩后 Grep 命中已验证行段时能关联首次原引用，不产生新证据。首次保存因关键未知项要求复核，完整重读后仍缺少现场阈值，保留未知。每组只有一次保存请求到达模拟远端，未生成确定答案。工具尝试数含一次目录拒绝和首次保存纠正。

固定序列用于验证行为、预算与证据边界，不反映模型实际选路和交付时间。不能据此认定实际提速或回答质量持平。


## 5.2 联合回归

在仓库根目录用项目虚拟环境运行以下 19 个测试文件。修正 SDK 提示传递后复跑，679 项通过，0 失败，0 跳过。测试执行时间 66.47 秒，仅用于复现。

```sh
.venv/bin/python -m pytest -q --disable-warnings --tb=short \
  backend/tests/test_python_agent_runtime.py \
  backend/tests/test_runtime_http_client.py \
  backend/tests/test_mcp_tool_runtime.py \
  backend/tests/test_knowledge_mcp_contract.py \
  backend/tests/test_knowledge_runtime_dispatch.py \
  backend/tests/test_knowledge_save_diagnostics.py \
  backend/tests/test_python_job_sandbox.py \
  backend/tests/test_runtime_turn_budget.py \
  backend/tests/test_python_runtime_run_audit.py \
  backend/tests/test_svn_source_index.py \
  backend/tests/test_code_source_search.py \
  backend/tests/test_code_source_runtime_v2.py \
  backend/tests/test_code_parallel_investigation.py \
  backend/tests/test_code_answer_finalization.py \
  backend/tests/test_code_answer_presentation.py \
  backend/tests/test_code_answer_store.py \
  backend/tests/test_code_answer_indexing.py \
  backend/tests/test_code_answer_search.py \
  backend/tests/test_code_investigation_benchmark.py
```

- 本次涉及的 22 个 Python 文件通过 Ruff 规则及格式检查，10 个应用模块通过 mypy，`git diff --check` 通过。
- `npm run openspec -- validate guide-source-navigation-and-evidence-reuse --strict` 通过。
- 使用固定种子 701 生成 10,000 组随机闭区间，将缺口结果与逐行集合差集对比，全部一致。
- 在现有 Runtime 镜像启动独立、禁网、只读容器，只读挂载工作区的 Runtime、共享模块和测试辅助目录。执行 `backend/tests/support/claude_code_notes_search_smoke.py`，使用实际打包 SDK、CLI 和容器内合成模型服务。远端授权与符号候选为合成返回。没有连接运行中的业务服务或挂载真实源码。
- 首次验证发现 CLI 只将 MCP 结构化正文送往模型，单独追加文本块不够。修正为在宿主验证后关联到当前请求的 `PostToolUse.additionalContext`，不改结构化授权或符号数据。复测从下一轮模拟模型请求确认授权指引、Glob 示例、拒绝纠错、近期已读记录、Grep 原引用和符号起始行提示均可见。两次并行 Read 完成原件核验，13 轮观测中 5 轮计费、8 轮按原规则豁免，结束无待定轮次。

## 未执行

保留第 6 组现场对照、业务盲评和放量判断。未重启或替换在运行的服务，未使用真实模型或真实业务消息。真实验收要求见[验收待办](../../../docs/acceptance-backlog.md#代码知识与-svn)。
