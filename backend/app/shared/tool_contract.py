from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


MAX_TOOL_CONTRACT_ITEMS = 128
MAX_TOOL_SCHEMA_BYTES = 65_536
# Worker requests and Runtime observations must advance together.
PROMPT_TEMPLATE_VERSION = "agent-system-prompt-v27"


class ToolContractValueError(ValueError):
    pass


def canonical_json(value: object) -> str:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ToolContractValueError("Tool contract value is not canonical JSON") from exc
    return encoded


def canonical_json_sha256(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def normalize_input_schema(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ToolContractValueError("Tool input schema must be an object")
    encoded = canonical_json(value)
    if len(encoded.encode("utf-8")) > MAX_TOOL_SCHEMA_BYTES:
        raise ToolContractValueError("Tool input schema exceeds its byte boundary")
    normalized = json.loads(encoded)
    if not isinstance(normalized, dict):
        raise ToolContractValueError("Tool input schema must be an object")
    return normalized


def tool_schema_hash(value: object) -> str:
    return canonical_json_sha256(normalize_input_schema(value))


def cli_input_schema(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """CLI 会跳过顶层组合条件。仅改写工具清单，冻结哈希和调用校验仍使用原合同。"""
    if name == "knowledge_list_bases":
        result = schema.copy()
        (condition,) = result.pop("allOf")
        return {**result, **condition}
    if name == "knowledge_search":
        result = schema.copy()
        first, second = result.pop("oneOf")
        return {**result, "if": first, "then": {"not": second}, "else": second}
    if name == "dingtalk_update_calendar_event":
        # 只有 event_id 必填，其余每个允许的字段都是可更新项。
        result = schema.copy()
        del result["anyOf"]
        result["minProperties"] = 2
        return result
    return schema
