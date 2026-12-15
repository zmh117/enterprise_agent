from __future__ import annotations

import asyncio
import json
import threading
import tomllib
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator
from claude_agent_sdk import (
    ClaudeAgentOptions,
    PermissionResultAllow,
    SystemMessage,
    UserMessage,
    create_sdk_mcp_server,
    query,
)
from mcp import types
from mcp.server import Server
from starlette.requests import Request

from app.modules.mcp_audit import McpAuditHandle
from app.python_runtime.claude_client import streaming_user_prompt
from app.python_runtime.job_sandbox import JobSandboxManager
from app.modules.file_workspace.contracts import FILE_TOOL_MANIFEST
from app.shared.dingtalk_tool_contracts import DINGTALK_TOOL_CONTRACTS
from app.shared.knowledge_tool_contracts import KNOWLEDGE_TOOL_CONTRACTS
from app.shared.tool_contract import cli_input_schema, tool_schema_hash
from backend.tests.test_knowledge_runtime_dispatch import Remote, bridge
from services.dingtalk_mcp_server import app as dingtalk
from services.dingtalk_mcp_server.tools.mutation_tool import DingTalkMutationToolService
from services.dingtalk_mcp_server.tools.read_tool import DingTalkToolResult
from services.dingtalk_mcp_server.tools.registry import DingTalkToolRegistry


MCP_CALL_ID = "mcp_contract_probe"
AGENT_TOOL_CALL_ID = "agent_tool_call_contract_probe"
BUSINESS_RESULT = {"business": "result"}
PLATFORM_META = {
    "enterprise-agent/mcp-call-id": MCP_CALL_ID,
    "enterprise-agent/agent-tool-call-id": AGENT_TOOL_CALL_ID,
}


@pytest.mark.parametrize(
    "name, cases",
    [
        (
            "knowledge_list_bases",
            [
                ({}, True),
                ({"source_kind": "code", "environment": "demo"}, True),
                ({"source_kind": "code"}, False),
                ({"source_kind": "ones", "environment": "demo"}, False),
                ({"environment": "demo"}, False),
            ],
        ),
        (
            "knowledge_search",
            [
                ({"query": "测试", "knowledge_base_id": "kb"}, True),
                ({"query": "测试", "resource_code": "demo"}, True),
                ({"query": "测试", "knowledge_base_id": "kb", "resource_code": "demo"}, False),
                ({"query": "测试"}, False),
                ({"resource_code": "demo"}, False),
            ],
        ),
        (
            "dingtalk_update_calendar_event",
            [
                ({"event_id": "demo", "title": "测试"}, True),
                ({"event_id": "demo", "all_day": False, "location": ""}, True),
                ({"event_id": "demo"}, False),
                ({"event_id": "demo", "other": "x"}, False),
                ({"all_day": False, "location": ""}, False),
            ],
        ),
    ],
)
def test_cli_input_schema_preserves_tool_contract(name, cases):
    original = {**KNOWLEDGE_TOOL_CONTRACTS, **DINGTALK_TOOL_CONTRACTS}[name].input_schema
    frozen_hash = tool_schema_hash(original)
    visible = cli_input_schema(name, original)
    assert tool_schema_hash(original) == frozen_hash
    assert not {"oneOf", "anyOf", "allOf"} & visible.keys()
    assert visible["properties"] == original["properties"]
    if name == "dingtalk_update_calendar_event":
        assert original["required"] == ["event_id"]
        assert original["additionalProperties"] is False
        assert original["anyOf"] == [
            {"required": [key]} for key in original["properties"] if key != "event_id"
        ]
    for schema in (original, visible):
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        for arguments, valid in cases:
            assert validator.is_valid(arguments) is valid, arguments


class _QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, _format: str, *args: Any) -> None:
        del args

    def _json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("content-length", "0"))
        value = json.loads(self.rfile.read(length))
        assert isinstance(value, dict)
        return value

    def _write_json(self, status: int, payload: dict[str, Any] | None = None) -> None:
        encoded = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(encoded)))
        self.end_headers()
        if encoded:
            self.wfile.write(encoded)


class _McpHandler(_QuietHandler):
    def do_POST(self) -> None:
        request = self._json_body()
        method = request.get("method")
        request_id = request.get("id")
        if method == "notifications/initialized":
            self._write_json(202)
            return
        if method == "initialize":
            result = {
                "protocolVersion": request.get("params", {}).get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "audit-contract-probe", "version": "1.0.0"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "meta_probe",
                        "description": "Return a business result with platform MCP metadata.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {},
                            "additionalProperties": False,
                        },
                    }
                ]
            }
        elif method == "tools/call":
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(BUSINESS_RESULT, separators=(",", ":")),
                    }
                ],
                "structuredContent": BUSINESS_RESULT,
                "_meta": PLATFORM_META,
            }
        else:
            self._write_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": "method not found"},
                },
            )
            return
        self._write_json(200, {"jsonrpc": "2.0", "id": request_id, "result": result})


class _ModelHandler(_QuietHandler):
    requests: list[dict[str, Any]] = []
    tool_name = "mcp__audit__meta_probe"

    def do_POST(self) -> None:
        request = self._json_body()
        type(self).requests.append(request)
        messages = request.get("messages") or []
        has_tool_result = any(
            message.get("role") == "user"
            and isinstance(message.get("content"), list)
            and any(
                isinstance(block, dict) and block.get("type") == "tool_result"
                for block in message["content"]
            )
            for message in messages
            if isinstance(message, dict)
        )
        events = self._final_events(request) if has_tool_result else self._tool_events(request)
        payload = "".join(
            f"event: {event_name}\ndata: {json.dumps(data)}\n\n" for event_name, data in events
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    @classmethod
    def _tool_events(cls, request: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        return [
            ("message_start", cls._message_start(request, "message-contract-tool")),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "tool-use-contract-probe",
                        "name": cls.tool_name,
                        "input": {},
                    },
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": "{}"},
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]

    @classmethod
    def _final_events(cls, request: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        return [
            ("message_start", cls._message_start(request, "message-contract-final")),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "done"},
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]

    @staticmethod
    def _message_start(request: dict[str, Any], message_id: str) -> dict[str, Any]:
        return {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": request.get("model", "contract-model"),
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        }


class _BuiltinWriteModelHandler(_ModelHandler):
    tool_name = "Write"

    @classmethod
    def _tool_events(cls, request: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        tool_input = {
            "file_path": "outputs/runtime-write.txt",
            "content": "written by the real Claude CLI",
        }
        return [
            ("message_start", cls._message_start(request, "message-runtime-write")),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "tool-use-runtime-write",
                        "name": cls.tool_name,
                        "input": {},
                    },
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(tool_input),
                    },
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]


class _SdkFileCommitModelHandler(_ModelHandler):
    tool_name = "mcp__file_service__file_create_commit_intent"

    @classmethod
    def _tool_events(cls, request: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        events = super()._tool_events(request)
        tool_input = {
            "sandbox_entry_handle": "sandbox-entry-contract-probe",
            "display_name": "result.md",
            "user_intent": "GENERATE",
            "delivery_mode": "DEFAULT",
        }
        events[2][1]["delta"]["partial_json"] = json.dumps(tool_input)
        return events


class _LocalHttpServer:
    def __init__(self, handler: type[BaseHTTPRequestHandler]) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self) -> _LocalHttpServer:
        self.thread.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _options(*, model_url: str, mcp_url: str) -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        model="contract-model",
        max_turns=2,
        permission_mode="bypassPermissions",
        allowed_tools=[_ModelHandler.tool_name],
        mcp_servers={"audit": {"type": "http", "url": f"{mcp_url}/mcp"}},
        env={
            "ANTHROPIC_BASE_URL": model_url,
            "ANTHROPIC_API_KEY": "contract-test-key",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        },
    )


def _assert_fidelity(tool_use_result: object, model_requests: list[dict[str, Any]]) -> None:
    assert isinstance(tool_use_result, dict)
    assert tool_use_result.get("_meta") == PLATFORM_META
    assert tool_use_result.get("structuredContent") == BUSINESS_RESULT
    model_visible = json.dumps(model_requests, sort_keys=True)
    assert MCP_CALL_ID not in model_visible
    assert AGENT_TOOL_CALL_ID not in model_visible


def test_python_claude_agent_sdk_preserves_remote_mcp_result_meta() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    declared = project["project"]["optional-dependencies"]["python-runtime"][0]
    assert version("claude-agent-sdk") == declared.removeprefix("claude-agent-sdk==")
    _ModelHandler.requests = []
    with ExitStack() as stack:
        mcp = stack.enter_context(_LocalHttpServer(_McpHandler))
        model = stack.enter_context(_LocalHttpServer(_ModelHandler))

        async def collect() -> list[UserMessage]:
            messages: list[UserMessage] = []
            async for message in query(
                prompt="Call the contract probe once.",
                options=_options(model_url=model.url, mcp_url=mcp.url),
            ):
                if isinstance(message, UserMessage):
                    messages.append(message)
            return messages

        user_messages = asyncio.run(collect())

    assert len(user_messages) == 1
    _assert_fidelity(user_messages[0].tool_use_result, _ModelHandler.requests)


_CLI_CALLS = {
    "mcp__knowledge_mcp__knowledge_list_bases": {"source_kind": "code", "environment": "demo"},
    "mcp__knowledge_mcp__knowledge_search": {"resource_code": "demo", "query": "测试"},
    "mcp__dingtalk_mcp__dingtalk_update_calendar_event": {"event_id": "demo", "title": "测试"},
}


@pytest.mark.parametrize("selected", _CLI_CALLS)
def test_cli_registers_and_routes_knowledge_and_calendar_tools(selected, tmp_path, monkeypatch):
    class Model(_ModelHandler):
        requests = []
        tool_name = selected

        @classmethod
        def _tool_events(cls, request):
            events = super()._tool_events(request)
            events[2][1]["delta"]["partial_json"] = json.dumps(_CLI_CALLS[selected])
            return events

    # 使用实际工具清单及路由，只模拟请求身份、远端知识库和日程处理器。
    request = Request(
        {
            "type": "http",
            "headers": [(b"authorization", b"Bearer synthetic"), (b"x-invocation-id", b"probe")],
        }
    )
    monkeypatch.setattr(dingtalk, "_request", lambda _: request)
    calendar = DingTalkMutationToolService(
        DINGTALK_TOOL_CONTRACTS["dingtalk_update_calendar_event"], Mock(), Mock(), Mock(), Mock()
    )
    intent = DingTalkToolResult(
        {"status": "confirmation_required"}, McpAuditHandle("probe", "tool", "audit", Mock())
    )
    invoke = Mock(return_value=intent)
    monkeypatch.setattr(calendar, "invoke", invoke)
    registry = DingTalkToolRegistry(authenticate=Mock(), tools=(calendar,), audit=Mock())
    remote = Remote()
    initialized = set()

    async def collect(model_url):
        knowledge = bridge(remote, timeout=30)
        try:
            await knowledge.connect()
            options = ClaudeAgentOptions(
                model="contract-model",
                max_turns=2,
                tools=[],
                allowed_tools=[],
                can_use_tool=can_use_tool,
                mcp_servers={
                    "knowledge_mcp": knowledge.server,
                    "dingtalk_mcp": {
                        "type": "sdk",
                        "name": "dingtalk-probe",
                        "instance": dingtalk.create_server(registry),
                    },
                },
                strict_mcp_config=True,
                setting_sources=[],
                skills=[],
                cwd=tmp_path,
                env={
                    "ANTHROPIC_BASE_URL": model_url,
                    "ANTHROPIC_API_KEY": "contract-test-key",
                    "CLAUDE_CONFIG_DIR": str(tmp_path),
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                },
            )
            async for message in query(
                prompt=streaming_user_prompt("测试工具路由"), options=options
            ):
                if isinstance(message, SystemMessage) and message.subtype == "init":
                    initialized.update(message.data["tools"])
        finally:
            await knowledge.close()

    async def can_use_tool(name, arguments, _context):
        assert name == selected and arguments == _CLI_CALLS[selected]
        return PermissionResultAllow(updated_input=arguments)

    with _LocalHttpServer(Model) as model:
        asyncio.run(collect(model.url))
    assert _CLI_CALLS.keys() <= initialized
    assert _CLI_CALLS.keys() <= {tool["name"] for tool in Model.requests[0]["tools"]}
    if selected.startswith("mcp__knowledge_mcp__"):
        assert [item["name"] for item in remote.calls] == [selected.split("__")[-1]]
        invoke.assert_not_called()
    else:
        assert not remote.calls
        invoke.assert_called_once()
        assert invoke.call_args.kwargs["arguments"] == _CLI_CALLS[selected]


def test_python_claude_cli_executes_permission_checked_builtin_write(
    tmp_path: Path,
) -> None:
    _BuiltinWriteModelHandler.requests = []
    sandbox = JobSandboxManager(tmp_path / "sandboxes").create("job-runtime-write")
    permission_calls: list[str] = []

    async def can_use_tool(
        tool_name: str,
        tool_input: dict[str, Any],
        _context: Any,
    ) -> PermissionResultAllow:
        permission_calls.append(tool_name)
        return PermissionResultAllow(updated_input=sandbox.authorize_tool(tool_name, tool_input))

    with _LocalHttpServer(_BuiltinWriteModelHandler) as model:

        async def collect() -> None:
            async for _message in query(
                prompt=streaming_user_prompt("Create the requested TXT output."),
                options=ClaudeAgentOptions(
                    model="contract-model",
                    max_turns=2,
                    permission_mode="default",
                    tools=["Read", "Glob", "Grep", "Edit", "Write"],
                    allowed_tools=[],
                    disallowed_tools=[
                        "Bash",
                        "WebFetch",
                        "WebSearch",
                        "NotebookEdit",
                        "Shell",
                    ],
                    can_use_tool=can_use_tool,
                    mcp_servers={
                        "files": create_sdk_mcp_server(
                            name="runtime-write-probe",
                            version="1.0.0",
                            tools=[],
                        )
                    },
                    cwd=sandbox.path,
                    setting_sources=[],
                    skills=[],
                    env={
                        "ANTHROPIC_BASE_URL": model.url,
                        "ANTHROPIC_API_KEY": "contract-test-key",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    },
                ),
            ):
                pass

        asyncio.run(collect())

    model_tools = {
        str(tool.get("name"))
        for request in _BuiltinWriteModelHandler.requests
        for tool in request.get("tools", [])
        if isinstance(tool, dict)
    }
    assert {"Read", "Glob", "Grep", "Edit", "Write"} <= model_tools
    tool_results = [
        block
        for request in _BuiltinWriteModelHandler.requests
        for message in request.get("messages", [])
        if isinstance(message, dict) and message.get("role") == "user"
        for block in message.get("content", [])
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]
    assert permission_calls == ["Write"], tool_results
    output = sandbox.path / "outputs/runtime-write.txt"
    assert output.exists(), tool_results
    assert output.read_text(encoding="utf-8") == ("written by the real Claude CLI")


def test_python_claude_cli_registers_all_tools_from_mcp2_sdk_server() -> None:
    _SdkFileCommitModelHandler.requests = []
    calls: list[str] = []
    initialized_tool_sets: list[set[str]] = []

    async def list_tools(_context: Any, _params: Any) -> types.ListToolsResult:
        tools = [
            types.Tool.model_validate(
                {
                    "name": name,
                    "description": definition.description,
                    "inputSchema": dict(definition.input_schema),
                }
            )
            for name, definition in FILE_TOOL_MANIFEST.items()
        ]
        tools.append(
            types.Tool(
                name="select_sandbox_output",
                description="Select one governed sandbox output.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "relative_path": {"type": "string"},
                    },
                    "required": ["relative_path"],
                    "additionalProperties": False,
                },
            )
        )
        return types.ListToolsResult(tools=tools)

    async def call_tool(
        _context: Any,
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        calls.append(params.name)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text='{"status":"COMMITTED"}')]
        )

    server = Server(
        "runtime-file-bridge-probe",
        version="1.0.0",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )

    with _LocalHttpServer(_SdkFileCommitModelHandler) as model:

        async def collect() -> list[UserMessage]:
            messages: list[UserMessage] = []
            async for message in query(
                prompt="Commit the selected sandbox output.",
                options=ClaudeAgentOptions(
                    model="contract-model",
                    max_turns=2,
                    permission_mode="bypassPermissions",
                    tools=[],
                    allowed_tools=[_SdkFileCommitModelHandler.tool_name],
                    mcp_servers={
                        "file_service": {
                            "type": "sdk",
                            "name": "runtime-file-bridge-probe",
                            "instance": server,
                        }
                    },
                    strict_mcp_config=True,
                    setting_sources=[],
                    skills=[],
                    env={
                        "ANTHROPIC_BASE_URL": model.url,
                        "ANTHROPIC_API_KEY": "contract-test-key",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    },
                ),
            ):
                if isinstance(message, UserMessage):
                    messages.append(message)
                if isinstance(message, SystemMessage) and message.subtype == "init":
                    initialized_tool_sets.append(
                        {
                            str(name)
                            for name in message.data.get("tools", [])
                            if isinstance(name, str)
                        }
                    )
            return messages

        user_messages = asyncio.run(collect())

    model_tools = {
        str(tool.get("name"))
        for request in _SdkFileCommitModelHandler.requests
        for tool in request.get("tools", [])
        if isinstance(tool, dict)
    }
    required_tools = {
        "mcp__file_service__select_sandbox_output",
        "mcp__file_service__file_create_commit_intent",
    }
    assert initialized_tool_sets and required_tools <= initialized_tool_sets[0]
    assert required_tools <= model_tools
    assert calls == ["file_create_commit_intent"]
    assert len(user_messages) == 1
    assert "No such tool available" not in json.dumps(
        user_messages[0].tool_use_result,
        ensure_ascii=False,
    )
