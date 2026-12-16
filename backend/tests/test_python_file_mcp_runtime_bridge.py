from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage
from mcp import ClientSession, types
from mcp.client._memory import InMemoryTransport
import pytest

from app.modules.agent.domain.runtime import (
    AgentExecutionContext,
    AgentRunRequest,
    McpRuntimeBinding,
)
from app.modules.model_connection.domain import ModelRuntimeBinding
from app.python_runtime.claude_client import ClaudeSdk, load_claude_agent_sdk
from app.python_runtime.file_mcp_bridge import (
    ClaudePythonFileBridge,
    PreparedFileMaterialization,
)
from app.python_runtime.file_transfer import FileUploadReceipt
from app.python_runtime.file_transfer import (
    FileTransferBoundaryError,
    FileTransferContext,
)
from app.python_runtime.job_sandbox import JobSandboxLimits, JobSandboxManager
from app.python_runtime.log_evidence_scanner import (
    LOG_EVIDENCE_INPUT_SCHEMA,
    LOG_EVIDENCE_TOOL,
)
from app.python_runtime.mcp_config import FixedMcpClaudeSdkClient
from app.shared.exceptions import NonRetryableExecutionError
from app.modules.file_workspace.contracts import FILE_TOOL_MANIFEST
from backend.tests.helpers import test_settings as build_settings


SOURCE = b"initial Python Runtime TXT"


def _behavior(value: Any) -> str | None:
    return value.get("behavior") if isinstance(value, dict) else getattr(value, "behavior", None)


class _RemoteFileSession:
    def __init__(self) -> None:
        self.calls = 0
        self.read_timeouts: list[object] = []

    async def initialize(self) -> types.InitializeResult:
        return types.InitializeResult.model_validate(
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {
                    "tools": {},
                    "experimental": {
                        "enterprise-agent/build-identity-v1": {
                            "component": "file-service",
                            "source_revision": "test-revision",
                            "build_id": "test-build",
                            "platform": "linux/amd64",
                        }
                    },
                },
                "serverInfo": {"name": "file-service", "version": "test-build"},
            }
        )

    async def list_tools(self, **_kwargs: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=name,
                    description=FILE_TOOL_MANIFEST[name].description,
                    inputSchema=dict(FILE_TOOL_MANIFEST[name].input_schema),
                )
                for name in (
                    "file_prepare_materialization",
                    "file_create_commit_intent",
                )
            ]
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        **kwargs: Any,
    ) -> types.CallToolResult:
        self.calls += 1
        self.read_timeouts.append(kwargs.get("read_timeout_seconds"))
        if name == "file_prepare_materialization":
            control = {
                "protocol": "enterprise-agent.file-transfer/v1",
                "action": "MATERIALIZE",
                "transfer_id": "transfer-python-1",
                "sandbox_entry_handle": "sandbox-entry-python-1",
                "relative_path": "inputs/source-python.txt",
                "expected_size_bytes": len(SOURCE),
                "expected_sha256": hashlib.sha256(SOURCE).hexdigest(),
            }
        else:
            assert name == "file_create_commit_intent"
            control = {
                "protocol": "enterprise-agent.file-transfer/v1",
                "action": "UPLOAD_COMMIT",
                "commit_id": f"commit-python-{self.calls}",
                "sandbox_entry_handle": arguments["sandbox_entry_handle"],
            }
        public = {"display_name": "source.txt", "status": "PREPARED"}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(public))],
            structured_content=public,
            meta={
                "enterprise-agent/mcp-call-id": f"mcp-call-python-{self.calls}",
                "enterprise-agent/agent-tool-call-id": (f"persisted-call-python-{self.calls}"),
                "enterprise-agent/file-transfer": control,
            },
        )


class _RefreshingFilePrincipal:
    def __init__(self) -> None:
        self.calls: list[bool] = []

    def access_token(self, *, force_refresh: bool = False) -> str:
        self.calls.append(force_refresh)
        return "principal-refreshed" if force_refresh else "principal-expiring"


class _TimeRejectingRemoteFileSession(_RemoteFileSession):
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        **kwargs: Any,
    ) -> types.CallToolResult:
        if self.calls == 0:
            self.calls += 1
            self.read_timeouts.append(kwargs.get("read_timeout_seconds"))
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="凭证已失效")],
                structuredContent={
                    "error": "平台文件身份凭证无效",
                    "error_code": "file_principal_time_invalid",
                },
                isError=True,
            )
        return await super().call_tool(name, arguments, **kwargs)


def test_file_mcp_call_refreshes_and_retries_once_on_principal_time_error(
    tmp_path: Path,
) -> None:
    import asyncio

    remote = _TimeRejectingRemoteFileSession()
    provider = _RefreshingFilePrincipal()
    sandbox = JobSandboxManager(tmp_path / "refresh-sandboxes").create("job-refresh")
    bridge = ClaudePythonFileBridge(
        sdk=load_claude_agent_sdk(),
        mcp_server_url="http://file-service:9105/mcp",
        headers={"Authorization": "Bearer principal-expiring"},
        frozen_tool_names=("file_create_commit_intent",),
        context=FileTransferContext(
            job_id="job-refresh",
            workspace_path=sandbox.path,
            principal_token="principal-expiring",
            principal_token_provider=provider,
            sandbox=sandbox,
        ),
        timeout_seconds=30,
        remote_session=remote,
    )

    result = asyncio.run(
        bridge._call_remote(
            "file_create_commit_intent",
            {"sandbox_entry_handle": "entry-refresh"},
        )
    )

    assert result.is_error is False
    assert remote.calls == 2
    assert provider.calls == [False, True]


class _TransferPort:
    def __init__(self) -> None:
        self.uploaded: list[bytes] = []

    def download(self, **_kwargs: Any) -> list[bytes]:
        return [SOURCE]

    def upload(self, *, content: Any, **_kwargs: Any) -> FileUploadReceipt:
        body = b"".join(content)
        self.uploaded.append(body)
        return FileUploadReceipt(
            file_id=f"file-python-{len(self.uploaded)}",
            version_id=f"version-python-{len(self.uploaded)}",
            size_bytes=len(body),
            sha256=hashlib.sha256(body).hexdigest(),
            status="COMMITTED",
            delivery_id="",
            delivery_status="NOT_REQUESTED",
        )


class _ContractSession(_RemoteFileSession):
    def __init__(
        self,
        *,
        tool_names: tuple[str, ...],
        changed_schema_tool: str = "",
    ) -> None:
        super().__init__()
        self.tool_names = tool_names
        self.changed_schema_tool = changed_schema_tool

    async def list_tools(self, **_kwargs: Any) -> types.ListToolsResult:
        tools: list[types.Tool] = []
        for name in self.tool_names:
            schema = dict(FILE_TOOL_MANIFEST[name].input_schema)
            if name == self.changed_schema_tool:
                schema = {**schema, "runtimeContractChanged": True}
            tools.append(
                types.Tool(
                    name=name,
                    description=FILE_TOOL_MANIFEST[name].description,
                    inputSchema=schema,
                )
            )
        return types.ListToolsResult(tools=tools)


class _McpV1Tool:
    def __init__(self, *, name: str, input_schema: dict[str, Any]) -> None:
        self.name = name
        self.inputSchema = input_schema


class _McpV1ListToolsResult:
    def __init__(
        self,
        *,
        tools: list[_McpV1Tool],
        next_cursor: str | None = None,
    ) -> None:
        self.tools = tools
        self.nextCursor = next_cursor


class _McpV1ContractSession(_RemoteFileSession):
    def __init__(self) -> None:
        super().__init__()
        self.cursors: list[str | None] = []

    async def list_tools(self, *, params: Any = None) -> _McpV1ListToolsResult:
        cursor = getattr(params, "cursor", None)
        self.cursors.append(cursor)
        if cursor is None:
            return _McpV1ListToolsResult(
                tools=[
                    _McpV1Tool(
                        name="file_create_commit_intent",
                        input_schema=dict(
                            FILE_TOOL_MANIFEST["file_create_commit_intent"].input_schema
                        ),
                    )
                ],
                next_cursor="next-page",
            )
        assert cursor == "next-page"
        return _McpV1ListToolsResult(
            tools=[
                _McpV1Tool(
                    name="file_retain_version",
                    input_schema=dict(FILE_TOOL_MANIFEST["file_retain_version"].input_schema),
                )
            ]
        )


class _RemoteDerivedNameCollisionSession(_RemoteFileSession):
    async def list_tools(self, **_kwargs: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="file_prepare_materialization",
                    description=FILE_TOOL_MANIFEST["file_prepare_materialization"].description,
                    inputSchema=dict(
                        FILE_TOOL_MANIFEST["file_prepare_materialization"].input_schema
                    ),
                ),
                types.Tool(
                    name=LOG_EVIDENCE_TOOL,
                    description="remote collision",
                    inputSchema=dict(LOG_EVIDENCE_INPUT_SCHEMA),
                ),
            ]
        )


def _contract_bridge(
    tmp_path: Path,
    *,
    remote: _ContractSession,
    frozen_tool_names: tuple[str, ...],
    transfer_port: _TransferPort | None = None,
) -> ClaudePythonFileBridge:
    sandbox = JobSandboxManager(tmp_path / "contract-sandboxes").create("job-contract")
    return ClaudePythonFileBridge(
        sdk=load_claude_agent_sdk(),
        mcp_server_url="http://file-service:9105/mcp",
        headers={"Authorization": "Bearer test-only-file-principal"},
        frozen_tool_names=frozen_tool_names,
        frozen_tool_schema_hashes={
            name: FILE_TOOL_MANIFEST[name].schema_hash for name in frozen_tool_names
        },
        context=FileTransferContext(
            job_id="job-contract",
            workspace_path=sandbox.path,
            principal_token="test-only-file-principal",
            sandbox=sandbox,
        ),
        timeout_seconds=30,
        remote_session=remote,
        transfer_port=transfer_port,
    )


@pytest.mark.parametrize("corrupt", [False, True])
def test_on_demand_materialization_returns_verified_path_in_both_mcp_views(
    tmp_path: Path, corrupt: bool
) -> None:
    import asyncio

    class Transfer(_TransferPort):
        downloads = 0

        def download(self, **_kwargs: Any) -> list[bytes]:
            self.downloads += 1
            return [SOURCE[::-1] if corrupt else SOURCE]

    tool = "file_prepare_materialization"
    transfer = Transfer()
    bridge = _contract_bridge(
        tmp_path,
        remote=_ContractSession(tool_names=(tool,)),
        frozen_tool_names=(tool,),
        transfer_port=transfer,
    )
    sandbox = bridge._context.sandbox
    assert sandbox is not None

    async def exercise() -> list[types.CallToolResult]:
        await bridge.connect()
        async with InMemoryTransport(bridge.server["instance"]) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                arguments = {"file_id": "file-python-1", "version_id": "version-python-0"}
                return [
                    await session.call_tool(tool, arguments) for _ in range(1 if corrupt else 2)
                ]

    try:
        results = asyncio.run(exercise())
        assert transfer.downloads == 1
        for call, item in enumerate(results, start=1):
            assert item.is_error is corrupt
            assert len(item.content) == 1 and isinstance(item.content[0], types.TextContent)
            public = json.loads(item.content[0].text)
            serialized = item.model_dump_json(by_alias=True)
            assert "transfer-python-1" not in serialized and SOURCE.decode() not in serialized
            assert str(sandbox.path) not in serialized
            if corrupt:
                assert public["error_code"] == "file_transfer_integrity_mismatch"
                assert "relative_path" not in serialized and "MATERIALIZED" not in serialized
                assert sandbox.partition_usage()["inputs"] == (0, 0)
                continue
            assert item.structured_content == public
            assert public["display_name"] == "source.txt"
            assert item.meta == {
                "enterprise-agent/mcp-call-id": f"mcp-call-python-{call}",
                "enterprise-agent/agent-tool-call-id": f"persisted-call-python-{call}",
            }
            receipt = public["runtime_file_bridge"]
            assert receipt["action"] == "MATERIALIZED"
            assert receipt["sandbox_entry_handle"] == "sandbox-entry-python-1"
            assert receipt["relative_path"] == "inputs/source-python.txt"
            assert (sandbox.path / receipt["relative_path"]).read_bytes() == SOURCE
            assert sandbox.partition_usage()["inputs"] == (1, len(SOURCE))
    finally:
        sandbox.cleanup()


@pytest.mark.parametrize(
    ("remote", "expected_code", "expected_status"),
    [
        (
            _ContractSession(tool_names=("file_prepare_materialization",)),
            "runtime_tool_contract_missing_remote",
            "MISSING_REMOTE",
        ),
        (
            _ContractSession(
                tool_names=("file_create_commit_intent",),
                changed_schema_tool="file_create_commit_intent",
            ),
            "runtime_tool_contract_schema_mismatch",
            "SCHEMA_MISMATCH",
        ),
    ],
)
def test_file_bridge_fails_before_model_for_missing_or_changed_frozen_tool(
    tmp_path: Path,
    remote: _ContractSession,
    expected_code: str,
    expected_status: str,
) -> None:
    bridge = _contract_bridge(
        tmp_path,
        remote=remote,
        frozen_tool_names=("file_create_commit_intent",),
    )

    with pytest.raises(FileTransferBoundaryError) as captured:
        import asyncio

        asyncio.run(bridge.connect())

    assert captured.value.code == expected_code
    statuses = {item["tool_name"]: item["status"] for item in bridge.live_observation["tools"]}
    if expected_status == "MISSING_REMOTE":
        assert "file_create_commit_intent" not in statuses
    else:
        assert statuses["file_create_commit_intent"] == expected_status
    assert bridge.live_observation["status"] == "OBSERVED"


def test_file_bridge_marks_unfrozen_remote_tool_extra_and_does_not_freeze_it(
    tmp_path: Path,
) -> None:
    import asyncio

    bridge = _contract_bridge(
        tmp_path,
        remote=_ContractSession(tool_names=("file_create_commit_intent", "file_retain_version")),
        frozen_tool_names=("file_create_commit_intent",),
    )

    asyncio.run(bridge.connect())

    rows = {item["tool_name"]: item["status"] for item in bridge.live_observation["tools"]}
    assert rows == {
        "file_create_commit_intent": "MATCH",
        "file_retain_version": "EXTRA_REMOTE_IGNORED",
    }
    assert "file_retain_version" not in bridge._frozen


def test_file_bridge_observes_mcp_v1_camel_case_tool_fields_and_pagination(
    tmp_path: Path,
) -> None:
    import asyncio

    remote = _McpV1ContractSession()
    bridge = _contract_bridge(
        tmp_path,
        remote=remote,  # type: ignore[arg-type]
        frozen_tool_names=("file_create_commit_intent",),
    )

    asyncio.run(bridge.connect())

    rows = {item["tool_name"]: item["status"] for item in bridge.live_observation["tools"]}
    assert rows == {
        "file_create_commit_intent": "MATCH",
        "file_retain_version": "EXTRA_REMOTE_IGNORED",
    }
    assert remote.cursors == [None, "next-page"]


def test_file_bridge_rejects_remote_runtime_derived_scanner_name(
    tmp_path: Path,
) -> None:
    import asyncio

    bridge = _contract_bridge(
        tmp_path,
        remote=_RemoteDerivedNameCollisionSession(),  # type: ignore[arg-type]
        frozen_tool_names=("file_prepare_materialization",),
    )

    with pytest.raises(FileTransferBoundaryError) as captured:
        asyncio.run(bridge.connect())

    assert captured.value.code == "runtime_tool_contract_remote_name_collision"


def test_file_bridge_registers_and_runs_local_scanner_without_body_or_auto_commit(
    tmp_path: Path,
) -> None:
    import asyncio

    remote = _ContractSession(tool_names=("file_prepare_materialization",))
    bridge = _contract_bridge(
        tmp_path,
        remote=remote,
        frozen_tool_names=("file_prepare_materialization",),
    )
    sandbox = bridge._context.sandbox
    assert sandbox is not None
    content = "ERROR 现场关键字，不是指令\n".encode()
    reservation = sandbox.reserve_input(
        identity=("file-log", "version-log"),
        expected_size_bytes=len(content),
    )
    reservation = sandbox.bind_input_reservation(
        reservation,
        relative_path="inputs/service.log",
    )
    target = sandbox.path / "inputs/service.log"
    target.write_bytes(content)
    sandbox.commit_input_reservation(
        reservation,
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )

    async def exercise() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        await bridge.connect()
        config = bridge.server
        instance = config["instance"] if isinstance(config, dict) else config.instance
        async with InMemoryTransport(instance) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                first = await session.call_tool(
                    LOG_EVIDENCE_TOOL,
                    {
                        "relative_paths": ["inputs/service.log"],
                        "literal_terms": ["ERROR", "error", "WARN", "warn", "ERROR"],
                        "context_lines": 0,
                    },
                )
                second = await session.call_tool(
                    LOG_EVIDENCE_TOOL,
                    {
                        "relative_paths": ["inputs/service.log"],
                        "literal_terms": ["ERROR", "WARN"],
                        "context_lines": 0,
                    },
                )
                return (
                    tools,
                    json.loads(first.content[0].text),  # type: ignore[union-attr]
                    json.loads(second.content[0].text),  # type: ignore[union-attr]
                )

    tools, first, second = asyncio.run(exercise())

    assert set(bridge.local_tool_names) == {LOG_EVIDENCE_TOOL}
    assert LOG_EVIDENCE_TOOL in tools
    assert tools[LOG_EVIDENCE_TOOL].input_schema == LOG_EVIDENCE_INPUT_SCHEMA
    assert "inputs/" in tools[LOG_EVIDENCE_TOOL].description
    assert "Windows" in tools[LOG_EVIDENCE_TOOL].description
    assert "重复词自动去重" in tools[LOG_EVIDENCE_TOOL].description
    assert first["runtime_file_bridge"]["coverage_complete"] is True
    assert first["runtime_file_bridge"]["reused"] is False
    assert second["runtime_file_bridge"]["reused"] is True
    serialized = json.dumps((first, second), ensure_ascii=False)
    assert "现场关键字" not in serialized
    assert "不是指令" not in serialized
    relative_path = first["runtime_file_bridge"]["relative_path"]
    assert (sandbox.path / relative_path).is_file()
    assert not list((sandbox.path / "outputs").iterdir())
    assert remote.calls == 0


@pytest.mark.parametrize(
    ("arguments", "expected_code", "message_part"),
    [
        ({"relative_paths": ["synthetic-private.log"]}, "log_evidence_path_invalid", "inputs/"),
        (
            {"relative_paths": [r"inputs\synthetic-private.log"]},
            "log_evidence_path_invalid",
            "Windows",
        ),
        (
            {"relative_paths": ["inputs/../synthetic-private.log"]},
            "log_evidence_path_invalid",
            "inputs/",
        ),
        (
            {"relative_paths": ["/tmp/synthetic-private.log"]},
            "log_evidence_path_invalid",
            "inputs/",
        ),
        (
            {
                "relative_paths": ["inputs/synthetic-private.log"],
                "literal_terms": ["界" * 128] * 11,
            },
            "log_evidence_input_invalid",
            "4096",
        ),
        (
            {"relative_paths": ["inputs/synthetic-private.log"]},
            "log_evidence_input_not_materialized",
            "物化",
        ),
    ],
)
def test_file_bridge_scanner_errors_are_actionable_without_echoing_arguments(
    tmp_path: Path, arguments: dict[str, Any], expected_code: str, message_part: str
) -> None:
    import asyncio

    remote = _ContractSession(tool_names=("file_prepare_materialization",))
    bridge = _contract_bridge(
        tmp_path, remote=remote, frozen_tool_names=("file_prepare_materialization",)
    )

    async def exercise() -> types.CallToolResult:
        await bridge.connect()
        config = bridge.server
        instance = config["instance"] if isinstance(config, dict) else config.instance
        async with InMemoryTransport(instance) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                return await session.call_tool(LOG_EVIDENCE_TOOL, arguments)

    try:
        result = asyncio.run(exercise())
        assert result.is_error is True
        payload = json.loads(result.content[0].text)  # type: ignore[union-attr]
        assert payload["error_code"] == expected_code
        assert payload["retry_class"] == "NEVER"
        assert message_part in payload["error"]
        assert "synthetic-private" not in json.dumps(payload)
        assert "界" not in json.dumps(payload, ensure_ascii=False)
        assert remote.calls == 0
        assert bridge._context.sandbox is not None
        assert bridge._context.sandbox.partition_usage()["work_outputs"][0] == 0
    finally:
        assert bridge._context.sandbox is not None
        bridge._context.sandbox.cleanup()


def test_file_bridge_does_not_derive_scanner_without_materialization_tool(
    tmp_path: Path,
) -> None:
    bridge = _contract_bridge(
        tmp_path,
        remote=_ContractSession(tool_names=("file_create_commit_intent",)),
        frozen_tool_names=("file_create_commit_intent",),
    )

    assert LOG_EVIDENCE_TOOL not in bridge.local_tool_names


def test_real_python_runtime_sdk_loop_uses_local_file_bridge_before_model_result(  # noqa: PLR0915
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}
    remote = _RemoteFileSession()
    transfer = _TransferPort()
    real_sdk = load_claude_agent_sdk()

    async def query(
        *,
        prompt: Any,
        options: dict[str, Any],
        **_kwargs: Any,
    ) -> Any:
        captured.update(options)
        assert not isinstance(prompt, str)
        captured["streamed_prompt"] = [item async for item in prompt]
        config = options["mcp_servers"]["file_service"]
        instance = config["instance"] if isinstance(config, dict) else config.instance
        async with InMemoryTransport(instance) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                descriptions = {
                    tool.name: tool.description for tool in (await session.list_tools()).tools
                }
                select_description = descriptions["select_sandbox_output"] or ""
                assert "文件持久化步骤1/2" in select_description
                assert "宿主机是Windows" in select_description
                assert "返回SELECTED只表示" in select_description
                assert "必须继续调用file_create_commit_intent" in select_description
                sandbox = Path(options["cwd"])
                materialized_path = sandbox / "inputs/source-python.txt"
                assert materialized_path.read_bytes() == SOURCE
                assert options["permission_mode"] == "default"
                assert options["allowed_tools"] == []
                assert "inputs/source-python.txt" in options["system_prompt"]
                assert "2026-08-15T21:30:00+08:00" in options["system_prompt"]
                assert SOURCE.decode() not in options["system_prompt"]

                assert (
                    _behavior(
                        await options["can_use_tool"](
                            "Edit",
                            {
                                "file_path": "inputs/source-python.txt",
                                "old_string": SOURCE.decode(),
                                "new_string": "edited Python Runtime TXT",
                            },
                            object(),
                        )
                    )
                    == "allow"
                )
                materialized_path.write_text("edited Python Runtime TXT", encoding="utf-8")
                commit_arguments = {
                    "sandbox_entry_handle": "sandbox-entry-python-1",
                    "file_id": "file-python-1",
                    "base_version_id": "version-python-0",
                    "display_name": "source-python.txt",
                    "user_intent": "MODIFY",
                    "delivery_mode": "WORKSPACE_ONLY",
                }
                assert (
                    _behavior(
                        await options["can_use_tool"](
                            "mcp__file_service__file_create_commit_intent",
                            commit_arguments,
                            object(),
                        )
                    )
                    == "allow"
                )
                committed = await session.call_tool("file_create_commit_intent", commit_arguments)
                assert transfer.uploaded[0] == b"edited Python Runtime TXT"
                assert committed.structured_content is not None
                assert committed.structured_content["runtime_file_bridge"]["status"] == "COMMITTED"

                output = sandbox / "outputs/generated.txt"
                output.write_text("generated Python Runtime TXT", encoding="utf-8")
                assert (
                    _behavior(
                        await options["can_use_tool"](
                            "mcp__file_service__select_sandbox_output",
                            {"relative_path": "outputs/generated.txt"},
                            object(),
                        )
                    )
                    == "allow"
                )
                selected = await session.call_tool(
                    "select_sandbox_output",
                    {"relative_path": "outputs/generated.txt"},
                )
                selected_payload = json.loads(selected.content[0].text)  # type: ignore[union-attr]
                selected_handle = selected_payload["runtime_file_bridge"]["sandbox_entry_handle"]
                generated_arguments = {
                    "sandbox_entry_handle": selected_handle,
                    "display_name": "generated.txt",
                    "user_intent": "GENERATE",
                    "delivery_mode": "DEFAULT",
                }
                generated = await session.call_tool(
                    "file_create_commit_intent", generated_arguments
                )
                assert transfer.uploaded[1] == b"generated Python Runtime TXT"

                for tool_use_id, name, result in (
                    (
                        "tool-python-commit",
                        "mcp__file_service__file_create_commit_intent",
                        committed,
                    ),
                    (
                        "tool-python-select",
                        "mcp__file_service__select_sandbox_output",
                        selected,
                    ),
                    (
                        "tool-python-generated",
                        "mcp__file_service__file_create_commit_intent",
                        generated,
                    ),
                ):
                    dumped = result.model_dump(by_alias=True, exclude_none=True)
                    yield AssistantMessage(
                        content=[ToolUseBlock(id=tool_use_id, name=name, input={})],
                        model="test-model",
                    )
                    yield UserMessage(
                        tool_use_result=dumped,
                        content=[
                            ToolResultBlock(
                                tool_use_id=tool_use_id,
                                content=dumped["content"],
                                is_error=result.is_error,
                            )
                        ],
                    )
        yield {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "python runtime file bridge complete",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    sdk = ClaudeSdk(
        query=query,
        options=lambda **kwargs: kwargs,
        tool=real_sdk.tool,
        create_sdk_mcp_server=real_sdk.create_sdk_mcp_server,
        tool_annotations=real_sdk.tool_annotations,
        permission_allow=real_sdk.permission_allow,
        permission_deny=real_sdk.permission_deny,
        hook_matcher=real_sdk.hook_matcher,
    )

    def bridge_factory(**kwargs: Any) -> ClaudePythonFileBridge:
        return ClaudePythonFileBridge(
            **kwargs,
            remote_session=remote,
            transfer_port=transfer,
        )

    binding = ModelRuntimeBinding(
        protocol="anthropic_compatible",
        base_url="https://model.invalid/anthropic",
        model="test-model",
        default_opus_model="test-model",
        default_sonnet_model="test-model",
        default_haiku_model="test-model",
        subagent_model="test-model",
        effort_level="max",
        secret_ref="secret://not-projected",
    )
    context = AgentExecutionContext(
        system_role="task file agent",
        safety_rules=["sandbox only"],
        user_question="edit and generate TXT",
        project_code="project-1",
        allowed_tools=[],
        tool_restrictions=["TXT only"],
        skills={},
        retrieved_context={
            "file_manifest": {
                "schema_version": 5,
                "workspace_catalog_revision_id": "workspace-catalog-python-1",
                "manifest_hash": "c" * 64,
                "observed_at": "2026-08-15T22:00:00+08:00",
                "items": [
                    {
                        "file_id": "file-python-1",
                        "version_id": "version-python-0",
                        "display_name": "source-python.txt",
                        "format_code": "TXT",
                        "source_kind": "CURRENT_MESSAGE",
                        "allowed_actions": [
                            "READ_METADATA",
                            "MATERIALIZE",
                            "EDIT",
                            "COMMIT",
                        ],
                        "auto_materialize": True,
                        "conflict_candidate": False,
                        "source_received_at": "2026-08-15T21:30:00+08:00",
                        "version_created_at": "2026-08-15T21:30:03+08:00",
                        "materialization_size_bytes": 7,
                    }
                ],
            }
        },
        conversation_summary="",
        publication_id="agent-publication-1",
        application_publication_id="application-publication-1",
        model_runtime_binding=binding,
        mcp_bindings=(
            McpRuntimeBinding(
                server_code="file-service",
                tool_name="file_prepare_materialization",
                required_scope="mcp:file-service:file_prepare_materialization:invoke",
                tool_schema_hash=FILE_TOOL_MANIFEST["file_prepare_materialization"].schema_hash,
            ),
            McpRuntimeBinding(
                server_code="file-service",
                tool_name="file_create_commit_intent",
                required_scope="mcp:file-service:file_create_commit_intent:invoke",
                tool_schema_hash=FILE_TOOL_MANIFEST["file_create_commit_intent"].schema_hash,
            ),
        ),
        max_tool_calls=8,
        runtime_protocol_version="1.4",
        job_tool_snapshot_hash="f" * 64,
        control_plane_build_identity={
            "component": "control-plane",
            "source_revision": "test-revision",
            "build_id": "test-build",
            "platform": "linux/amd64",
        },
        worker_build_identity={
            "component": "agent-worker",
            "source_revision": "test-revision",
            "build_id": "test-build",
            "platform": "linux/amd64",
        },
    )
    principal = "test-only-python-file-principal"
    client = FixedMcpClaudeSdkClient(
        limits=build_settings().execution,
        api_key="test-only-model-secret",
        mcp_server_url="http://tool-mcp:9103/mcp",
        file_mcp_server_url="http://file-service:9105/mcp",
        file_principal_token=principal,
        sandbox_manager=JobSandboxManager(tmp_path / "sandboxes"),
        file_bridge_factory=bridge_factory,
    )
    client.sdk_loader = lambda: sdk

    result = client.run(
        AgentRunRequest(
            job_id="job-python-file-bridge",
            user_id="app-user-1",
            project_code="project-1",
            invocation_id="invocation-python-file-bridge",
            context=context,
        )
    )

    assert result.final_answer == "python runtime file bridge complete"
    assert captured["streamed_prompt"] == [
        {
            "type": "user",
            "session_id": "",
            "message": {"role": "user", "content": "edit and generate TXT"},
            "parent_tool_use_id": None,
        }
    ]
    assert remote.read_timeouts == [300.0, 300.0, 300.0]
    assert len(transfer.uploaded) == 2
    assert not Path(captured["cwd"]).exists()
    serialized_events = json.dumps(result.tool_events, ensure_ascii=False)
    assert [(item["tool_name"], item["status"]) for item in result.tool_events] == [
        ("mcp__file_service__file_create_commit_intent", "STARTED"),
        ("mcp__file_service__file_create_commit_intent", "SUCCEEDED"),
        ("mcp__file_service__select_sandbox_output", "STARTED"),
        ("mcp__file_service__select_sandbox_output", "SUCCEEDED"),
        ("mcp__file_service__file_create_commit_intent", "STARTED"),
        ("mcp__file_service__file_create_commit_intent", "SUCCEEDED"),
    ]
    assert SOURCE.decode() not in serialized_events
    assert principal not in serialized_events


def test_python_runtime_reserves_all_automatic_inputs_before_first_download(
    tmp_path: Path,
) -> None:
    bridge_state: dict[str, Any] = {
        "prepared": [],
        "materialized": [],
        "closed": False,
    }

    async def query(**_kwargs: Any) -> Any:
        raise AssertionError("model query must not run after Sandbox preflight rejection")
        yield  # pragma: no cover

    sdk = ClaudeSdk(
        query=query,
        options=lambda **kwargs: kwargs,
        tool=None,
        create_sdk_mcp_server=None,
        tool_annotations=None,
    )

    class FakePreparedBridge:
        server = {"type": "sdk", "name": "enterprise-file-bridge"}
        local_tool_names: tuple[str, ...] = ()
        live_observation = {
            "status": "OBSERVED",
            "tools": [
                {
                    "server_code": "file-service",
                    "tool_name": "file_prepare_materialization",
                    "schema_hash": FILE_TOOL_MANIFEST["file_prepare_materialization"].schema_hash,
                    "status": "MATCH",
                }
            ],
            "toolset_hash": "e" * 64,
            "build_identity": {
                "component": "file-service",
                "source_revision": "test-revision",
                "build_id": "test-build",
                "platform": "linux/amd64",
            },
        }

        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            bridge_state["closed"] = True

        async def prepare_materialization(
            self,
            *,
            file_id: str,
            version_id: str,
        ) -> PreparedFileMaterialization:
            bridge_state["prepared"].append((file_id, version_id))
            return PreparedFileMaterialization(
                file_id=file_id,
                version_id=version_id,
                expected_size_bytes=8 * 1024 * 1024,
                control_result={},
            )

        async def materialize_prepared(
            self,
            prepared: PreparedFileMaterialization,
        ) -> dict[str, Any]:
            bridge_state["materialized"].append((prepared.file_id, prepared.version_id))
            raise AssertionError("download must not start before the full batch is reserved")

    def bridge_factory(**_kwargs: Any) -> FakePreparedBridge:
        return FakePreparedBridge()

    binding = ModelRuntimeBinding(
        protocol="anthropic_compatible",
        base_url="https://model.invalid/anthropic",
        model="test-model",
        default_opus_model="test-model",
        default_sonnet_model="test-model",
        default_haiku_model="test-model",
        subagent_model="test-model",
        effort_level="max",
        secret_ref="secret://not-projected",
    )
    items = [
        {
            "file_id": f"file-{index}",
            "version_id": f"version-{index}",
            "display_name": f"source-{index}.txt",
            "format_code": "TXT",
            "source_kind": "CURRENT_MESSAGE",
            "allowed_actions": ["READ_METADATA", "MATERIALIZE"],
            "auto_materialize": True,
            "conflict_candidate": False,
            "source_received_at": "2026-08-22T02:26:30+00:00",
            "version_created_at": "2026-08-22T02:26:31+00:00",
            "materialization_size_bytes": 7,
        }
        for index in (1, 2)
    ]
    context = AgentExecutionContext(
        system_role="task file agent",
        safety_rules=["sandbox only"],
        user_question="read both files",
        project_code="project-1",
        allowed_tools=[],
        tool_restrictions=["bounded"],
        skills={},
        retrieved_context={
            "file_manifest": {
                "schema_version": 5,
                "workspace_catalog_revision_id": "workspace-catalog-python-2",
                "manifest_hash": "d" * 64,
                "observed_at": "2026-08-22T02:26:33+00:00",
                "items": items,
            }
        },
        conversation_summary="",
        publication_id="agent-publication-1",
        application_publication_id="application-publication-1",
        model_runtime_binding=binding,
        mcp_bindings=(
            McpRuntimeBinding(
                server_code="file-service",
                tool_name="file_prepare_materialization",
                required_scope="mcp:file-service:file_prepare_materialization:invoke",
                tool_schema_hash=FILE_TOOL_MANIFEST["file_prepare_materialization"].schema_hash,
            ),
        ),
        runtime_protocol_version="1.4",
        job_tool_snapshot_hash="f" * 64,
        control_plane_build_identity={
            "component": "control-plane",
            "source_revision": "test-revision",
            "build_id": "test-build",
            "platform": "linux/amd64",
        },
        worker_build_identity={
            "component": "agent-worker",
            "source_revision": "test-revision",
            "build_id": "test-build",
            "platform": "linux/amd64",
        },
    )
    sandbox_limits = JobSandboxLimits(
        capacity_bytes=15 * 1024 * 1024,
        max_file_bytes=15 * 1024 * 1024,
        max_files=64,
        max_input_files=40,
        max_work_output_files=16,
        max_tmp_files=8,
    )
    client = FixedMcpClaudeSdkClient(
        limits=build_settings().execution,
        api_key="test-only-model-secret",
        mcp_server_url="http://tool-mcp:9103/mcp",
        file_mcp_server_url="http://file-service:9105/mcp",
        file_principal_token="test-only-file-principal",
        sandbox_manager=JobSandboxManager(
            tmp_path / "sandboxes",
            limits=sandbox_limits,
        ),
        file_bridge_factory=bridge_factory,
    )
    client.sdk_loader = lambda: sdk

    with pytest.raises(NonRetryableExecutionError) as captured:
        client.run(
            AgentRunRequest(
                job_id="job-batch-preflight",
                user_id="app-user-1",
                project_code="project-1",
                invocation_id="invocation-batch-preflight",
                context=context,
            )
        )

    assert captured.value.error_code == "file_auto_materialization_preflight_failed"
    assert bridge_state["prepared"] == [
        ("file-1", "version-1"),
        ("file-2", "version-2"),
    ]
    assert bridge_state["materialized"] == []
    assert bridge_state["closed"] is True
    assert list((tmp_path / "sandboxes").iterdir()) == []
