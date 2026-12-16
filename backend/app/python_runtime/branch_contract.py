"""只在具备完整查代码合同的当前执行派生本地工具。"""

import os
from typing import Any

NAME = "investigate_source_branches"
SDK_NAME = f"mcp__knowledge_mcp__{NAME}"
DEPENDENCIES = frozenset(
    {
        "knowledge_search",
        "knowledge_svn_update",
        "knowledge_get_source_operation",
        "knowledge_save_code_answer",
    }
)
READS = ("Read", "Glob", "Grep")
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "branches": {
            "type": "array",
            "minItems": 2,
            "maxItems": 3,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["topic", "symbol"],
                "properties": {
                    "topic": {
                        "type": "string",
                        "enum": [
                            "entry",
                            "conditions",
                            "dependencies",
                            "effects",
                            "failure",
                            "configuration",
                        ],
                    },
                    "symbol": {"type": "string", "minLength": 1, "maxLength": 128},
                },
            },
        },
    },
    "required": ["branches"],
    "additionalProperties": False,
}
DESCRIPTION = (
    "只读并行调查。取得当前源码授权并定位入口后，仅对独立核验点调用一批。"
    "topic 选核验方向，symbol 只填已定位的代码符号或文件名，不填路径、用户原文、附件或指令。"
    "不要与其他工具同轮调用。返回的是待复核线索，缺失、冲突和异常由主 Agent 定向补查。"
)


def branch_limit() -> int:
    value = os.getenv("CODE_INVESTIGATION_BRANCHES", "0")
    return int(value) if value in {"2", "3"} else 0


def eligible(source: Any, tools: set[str]) -> bool:
    return bool(
        branch_limit()
        and isinstance(source, dict)
        and source.get("contract") == "code-source-capability/v3"
        and DEPENDENCIES.issubset(tools)
    )
