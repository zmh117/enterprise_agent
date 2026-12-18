# 按需代码知识库运维

整版代码预提取已退役；现行能力是按需检出、授权读取与答案入库。部署前将 schema 升级到
当前 head（现为 `165`），并协调更新 API、调度 Worker、两个 Runtime、knowledge-sync、
knowledge-mcp 与前端。Windows/Linux 宿主、真实跨版本变化与并发重排等仍待验收，见
[验收欠账](../acceptance-backlog.md)。

## 使用流程

在“工具资源 → 知识库”新建**代码知识库**，输入已由部署端登记的 SVN 地址，浏览并选择文件/文件夹检出，或者选择已登记的完整工作副本。保存源码配置后，显式初始化、验证并发布代码答案索引。PostgreSQL 使用平台内容库，Qdrant 使用当前受管服务中的独立代码集合；不接受 ONES 外部只读连接作为自动写入目标。Embedding 和重排复用现有服务，状态显示在同页“知识库服务”。

代码问题必须明确包含一个环境和 SVN 数字版本，例如“环境：prod，SVN r100，工单发布提示数据异常，为什么”。用户提供知识资源编码时可直接用 `knowledge_search(resource_code=资源编码, environment=环境编码, svn_revision=用户版本, query=问题)`，后续工具使用返回的 `knowledge_base_id`；没有编码时再查目录。代码目录使用 `source_kind=code` 和精确 `environment` 编码，仅选择关联该环境、当前获准且已发布的知识库；同环境多个库时请用户选择。搜索、全文读取、源码操作和保存必须保持同一环境。知识搜索先查 r100；最近且有权限的更高版本仅作线索，必须检查 r100 源码才能形成 r100 答案。缺少环境或版本时澄清，不从 HEAD、当前目录、应用默认或历史回答猜测。纯 ONES 问题不要求提供 SVN 版本；同一 Job 的附件读写继续使用原文件沙箱权限。

完整答案注明适用条件和版本。每次有效问答由结果收尾写入私有 `code_qa_record`；仅完整核验的知识结论进入共享文档和增量索引，命中缓存不会重复分块或 Embedding。当前 Job 读取源码后可保存受支持答案，原 Job 负责回答，不再运行预提取 Agent。

默认回复使用业务语言，说明结论、触发条件、相关执行过程、操作影响和必要的待确认项，保留环境、SVN 版本与适用业务端。涉及取值、业务判断或排查时，可主动展示已核验且获准披露的表名、字段名、枚举值、关联关系和 SQL。说明取值顺序和回退条件。仅核实前端变量或接口返回字段时，明确说明尚未确认数据库映射。枚举含义和现场根因仍须有证据。

状态变化和数据更新按实际路径核对。例如某系统将工单结束请求写入缓存，再由后台进程提交数据库更新。回答要区分结束步已完成、请求已受理和数据库状态已生效，说明进程如何取到同一工单、提交条件、失败影响及后续联动顺序。只查到缓存写入时，说明下游尚未核实。同步直写按实际事务解释，不能套用此示例。

首次保存和复用时都保留这些执行事实。对需要确认的结果，`result.coverage.outcome_claims` 将结果名称关联到同一答案中的结论编号。例如 `{"正常结束":"finish","终止":null}` 表示正常结束关联到 `finish`，终止路径仍需核实，只能保存部分或冲突报告。宿主检查已声明的关联和实际读取记录，仍需由模型核对所有相关路径及证据含义。旧答案如果只笼统说明“更新状态”，应针对当前问题补查或限定结论。完整证据已足够时可直接复用。

系统实际使用的 SQL 可单独列出，现场参数换为占位符。根据已核验的映射另写的只读查询要标明“排查示例”。展示或复用 SQL 不会授予执行权限，实际查询仍受数据库授权、表结构和只读策略约束。即使要求技术分析也不展示程序源码，包括拼接 SQL 的程序片段。普通回复省略路径、行号、工具回执和保存过程。

共享知识的答案正文保留这些数据依据、脱敏 SQL 及其用途、适用条件和例外，结论关联实际证据。复用同环境同版本的完整答案时继续保留相关信息。旧答案不会自动补齐字段，缺少本题所需映射时在原任务补查或指出缺口。私有问答记录仍过滤代码块，核对 SQL 是否入库时请查看获授权的共享知识全文。

配置、操作和页面初始值问题须追踪相关“前端配置 → 执行产值 → 目标页面取值”。读取组件定义、事件绑定及必要语言资源，核验配置保存、控件输入/执行写值和下游读取；只核验当前问题需要的环节。答案先说明已确认的页面位置、可见控件、填写内容、生效动作与预期结果，再解释必要原理。页面标签、必须原样填写的文字或变量表达式应保留，不能作为内部代码信息删去。不能从后端字段推断必须使用变量选择器或重新进入页面；缺少影响步骤的证据时明确缺口并保留 partial，不在正文给出确定步骤后只用末尾免责声明处理。

旧答案复用也检查 conditions/coverage/unknowns：同版本 supported 若只覆盖后端逻辑，不能据此回答新的配置操作问题，应在原 Job 补查必要证据；覆盖充分则继续直接复用。用户提供的操作经验须注明来源，不能自动写成源码已核验的知识。目标环境验收须覆盖完整配置链、旧知识缺口补查和必要前端文件不可读三种情形，核对后台实际 Read 证据与 claim/unknowns，而不只检查答案是否提到了页面名。

业务答案正文与详细证据分开保存。模型只对实际采用且本次成功读取/保存的答案，在回复末尾逐条附 `<!-- code-answer:<document_id>@<revision_id> -->` 内部标记；结果收尾核验同任务、环境、来源与版本后写入私有问答的结构化引用，在会话、报告、Job 结果和投递前移除标记。标记本身不授权、不证明答案有效，无 ID 时不得编造；已有源码证据记录保留路径、行号和校验信息，不为追溯额外保存源码全文。

本回答约束使用 Prompt v24，要求核验业务执行过程和最终结果，保留已核验的数据依据。更新 API、Agent Worker、Job Dispatcher、Channel Dispatcher、Webhook Worker、knowledge-mcp 与两个 Runtime，使 Prompt 版本及工具说明一致。`code-business-query` 内容冻结在 Agent Publication 中，需保存新草稿并发布 Agent，再由业务应用更新绑定并重新发布，以新 Job 验证。修改 Skill 文件不会覆盖既有发布或历史任务。此次调整不需要数据库迁移或重建知识索引。版本核对见 [runtime-prompt-version-drift](../runbooks/runtime-prompt-version-drift.md)，待验证项目见 [验收欠账](../acceptance-backlog.md)。

同版本纠错先读取完整原答案，再用它的 `question_text` 重新 exact 检索，并以这次检索申请源码授权。保存时沿用原问题和身份条件，带实际读取的 `expected_current_revision_id`；新的用户纠错说明不能直接替代原问题身份。已准入的分析不能中途换题，冲突时不要移除 CAS 字段后另建文档冒充纠错。真正不同的业务条件应作为独立问题记录，并明确原答案是否仍适用。

## 容器与目录

代码问答可用 Write 在当前执行的 `work/notes/` 保存 Markdown/TXT 分析笔记（版本、证据引用、已查范围、未知项），其他目录及源码继续按原权限限制。笔记仅作临时推理，不是源码证据，不自动入库；Write 仍计轮次，Read/Glob/Grep 保留审计并免计任务轮次。SDK 停止后统一清理，异常残留使用已有恢复扫描。

源码 Grep 在一次模型调用内自动分页枚举 SVN 已跟踪的授权文件，以最多 32 文件/8 MiB 为批次筛选（单个已验证文件沿用原有 15 MiB 上限）。无命中副本即时删除，只保留最多 32 个/32 MiB 的命中文件供原生 Grep 输出。总扫描预算为 256 MiB、100000 个授权目录项、30 秒；预算耗尽、非文本/超单文件容量跳过、输出截断均显式标记不完整，不能据此断言规则不存在。源码根搜索只覆盖 grant 授权子集。Runtime 镜像安装 ripgrep，由宿主固定参数执行；Agent 不获得 Bash。

源码 Read/Grep、SVN 单文件 diff 和 log 提交说明不再使用文件名/内容敏感启发式拦截。已授权的语言资源和配置文件按普通源码处理，仍验证路径、固定版本、SVN 跟踪和工作副本完整性；平台连接凭据仍仅由基础设施解析。部署此调整时更新 `python-agent-runtime-a`、`python-agent-runtime-b` 和 `knowledge-sync` 的镜像，并重新发布 `code-business-query` Skill、显式更新应用绑定；无需数据迁移、重新检出或重建向量索引。旧任务中的 `CODE_SOURCE_SENSITIVE` 是历史结果，不随部署改写。

支持 `type=cpp` 等常见类型以及 `*.{cpp,h}` 简单扩展名组合。上下文超过 5、head_limit 超过 200 或设为 0 时收紧并反馈实际值；未知字段、非法模式返回固定字段提示，不回显输入。缓存仍共享 Job 沙盒配额、不可由模型直接访问，调用结束或失败清理；取消时停止准备线程后再清理。命中仍须 Read 原文件取得证据，Read 上限 400 行。

业务报错解释遵循“提示文案→错误符号→实际抛错分支→状态/配置→动作顺序和入口”。仅定位文案不能证明业务触发条件、事务回滚或前端展示链；缺失关键链时保存 partial。此规则已纳入当前 Prompt，能力仍为 `code-source-capability/v3`。API、Worker、两个 Runtime 与相关执行入口需协调构建更新；不改写历史 Job。版本化 Skill 必须重新发布，并显式切换获授权应用；修改磁盘不会替换旧发布。

- `code-svn` 是可选的本机 SVN 服务，真实部署也可以连接现有 SVN。
- `knowledge-sync` 含 SVN CLI，负责浏览、检出、update/log/diff/blame 和代码答案增量索引；新增结果端点仅容器内网络的 8096 端口，不发布宿主端口。
- 两个 Runtime 都只读挂载 `/var/lib/code-svn/checkout`，没有 SVN 凭据和源码写权限；源码只允许经过路径守卫的 Read/Glob/Grep，SVN 操作通过已有 MCP。混合文件任务的 Write/Edit 只能作用于原文件沙箱授权区域，不能写源码。
- `CODE_SVN_CHECKOUT_VOLUME` 为 Docker local 命名卷，默认 `<项目名>_code-svn-checkout`；`CODE_SVN_LOCAL_STATE_ROOT` 提供受管登记和 SVN 客户端认证配置。运维控制器从实际挂载的 Name 复用源码卷；状态 bind 使用 daemon 路径，不能把 PowerShell 的 `C:\...` 拼进 Linux 容器命令。
- 主 Compose 的 `code-storage-init` 一次性准备源码卷根和状态目录；仅源码与 SVN 状态目录允许自动创建，消费者等待实际权限探测成功。保留现有凭据文件，只传文件引用，不输出内容。
- 启动前需单独预检时，先运行 `docker compose run --build --rm --no-deps code-storage-init`，再运行 `deployment_check.py check --require-code`；普通 `up -d --build` 已包含目录初始化。
  执行器为 10003:10010，A/B 通过 supplementary group 10010 只读访问。SVN 子进程使用
  0027 创建掩码，身份标记为 0640，凭据入口的私有掩码不变。旧目录权限不符合时保留数据并
  按部署手册处理；权限错误为 `CODE_CHECKOUT_PERMISSION_DENIED`，不再误报身份变化。

三个宿主系统均运行 Linux 容器和同一套 SVN CLI；无需把 TortoiseSVN 安装到 Runtime。当前真实 CLI 验证是在 Mac Docker 的 Linux 容器中完成，不代表另外两种宿主已经通过。

首次检出通过 `mkdir` 独占创建最终目录，保留数据库 `preparing` 状态和写占用；SVN 下载、版本/范围/身份核验全部成功后，才在事务中标为 `ready` 并允许绑定、分析。目录在宿主盘上出现不代表任务已完成。此流程不依赖 `renameat2(RENAME_NOREPLACE)`，不使用“检查不存在后普通 rename”的覆盖风险回退，也不额外复制整份工程，适用于不支持该改名标志的 Windows Docker Desktop 9p 绑定盘。已有文件、空目录、符号链接及并发任务占用的同名目标均拒绝复用。

检出下载失败、取消或后置校验失败时保留已创建的目录，保持 `invalid`，不自动覆盖、清理或续拉。管理员可在原知识库的失败任务旁点击“重新校验已有目录”，使用同一目录、原 SVN 版本和范围，只校验、不下载。只有来源、持久身份、版本、远端完整清单与本地条目、完整深度及干净状态全部通过，才登记 `ready` 并可绑定。存在未停止操作、读者/写者、后续任务或连接变化时不能抢占。历史失败没有阶段信息时保持未知；没有物理身份的旧记录只能经该显式入口在原受管路径重新核验。不要删除数据库记录或手工改为 ready。

升级前等待活动 SVN 操作结束，再执行 `docker compose up -d --build --no-deps api-server knowledge-sync admin-web`。不需要数据库迁移、重建 Runtime 或重新发布 Agent。不要删除源码存储卷或使用 `down -v`。若旧服务已删除目录，重新校验会失败，此时才需要重新检出；已保留完整目录无需换名重下。旧 `.partial-*` 不能冒充原登记目录。

代码问答已纳入唯一主入口 `docker-compose.yml`，不再使用额外的代码知识库 overlay。主文件同时给 API 和两个 Runtime 挂载专用凭据与固定环境配置。`CODE_RUNTIME_BOOTSTRAP_TOKEN_HOST_FILE` 可指定已有专用凭据文件；留空使用 `${HOME}/.config/enterprise-agent/code-runtime-bootstrap-token`。新环境使用 `scripts/bootstrap_agent_runtime_secrets.sh` 幂等生成此文件，已有环境继续使用原文件，不轮换或复用 ONES 凭据。后续构建、更新只使用主文件：

```sh
docker compose -f docker-compose.yml up -d --build --no-deps api-server agent-worker job-dispatch-worker channel-dispatch-worker webhook-worker knowledge-mcp python-agent-runtime-a python-agent-runtime-b
```

Windows PowerShell 同样使用上述 `-f` 参数；凭据宿主路径根据该机器配置。不要把凭据值放进命令或日志，也不要复用 ONES 的凭据。

涉及 Prompt 或工具合同升级时，先在维护窗口暂停新请求并等待现有执行退出，再更新上述服务。`channel-dispatch-worker` 接收钉钉任务，`webhook-worker` 接收 Webhook 任务；两者创建 Job 时也会检查 Runtime Prompt 版本，不能漏更。仅更新 API 和 Runtime 会造成页面能激活应用、钉钉请求却报“所选 Agent Runtime 当前未就绪”。更新后分别从 API、Channel Dispatcher、Webhook Worker 核对被动 Runtime 检查结果为 READY、Prompt MATCH；容器 heartbeat healthy 不能代替这项检查。修复后发送新请求验证，不重放已拒绝消息。

缺少代码分析运行配置的 Job 应直接返回 `code_runtime_unavailable` 与明确中文提示，不自动重试；恢复部署后通过新的 Job 验证，不改写历史失败记录。

## 升级到当前 head

1. 在维护窗口备份数据库，暂停新代码问答、预提取任务和 SVN 写操作，排空在途 Job。停止旧 API、Worker、两个 Runtime 及 knowledge-sync，确认旧容器、外置写入进程及其分析和 SVN 子进程均已退出。读取 `schema_migration` 的实际 head。
2. **账本为 `159` 时，先在维护进程中运行 `python -m app.cli.code_knowledge_inventory`。** 核对盘点中的旧来源、文档、索引、检出及待保留的其他来源。若有待退役数据，确认备份可恢复且清理范围已获批准，再使用本次盘点返回的 `digest` 执行以下命令。`--old-containers-stopped` 表示操作者已核实停机。若清单已变化、仍有活动写入或发现旧向量索引，按错误码处理后重新盘点。

   ```bash
   python -m app.cli.retire_code_preextraction --inventory-digest "${INVENTORY_DIGEST:?请先填入本次盘点的摘要}" --old-containers-stopped
   ```

3. 清点及必要的退役完成后，运行目标版本的 `migrator`。迁移 `160` 会检查旧候选、绑定和活动检出是否清空，然后才能继续升到目标 head（当前 `165`）。已执行 `160` 的库直接走后续迁移，空库按[自举手册](schema-baseline-bootstrap.md)建库。如果更早的旧库包含预提取数据，先用相应版本的 migrator 升至 `159`，完成第 2 步后再跨越 `160`。
4. 迁移成功后，协调更新 API、agent-worker、job/channel/webhook 调度 Worker、两个 Runtime、knowledge-sync、knowledge-mcp 和 admin-web。按 `database_policy.py` 核验 knowledge_mcp_reader 的列权限，重新验证并发布需要新工具合同的 Agent 和应用。
5. 用新 Job 验证指定环境与 SVN 版本的问答、答案保存和索引。若要登记既有工作副本，使用 `app.cli.register_code_checkout`，`--select` 必须与目录完整内容一致。

Prompt 不一致见 [runtime-prompt-version-drift](../runbooks/runtime-prompt-version-drift.md)；未完成验收见 [验收欠账](../acceptance-backlog.md)。

## 并发与恢复

### 页面连接真实 SVN

在具体代码知识库的「SVN 工程检出」中只填写一次本机或远端 SVN 服务的仓库/分支地址（http://、https://、svn://）。选择「无需认证」并点击「浏览目录」时，按填写地址直接连接，不套用部署登记中的地址映射；建立资源所属的匿名连接，不创建凭据。匿名连接以空 secret_ref 表示，不加载其他已保存账号。localhost/127.0.0.1 指执行容器自身，连接宿主机 SVN 必须填写容器可访问的实际地址。

需要认证时选择「配置用户名密码」，点击「保存连接并浏览」。操作者需要知识管理和凭据创建权限。账号密码保存到既有加密凭据中心，浏览、检出和后续问答只引用连接 ID。保存后保持账号模式，清空密码输入并显示已保存；本次表单未修改地址、用户名或密码时，点击「浏览目录」复用该连接，不重复创建凭据。修改地址或账号后需重新填写密码，输入新密码会保存新连接。旧发布继续固定原连接，重新浏览、检出/绑定、验证和发布后启用新配置。页面不展示“已保存 SVN 连接”下拉框；刷新页面后不会回填或读取密码。

首次连接自动识别并固定仓库 UUID 和分支。支持 HTTP、HTTPS 和 SVN 协议，不需要预先登记 URL，不支持 file:// 或 SSH 隧道，不在 URL 中嵌入密码，不提供跳过证书验证选项。企业自签 CA 可以安装到系统信任链，或把公开 PEM 证书以 `.crt` 扩展名放入部署的 `client/trusted-ca/` 目录（容器内 `/run/code-svn-auth/trusted-ca/`，沿用只读挂载）。页面连接每次从该目录生成临时 CA 配置，目录可缺省；损坏或链接证书会返回证书错误。不要放入私钥或账号文件。本地 SVN 初始化自动把公开 CA 写入 `trusted-ca/local-svn.crt`，证书更新后重新初始化会同步该文件，不改变其他 CA。SVN 使用 `--password-from-stdin` 和 `--no-auth-cache`，密码不进入命令行、工作副本或 Agent。认证、证书和网络失败会分别提示；修复配置后再重试。

`code_svn_request_failed` 表示 SVN 进程以非零状态退出，且数字错误号没有命中已知分类；仅凭该码或运行时长不能断定是网络、权限、磁盘或工作副本错误。新的浏览/检出失败会在现有操作记录 `result_json.diagnostic` 中保存固定操作名、退出码及最多 8 个 `E` 加六位数字的 SVN 错误号，关闭弹框后仍能读取；页面展示这些详情和任务 ID。原命令、URL、参数、stdout/stderr 原文不落库、不写日志。已知分类同样保留数字错误链；无标准错误号时显示「未提供」，负退出码不直接认定为 OOM。旧失败记录无法追溯已丢弃的错误详情；更新 API、`knowledge-sync` 与 `admin-web` 后，优先对保留目录发起重新校验获取证据，不要求提供完整日志、账号密码或直接执行绕过平台的 SVN 命令。本诊断补充不需要数据库迁移，也不代表已经修复现场 SVN 失败的根因。

工作副本错误按 [Apache Subversion 的错误定义](https://subversion.apache.org/docs/api/latest/svn__error__codes_8h_source.html) 分类：`E155037` 对应 `CODE_SVN_WC_CLEANUP_REQUIRED`（上一次操作未完成），`E155004` 对应 `CODE_SVN_WC_LOCKED`（工作副本写锁），`E155032` 对应 `CODE_SVN_WC_DB_FAILED`（工作副本元数据数据库异常）。具体工作副本状态优先于通用连接包装错误，并保留同次返回的数字错误号。分类只用于诊断，不会自动执行 `svn cleanup`、删除锁或重试 update；维修仍需确认实际进程停止、取得独占并重新核验。独立探测中中断 update 后复现 `E155037`，只能证明该探测的状态，不能据此补写历史任务的根因，也不能直接认定为 9p 故障。

`code_collection_interrupted` / `code_checkout_interrupted` 是旧版取消回调的笼统结果，不是 SVN 返回的原生错误号。旧代码把停止信号及心跳检查中的各种异常都折叠为取消，不能仅凭它认定容器重启、网络故障或超时。新版保留配置/授权变化等已知错误；任务总期限到达返回 `CODE_OPERATION_EXPIRED`，执行权失效返回 `CODE_OPERATION_LEASE_LOST`，未知心跳异常返回 `CODE_OPERATION_HEARTBEAT_FAILED`，服务停止或执行器换代返回 `CODE_EXECUTOR_STOPPING`。浏览总期限从提交起为 120 秒，检出为 1800 秒（包含排队、下载与核验），执行权续期为 30 秒；本修复不延长期限、不绕过续期检查、不自动重试写操作。执行器换代可能由内部结果端点停止或调度循环异常触发，即使 Docker 容器没有重启；worker 日志只记录固定错误码和异常类型，不记录异常原文。原进程终止和执行线程退出也需要时间，`finished_at` 不能当作首次中断时间。现场排查应对照 `created_at`、`started_at`、`deadline_at`、`lease_until`、`finished_at` 以及同期 worker 分类日志，旧记录无法补出已丢弃的心跳异常。残留目录保持不可分析，不得将其当成完整检出或自动覆盖。

每个执行中的受管 SVN 操作使用独立续租线程，复用既有数据库连接池但使用独立事务；每 3 秒续期，每次数据库操作有 5 秒 I/O 上限。检出线程的取消回调只检查本地状态，不执行 SQL，因此磁盘统计、路径解析或文件 stat 阻塞不会阻止续租。首次续租成功才进行源码操作；权限、配置、执行权失效或服务停止时，监控器终止该任务的 SVN 子进程并记录带任务 ID 的分类日志，不输出 SVN/数据库异常原文。它不释放目录、不续拉；原执行线程必须等待子进程退出及在途文件操作结束后才记录失败并释放占用。完成操作时先停止并等待续租线程，再在既有事务内复核执行权及发布结果，避免迟到心跳和终态写入竞争。30 秒执行权和任务总期限仍保留；不允许已过期执行权重新续期。隔离 PostgreSQL 测试实际阻塞主线程 31.5 秒验证持续续期，独立进程测试验证阻塞期间取消只终止本任务子进程且不提前释放目录；这些证据不等同于已复现某次 Windows 现场中断。

「源码与目录绑定」只选择已完成的检出目录，系统从唯一成功检出记录自动关联原始 SVN 连接，只读展示实际地址和认证方式，不再手选访问登记。同地址新增连接不会改变原目录的关联；保存接口不接受 `svn_access_ref`。连接归属、摘要或仓库身份不匹配，以及缺少成功检出来源的维护登记目录，不能新绑定；需在当前知识库配置连接并检出后选择新目录。既有发布仍固定原配置，未引用的历史连接也不会自动参与匹配。

关闭弹框不会删除已经保存的 SVN 连接或成功检出记录。重新进入时应打开检出时的同一知识库；页面连接归属于该知识库，同一个 SVN 地址不代表不同知识库可以共用其连接。目录下拉中连接无法用于当前知识库的项标为「当前知识库不可用」并禁选。若已有绑定的连接变更或丢失，页面保留该项并显示原因、阻止保存；先核对目录所属知识库和原始连接，不要仅因提示就重复检出。

「关联环境」复用工具资源中的环境，可以多选；同一代码知识库可服务多个环境。环境归属随源码配置修订保存并发布，知识目录返回环境编码和名称；关联不增加知识库授权或数据库访问权限。

### 从旧设备号登记升级

新检出将持久身份标记保存在 `.svn/enterprise-agent-identity` 中，正常重挂载不会改变该身份；Runtime 在每次分析期间仍检查本地设备号/inode，检测执行中的目录替换。不要删除、复制或修改身份标记来绕过保护。

先更新 API、knowledge-sync 和两个 Runtime，确认目录没有未释放读占用或未停止 SVN 操作，再在 knowledge-sync 的部署上下文中执行：

```sh
python -m app.cli.register_code_checkout --registration <已有部署登记键> --directory <既有检出子目录> --select set_server --select set_web/EBR --select set_web/JTH --repair-identity
```

命令持有目录行锁，完整核验 SVN 来源、范围、干净状态和原 revision，再升级旧身份并递增代次；不检出、不更新、不回滚源文件。新协议的标记不匹配仍拒绝，不能自动重建。`WORKSPACE_BUSY` 时先等待真实执行停止，不能改数据库强行释放。

迁移 161 新增连接元数据和环境关联表。升级已有 knowledge-mcp_reader 账号时，在受信管理连接执行以下固定列授权；新建账号使用更新后的 `services.knowledge_mcp_server.database_policy` 即可。不授予连接表或 Secret 读取权限：

```sql
GRANT SELECT (revision_id, environment_id) ON knowledge.code_resource_environment TO knowledge_mcp_reader;
GRANT SELECT (display_name, status) ON platform_environment TO knowledge_mcp_reader;
```

同一目录同版本可多个读者并行；修改独占，更新后原子转为当前 Job 的读占用。读者到期、Job 结束或网络失联不代表读取停止。只有 Runtime 实际停止工具/SDK，并记下对应 invocation 的停止证明后才释放。取消一个 Job 不释放其他 Job 的占用。

SVN 子进程继承 `.executor-locks` 中对应操作的 OS 文件锁。Worker 重启仅在锁已释放且 owner/claim 与数据库一致时确认旧执行结束；update 不自动重放。未知或损坏的停止证明需要维护核查，不能删除锁文件强行放行。该机制面向同一 Docker daemon 上的共享文件系统，不支持未经验证的多宿主网络盘。

索引任务在 PG 中与答案同事务提交，失败有界重试，达到上限后在代码 KB 内重试。暂停只暂停派生工作，不阻止问答记录。向量点包含任务代次，召回先限定当前 PG ready 代次；迟到请求不会覆盖新代次。移除只删除捕获上限及以下代次，不影响之后重新收录的点。响应丢失时检查前 8 个代次的不可变向量并复用，不重新运行问答模型。失效旧点即使尚待物理清理，也不能作为有效答案。

SVN diff/提交说明只在有界内存保留，单响应不超过 512 KiB，总缓冲 8 MiB，最长 60 秒且不超过任务截止。只读结果丢失可以在原授权/版本下重新取得并比较摘要；摘要变化则拒绝。不要把日志、原文或凭据写入排障报告。

代码分析会话设置 `--no-session-persistence` 和 `CLAUDE_CODE_SKIP_PROMPT_HISTORY=1`，防止 SDK 将源码读取及 SVN 原文另存为会话转录。审计只保留工具、版本、授权范围等安全元数据。不要为排障打开包含完整请求/响应的 SDK debug 日志。

管理页面的目录预览不含源码或提交正文，允许最多 2 MiB 的固定字段路径清单，仍受总内存 8 MiB、60 秒过期和管理员权限约束。只有管理 browse 分支启用该限额；问答 SVN 原文维持单响应 512 KiB。两端校验目录预览结构，不能以该标记传递 diff 或任意正文。

### 大仓库目录预览

目录预览首次只查询所填地址的直接文件和文件夹，展开文件夹时才加载该层。服务端使用 `svn list --xml --depth immediates`，每次携带首次浏览固定的数字 SVN 修订；后续新提交不会改变这棵浏览树或提交检出的版本。文件、目录均可勾选，选择父目录会覆盖尚未展开的子项。折叠不清空已加载内容和选择，单个子目录失败可局部重试；修改地址、认证配置、版本或重新浏览会重置旧浏览树。

`code_svn_response_too_large` 表示 SVN 输出超过容量上限，并不等同于认证失败。旧实现为显示目录递归列出整个分支，大工程可能超过 8 MiB XML 上限；按层查询避免了这一需求。单层预览仍有容量限制，不静默截断，也不自动放大缓冲。如果单层仍超限，可以将 SVN 地址缩小到所需子目录后重试。完整检出的清单、磁盘与执行时间检查仍独立生效；按层预览不代表任意规模工程都可一次检出。

本次修复无需数据库迁移、Runtime/Agent 重新发布或模型调用。在目标机器更新到本次代码后，先构建，等待现有 SVN 检出/更新操作结束，再更新这三个服务：

```sh
docker compose build api-server knowledge-sync admin-web
docker compose up -d --no-deps api-server knowledge-sync admin-web
```

刷新浏览器并重新点击「浏览目录」，验证根目录、两层子目录、文件选择和固定 SVN 修订。三个服务需一起更新，否则前端子目录请求可能找不到新接口，或仍从旧执行器拿到递归清单。以上命令适用于 Windows CMD/PowerShell 与 macOS/Linux Shell；真实 Windows 仓库仍待现场验收，见 [验收欠账](../acceptance-backlog.md)。

### 检出执行失败分类

旧错误 `code_svn_unavailable` 同时包含命令超时、命令启动失败和本地读写异常，不能据此判断服务器离线、账号错误或证书问题。历史记录无法还原被丢弃的分类，不修改原失败结果；新实现用固定错误码区分原因，不保存原始命令、密码、路径或标准错误文本。

| 错误码 | 含义与排查方向 |
| --- | --- |
| `CODE_SVN_INFO_TIMEOUT` | 仓库或工作副本信息检查超时 |
| `CODE_SVN_LIST_TIMEOUT` | 文件清单读取超时，检查所选范围与仓库响应 |
| `CODE_SVN_PROPGET_TIMEOUT` | 外部引用检查超时；仅检查选中的目录及其后代 |
| `CODE_SVN_CHECKOUT_TIMEOUT` | 初始工作副本创建超时 |
| `CODE_SVN_UPDATE_TIMEOUT` | 稀疏检出的文件下载、目录展开或版本更新超时 |
| `CODE_SVN_STATUS_TIMEOUT` | 工作副本状态核验超时，检查挂载磁盘性能 |
| `CODE_SVN_EXECUTABLE_NOT_FOUND` / `CODE_SVN_EXECUTION_DENIED` | 容器缺少 SVN 可执行程序或没有执行权限 |
| `CODE_SVN_START_FAILED` / `CODE_SVN_LOCAL_IO_FAILED` | 容器无法启动进程或执行期间发生本地 I/O 异常 |

普通 SVN 信息与历史查询、按层目录浏览保持单命令 60 秒限制。递归文件清单、外部引用查询和工作副本整体 status/info 检查使用单命令最多 300 秒；工作副本创建与下载命令最多 1800 秒，仍受整个管理操作原有 1800 秒截止及取消检查约束，不能因新命令开始而重置总预算。问答来源操作继续使用其原有截止。所有字节、文件数与磁盘容量限制保持不变；超时后先终止并等待 SVN 进程退出，不自动重试写操作。旧错误码需要结合耗时判断，或更新代码后发起新操作取得具体分类。

此前约一分钟失败与旧批量命令 60 秒时限吻合，但历史错误无法证明具体是哪条命令。修复后的外部引用检查只递归查询选中的目录，所选文件和必要祖先不触发未选子树扫描；检出及后续固定版本更新保持一致。所选范围包含外部引用仍拒绝，所有写命令继续忽略自动外部检出。单个选中目录仍可能超过 300 秒或容量上限，此时需缩小选择范围并按具体错误排查。

`A` 全选与 `B/d`、`B/e` 单独选择可以同时使用，无需选中 `B`；系统会创建必要父目录。2026-11-11 已在隔离合成 SVN 仓库分别验证 d/e 为文件与目录，确认 A 全部存在、B 只包含 d/e，未选择的 f 不检出。这不证明 Windows 现场连接、性能或磁盘状态正常。

若前一节的按层浏览已部署，本次预检范围、预算与错误分类修复只需构建并更新 `knowledge-sync` 与 `admin-web`，无需迁移或 Runtime 发布；等待现有 SVN 写操作结束后更新。现场仍须以新操作结果验证是否恢复，不采集原始标准错误或凭据。

已有本地 SVN 升级 CA 信任时，无需重新生成证书或导入仓库：把状态目录下对应连接的公开 `server.crt` 复制到 `client/trusted-ca/`（例如 `local-svn.crt`），再更新 knowledge-sync 镜像。页面填写容器可访问的内部 HTTPS 地址并选择匹配的认证方式。地址不会自动替换，证书链、主机名和有效期仍由 SVN 校验。

## 环境隔离

环境标识进入代码分析、共享答案身份和私有问答记录。同库、同来源、同 SVN 版本与同问题在两个环境分别保存，PG 先按环境筛选，全文读取及较高版本线索也必须匹配；向量候选再次通过 PG 核对，不需要每环境创建数据库、集合或代码检出。旧无环境记录保留为空但禁止复用，不能回填默认环境；新记录数据库约束拒绝空环境和改变环境身份。当前 head 已包含该能力；升级见上文“升级到当前 head”，未完成真实验收见 [验收欠账](../acceptance-backlog.md)。

### 长时间分析与保存排查

Runtime 在知识 MCP 会话空闲期间每 30 秒发送受控 ping，复用原 Principal 续期；此操作不读取业务资料、不计模型工具调用，任务结束即停止。源码分析使用原 Job 执行期限，不再继承已完成搜索的单请求截止。身份撤销、租约失效或原任务截止仍拒绝操作。

知识工具失败时间线保留固定错误码和无值字段提示；保存成功才产生正式答案与增量索引任务。问答记录本身不直接索引，partial/conflicted 也不进入确定规则集合。索引各计数全为零时先检查 knowledge_save_code_answer 是否成功及其 support_status，不应直接重建向量集合。旧失败任务不自动补写答案，需用新任务重新核验。

`Grep · DENIED / CODE_SOURCE_SEARCH_INVALID` 表示搜索参数未通过校验，不等同于向量写入失败。旧 Runtime 在模型回执中保留具体字段提示，但工具事件归一化时只保留错误码，导致页面只显示通用说明。字段提示修复让新事件保留固定白名单字段对应的说明，例如 `output_mode` 不支持 `count`、`multiline` 不支持 `true`、`glob` 格式或正则语法错误；不记录实际模式、路径或任意异常值。更新两个 Runtime 后以新 Job 验证，旧记录不能据通用错误码还原具体坏参数。这项修复不放宽搜索约束，不更改模型提示版本或答案索引准入。

排查“问完但向量数量不变”时，先定位同 Job 的保存结果：未调用或保存失败不会创建索引任务；成功保存 partial/conflicted 只留分析记录；直接复用已有答案不新增向量；新建 supported 修订才应继续核对对应索引任务及其集合。页面“已完成 1、等待 0、处理中 0、失败 0”只说明当前索引任务计数，无法单独判断这次问答是否保存。分块/Embedding profile 标识也不能证明本次保存成功。

源码问答的保存修复由 Runtime 在当前 invocation 内保留成功检索的规范 query，并在源码准入后绑定 analysis；save 的 question 使用该绑定，服务端继续核对 hash。已取得读取授权但未成功保存的分析，在剩余时间、工具次数与模型轮次允许时，由 Stop hook 追加一次保存纠正；不延长原预算。补救仍失败时保留业务回答，取消任务仍按取消处理。

新回答收尾会在 `knowledge.code_analysis.report_json.knowledge_save` 记录独立结果：`saved`、`saved_partial`、`saved_conflicted`、`failed`、`not_attempted`、`not_ready` 或 `unconfirmed`，以及有界 `attempts`、`attempts_truncated` 和固定安全 `error_code`。`cancelled` 表示分析生命周期收尾，不能据此判断是否调用过保存；页面“已完成/等待/处理中/失败”仍是索引任务计数。`saved_partial/saved_conflicted` 不生成确定答案向量；一次答案也可能分成多个 chunk，问题数与 point 数不保证相等。

`attempt_scope=save_service` 表示 attempts 只计保存服务实际收到且按 analysis_id 关联的调用；本地 SDK 参数拒绝仍在 Runtime 审计查看，不能把它计为已提交。`not_attempted` 表示未提交到保存服务；旧请求缺少分析关联时用 `unconfirmed` 并保留 `unlinked_invocation_attempts`，不通过时间范围猜测。工具事件晚于分析收尾落库也不会漏计已关联的失败。

本次无需数据库迁移或重建 Qdrant。需协调更新 API/agent-worker（标准结果记录代码的部署消费者）、knowledge-mcp（保存调用关联摘要）和两个 Python Runtime；如更新发布绑定的 Skill，应重新发布并使用新 Job。旧失败任务不可直接把聊天文本标记为 supported，应在原环境与指定 SVN 版本重新检索、取得读取占用、核验证据并保存，再核对索引任务及知识检索结果。部署与真实模型验收不能由本地合成测试代替。

当前模板为 `agent-system-prompt-v28`。Worker 请求与 Runtime 观察必须一起更新。只重启旧镜像不会带入修复。旧 Job 的冻结请求不改写，使用新 Job 验收。版本核对见 [runtime-prompt-version-drift](../runbooks/runtime-prompt-version-drift.md)。


### 大工程检出与失败目录复用

下载命令使用静默输出并持续排空进度，不累计缓存；stderr 仅提取最多 8 个数字 SVN 错误号，正常命令不因警告总量超过旧 64 KiB 失败。递归 list/propget/status/info 使用流式 XML，已处理节点及时释放，8 MiB 不再是整份检出校验的上限。新的独立保护包括：单命令元数据 256 MiB、未完成记录窗口 256 KiB、XML 深度 32、最多 100000 条记录；工程最多 20 GiB，预检空间为文件总量的 3 倍加 512 MiB。目录浏览仍按层且独立限额，不能把“命令输出大小”与源码文件体积混为一谈。

任务展示连接、预检、下载、状态校验、版本与目录完整性校验、完整文件清单比对、登记阶段。失败记录只保存安全阶段/命令、输出类型、已处理字节/限制（存在时）、退出码和数字 SVN 错误号，不保存原始命令或输出。新版失败目录不会自动删除；复核中断后的 sparse 工作副本时，即使版本相同且 status 正常，缺项或非 infinity 深度也不能进入可分析状态。

如果 `_data` 已有约 1.7 GiB：先升级服务，在原知识库找到原失败任务并点击“重新校验已有目录”。后台重新核对同一版本的远端清单和本地文件，成功后从“已完成的检出目录”选择并保存绑定。不完整、修改、损坏或锁定仍显示具体失败，保持目录，不自动执行 cleanup/revert/update。源码卷及原 PostgreSQL 记录必须保留，不能先删除目录。Mac Docker 合成 16000 文件验收通过不代表 Windows 现场工作副本已核实；现场需实际执行此重新校验。

### 定位与保存复测

在隔离样本分别模拟显式目标拼错与受管内容改变。前者须能纠错、必要重读、补齐覆盖并用新证据保存。后者检查同次执行 usage.source_termination 的 reason、phase、local_denials、local_save_denials 和 last_denial_ms。最后一项是终止到最近本地拒绝的间隔，无拒绝时为空。终止后停止新增读取、重申请和保存，不引导继续重试。已批准的事实可交付，未知项必须保留。普通排空、已成功的合法重放和可修正的覆盖缺口独立验证。

用 knowledge_save.attempts 核对服务端尝试。仅有一次分析且具备可信终止审计时，local_termination.save_denials 单列本地拦截。多分析只看执行级数字，无回执不能推断成功。还要分别核对保存状态、引用、向量就绪与投递。未核实、部分或冲突不能升格为确定知识。

### 同次执行检索和重排

在 usage.knowledge_timings 中按工具和已有 mcp_call_id 对齐服务端检索阶段。code_search 的 first、repeat、changed_query 按授权资源、索引代次、环境、指定版本、模式和返回数区分。changed_query 只代表规范问题不同，是否属必要同义补搜仍需复核。higher 为独立的较高版本线索。returned 和 new_candidates 按文档与修订计数。full_reads 和 cited 分别记录核验的同版完整读取和最终引用。同一引用多次读取时归到最后一次完整读取。缺少计时或无法关联时保留未知，不以零替代。

出现可能适用的候选先核对完整条件。证据充分时直接引用，源码缺口沿合法 exact 检索申请核验。有实际术语或条件缺口时保留一次保真补搜，保留对象、条件与否定。相同请求仍走正常授权、派发和复核，不能复用上次回执替代本次权限校验。

分别核对 dispatch_wait_ms、remote_ms、elapsed_ms 和重排服务的 queue_ms、compute_ms。不得将嵌套或重叠阶段直接求和。固定模型的隔离对照见 [本轮证据](../../openspec/changes/recover-source-navigation-and-reduce-query-latency/evidence.md)。测试覆盖完整重复批次、单批内相同输入、混合长度、等长、无重复与长尾。逐行合并会改变 FP32 排序，生产实现仅复用完整输入和对应位置均相同的批次。无跨请求缓存，不降低精度或候选上限。
