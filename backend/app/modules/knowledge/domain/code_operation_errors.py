"""Public machine codes for bounded source operations; never forward upstream exception text."""

CODE_OPERATION_MESSAGES = {
    "CODE_AUTHORIZATION_CHANGED": "当前权限已变化，不能继续读取或保存源码结论",
    "SVN_REVISION_REQUIRED": "请在问题中明确提供 SVN 数字版本，例如 SVN r100",
    "CODE_ENVIRONMENT_REQUIRED": "请在问题中明确指定一个环境，例如 环境：prod；不能省略或同时指定多个环境",
    "CODE_ENVIRONMENT_UNAVAILABLE": "环境未启用或不在当前已发布代码知识库的关联范围内",
    "CODE_ENVIRONMENT_MISMATCH": "工具环境与用户明确指定的环境不一致，请使用用户指定的环境",
    "CODE_CHECKOUT_DIRECTORY_PRESENT": "检出路径或删除暂存目录仍有内容，已保留目录和登记",
    "CODE_CHECKOUT_BOUND": "知识库的当前草稿或发布版本仍绑定此目录",
    "CODE_CHECKOUT_REMOVE_FAILED": "本地检出目录删除未完成，请检查存储卷后重试",
    "WORKSPACE_BUSY": "检出目录正被其他版本分析或更新占用，请稍后重试",
    "CODE_OPERATION_BUSY": "本任务的源码操作已达到并发上限",
    "CODE_OPERATION_EXPIRED": "源码操作已超过截止时间，请重新发起查询",
    "CODE_OPERATION_LEASE_LOST": "源码操作的执行权已失效，已停止执行，请核对服务与数据库状态",
    "CODE_OPERATION_HEARTBEAT_FAILED": "源码任务状态检查失败，已停止执行，请核对服务与数据库状态",
    "CODE_EXECUTOR_STOPPING": "源码执行器正在停止或重建，本次操作已中断",
    "CODE_EXECUTION_ENDED": "原任务已停止或超过执行期限",
    "CODE_READ_GRANT_EXPIRED": "源码读取占用已失效，不能继续读取或保存",
    "CODE_SUCCESSFUL_SEARCH_REQUIRED": "请先完成同一问题、同一 SVN 版本的知识检索",
    "CODE_SEARCH_CONTEXT_CHANGED": "检索版本、资源配置或授权已变化，请重新检索",
    "CODE_CONFIGURATION_CHANGED": "代码知识库配置已变化，请重新检索",
    "CODE_ANALYSIS_MISMATCH": "源码分析与当前任务、版本或授权不匹配",
    "CODE_ANALYSIS_ALREADY_ACTIVE": "本任务已有未结束的源码分析",
    "CODE_EXECUTION_MISMATCH": "源码操作与原 Runtime 执行实例不匹配",
    "CODE_CHECKOUT_UNAVAILABLE": "检出目录尚未就绪或已失效",
    "CODE_CHECKOUT_CHANGED": "检出目录版本或写占用已变化",
    "CODE_CHECKOUT_DISK_LIMIT": "检出所需容量超过限制或剩余磁盘空间不足",
    "CODE_SOURCE_UNAVAILABLE": "代码来源不可用，请检查知识库绑定",
    "CODE_HISTORY_CURSOR_INVALID": "提交记录游标已失效，请从第一页重新查询",
    "CODE_HISTORY_RESULT_CHANGED": "重新取得的提交记录或差异内容发生变化，请重新查询",
    "CODE_RESULT_EXPIRED": "临时结果已过期",
    "CODE_RESULT_UNAVAILABLE": "源码结果服务暂时不可用",
    "CODE_RESULT_DENIED": "源码操作结果不属于当前授权范围",
    "CODE_RESULT_BUFFER_FULL": "临时结果缓冲已满，请稍后重试",
    "CODE_OPERATION_MISMATCH": "源码操作不属于当前分析任务",
    "CODE_OPERATION_REPLAY_DENIED": "该源码操作不能重新执行",
    "CODE_HISTORY_RESPONSE_TOO_LARGE": "结果超过大小限制，请缩小路径或版本范围",
    "CODE_HISTORY_PATH_DENIED": "请求的文件路径不在当前授权范围内",
    "CODE_HISTORY_VERSION_DENIED": "请求版本超出当前分析范围",
    "CODE_ANSWER_NOT_IN_SEARCH": "只能读取本任务成功检索返回的答案",
    "CODE_ANSWER_UNAVAILABLE": "答案已更新、移除或尚未完成索引，请重新检索",
    "CODE_SAVE_GRANT_INVALID": "当前分析尚未安全结束读取，不能保存答案",
    "CODE_IDEMPOTENCY_CONFLICT": "请求标识已用于不同操作",
    "CODE_QUESTION_MISMATCH": "保存问题与本次检索问题不一致",
    "CODE_CRITICAL_DEPENDENCY_UNKNOWN": "关键依赖仍未核实，答案只能保存为未完整核验",
    "CODE_OUTCOME_COVERAGE_MISSING": (
        "保存前请补全 coverage.outcome_claims，逐项使用 required_outcomes 的原名和已核实的 claim_id。"
        "已有充分依据无需重读，未核实填 null 并按关键缺口处理。"
    ),
    "CODE_OUTCOME_COVERAGE_UNRESOLVED": "仍缺必查结果，不能提交确定答案。保留未知项，按 partial 或 conflicted 收尾。",
    "CODE_REQUIRED_OUTCOMES_INVALID": (
        "required_outcomes 必须是最多 100 项的不重复业务结果名称列表，每项 1 至 200 字，纯静态事实传 []"
    ),
    "CODE_OUTCOME_CLAIM_INVALID": (
        "coverage.outcome_claims 应为 1 至 100 个结果名称到本次 claim_id 的映射，"
        "名称须为 1 至 200 字，未核实的结果填 null，无关问题省略该映射"
    ),
}
