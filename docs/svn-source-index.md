# SVN 全文和符号索引

两类索引共用一个开关 `CODE_SOURCE_INDEX_ENABLED`，默认关闭。已有答案充分时直接复用，不触发 SVN 或建库。默认关闭也保留原 Grep、Glob、Read 和证据校验。启用后仅持有当前版本读取授权的执行可使用索引。

## 部署与补建

1. 保留检出卷、数据库和既有权限。先执行项目迁移流程到 173 或更新版本。旧目录的 `source_index_sha256` 为空，旧答案仍有效。先保持开关关闭，更新控制面、知识服务、Worker、Runtime A/B、控制器和版本化 Skill。同步发布修改后的工具说明和提示合同。切换前停止接收新任务并排空旧执行。
2. 在有网构建机按目标架构使用主 Compose。控制器的 `./knowledge.sh build` 会按主 Compose 构建 `knowledge-sync`。同时按平台发布流程构建两个 Runtime。同步镜像从 `ones-mcp` 派生，额外安装固定版本 Universal Ctags 和验证 prlimit。Runtime 仅需共享读取代码、SQLite 和 ripgrep。两端均执行 FTS5 三字符、无正文、删除自检。离线交付应连同发布所需镜像一起导出、校验并导入目标架构的成品，使用 `--no-build`，不要在离线机临时安装软件包。
3. 校验 `code-svn-checkout` 是同一命名卷。初始化器只处理既有存储根，禁止递归修复。卷根下保留 `.source-index/<checkout_id>/`，由构建器创建并标记。目录属主和属组与卷根一致，权限 0750，成品 0440。同步服务以 10003:10010 写入，两个 Runtime 以 10002 加附属组 10010 只读挂载。已有同名非受管目录、异常权限、硬链接或符号链接应先排查，禁止强行接管。索引含敏感的派生信息，按源码保护，不对外共享。
4. 在隔离项目先只让同步服务以开关开启的环境启动。与控制器共用的部署配置也需持久化这一值。管理检出、重新校验会在核验完成后建库，实际 SVN 更新会尝试增量构建。同版本 inspect 保持只读。旧目录可在空闲期补建，指定原登记资源和目录 ID。

```sh
docker compose exec -T knowledge-sync python -m app.cli.rebuild_source_index \
  --resource-id "$RESOURCE_ID" --checkout-id "$CHECKOUT_ID"
```

维护命令使用原受管检出的连接，锁定目录并核查既有范围和版本。会查询 SVN 核验清单，不执行 checkout、update 或修复。人工登记且没有受管检出历史的目录沿用 `app.cli.register_code_checkout`，使用原登记项、原目录和完整原选择重新核验。禁止扩大选择。忙时等待执行正常释放。磁盘不足或索引异常时排除问题再重试。禁止清空工作副本或手工写摘要。

5. 补建成功后在隔离项目重新创建两个启用开关的 Runtime。验证两端均能按授权过滤并降级。只有[现场待办](acceptance-backlog.md#代码知识与-svn)逐项通过，才扩大范围。真实模型中需同时比较直接复用、同版查源码、切版，固定同一环境、问题、权限、模型、预算和初始知识，交替执行且新答案不能污染另一组。

## 故障与回滚

- 受管检出或补建最多给构建 180 秒，问答切版最多 10 秒，在线操作另外预留 5 秒给收尾。单个构建进程内限一个构建，成品上限 1 GiB，开始时需至少 1.5 GiB 可用空间。旧成品和新暂存会短时共存。未通过摘要、格式、物理身份、范围、版本或代次检查的索引不参与筛选。下一次独占操作回收孤立成品。退役按 checkout 身份回收。
- 只有大小写敏感且所有备选词均至少三个字符的受支持字面量使用候选筛选。未覆盖文件交原扫描处理。单文件、小范围、高频、复杂正则等回到原扫描。数字审计中 `index_fallback` 的 1 表示表达式不适用，2 表示缺摘要，3 表示范围或命中比例不适合，4 表示索引不可用或超时。区分 `index_excluded` 与进程内缓存 `reused_files`。被排除的文件仍验证工作文件和 SVN 基准文件状态。源码冲突或撤权必须停止。
- 主执行可用 `lookup_source_symbol` 查精确名称，可选作用域与授权相对路径。最多返回 32 个候选，标注覆盖和截断。首版解析 C/C++ 和 JavaScript，Vue 保留全文检索。重载、声明、宏、虚调用及前后端关联均须查引用并 Read 原文。查不到或覆盖不全不能证明不存在。索引不能创建证据或代替业务复核。
- 出现关键遗漏、越权、错误引用、无据结论或支持状态退化，立即停止放量。排空旧执行后持久化 `CODE_SOURCE_INDEX_ENABLED=false`，重新创建同步服务和两个 Runtime，恢复上一版发布合同并复测。无须删除索引、回退 SVN、清空知识或回退迁移。临时命令如下。

```sh
CODE_SOURCE_INDEX_ENABLED=false docker compose up -d --no-build --no-deps --force-recreate \
  knowledge-sync python-agent-runtime-a python-agent-runtime-b
```

## 在隔离容器复测

在仓库根目录构建独立标签。脚本使用新建的临时卷、禁网容器、合成仓库和合成授权。执行完仅回收本轮创建的卷，不连接已部署服务。基准覆盖 Runtime 前置检查、搜索锁、预处理、原生 rg、输出映射、后置检查与清理。授权 RPC 使用进程内替身，未计入模型及网络延迟。

```sh
docker build -f backend/Dockerfile --target code-storage-init -t ea-index-init:verify .
docker build -f backend/Dockerfile --target knowledge-sync -t ea-index-sync:verify .
docker build -f backend/Dockerfile --target python-agent-runtime -t ea-index-runtime:verify .
sh scripts/verify_svn_source_index.sh
```

题目与必需证据见 `backend/tests/test_svn_source_index.py`。实际容器样本与结果见[隔离验证记录](../openspec/changes/index-svn-source-and-symbols/evidence.md)。
