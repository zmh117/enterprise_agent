"""在无外网的 Runtime 镜像内，用真实 SDK 和 CLI 验证模型收到的附件路径。

仅将 tests/support 只读挂载至 /smoke，使用 --network none 和可写的 /tmp。
"""

import asyncio
import hashlib
import json
import tempfile
import threading
from contextlib import aclosing
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from claude_agent_sdk import ClaudeAgentOptions, PermissionResultDeny
from claude_turn_budget_smoke import Provider
from mcp import types

from app.modules.agent.domain.runtime import ToolCallBudget
from app.python_runtime.claude_client import load_claude_agent_sdk
from app.python_runtime.code_source_mount import CodeSourceMount
from app.python_runtime.file_mcp_bridge import ClaudePythonFileBridge, call_tool_result
from app.python_runtime.file_transfer import FileTransferContext
from app.python_runtime.job_sandbox import JobSandboxManager
from app.python_runtime.mcp_config import _code_source_hook_options


SEARCH = "task_workspace_search_files"
PREPARE = "file_prepare_materialization"
PREFIX = "mcp__file_service__"
MARKER = "合成附件正文-" + uuid4().hex
DATA = f"# {MARKER}\n".encode()


class Files:
    """模拟 File Service 的公开双格式结果与独立的流式传输。"""

    async def call_tool(self, name, arguments, **kwargs):
        ids = {"file_id": "synthetic-file", "version_id": "synthetic-version"}
        item = dict(ids, display_name="测试 r123 文件.md", format_code="MARKDOWN")
        meta = {}
        if name == SEARCH:
            result = {"items": [dict(item, readability_status="DIRECT_TEXT")], "next_cursor": ""}
        else:
            assert name == PREPARE and arguments == ids
            result = dict(item, allowed_actions=["MATERIALIZE"])
            meta["enterprise-agent/file-transfer"] = {
                "protocol": "enterprise-agent.file-transfer/v1",
                "action": "MATERIALIZE",
                "transfer_id": "hidden-transfer",
                "sandbox_entry_handle": "synthetic-entry",
                "relative_path": f"inputs/测试 r123 文件-{uuid4().hex[:8]}.md",
                "format_code": "MARKDOWN",
                "expected_size_bytes": len(DATA),
                "expected_sha256": hashlib.sha256(DATA).hexdigest(),
            }
        return call_tool_result(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structured_content=result,
            meta=meta,
        )

    def download(self, **kwargs):
        return [DATA]


class FileProvider(Provider):
    def next_tools(self, index, messages):
        if index == 0:
            return [(PREFIX + SEARCH, {})]
        block = next(
            part
            for msg in messages
            if msg["role"] == "user" and isinstance(msg["content"], list)
            for part in msg["content"]
            if part.get("tool_use_id") == f"tool_{index - 1}_0"
        )
        content = block["content"]
        assert "hidden-transfer" not in content
        if index == 1:
            item = json.loads(content)["items"][0]
            return [(PREFIX + PREPARE, {key: item[key] for key in ("file_id", "version_id")})]
        if index == 2:
            assert MARKER not in content
            receipt = json.loads(content)["runtime_file_bridge"]
            assert receipt["action"] == "MATERIALIZED"
            return [("Read", {"file_path": receipt["relative_path"]})]
        if index == 3:
            assert MARKER in content and not block.get("is_error")
            return [("Read", {"file_path": "source/forbidden.md"})]
        assert index == 4 and block["is_error"] and "CODE_READ_GRANT_REQUIRED" in content
        return []


async def main():
    async def deny(*args):
        return PermissionResultDeny(message="必须通过权限钩子")

    sdk = load_claude_agent_sdk()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        sandbox = JobSandboxManager(root / "jobs").create("synthetic-file-job")
        (root / "sources").mkdir()
        mount = CodeSourceMount(root=root / "sources", capability={}, check=lambda _: {})
        sandbox.source_mount = mount
        context = SimpleNamespace(
            timeout_seconds=60,
            effective_tool_names=("Read", PREFIX + SEARCH, PREFIX + PREPARE),
            mcp_bindings=(SimpleNamespace(server_code="file-service"),),
        )
        files = Files()
        bridge = ClaudePythonFileBridge(
            sdk=sdk,
            mcp_server_url="http://file-service:9105/mcp",
            headers={},
            frozen_tool_names=(SEARCH, PREPARE),
            context=FileTransferContext(sandbox.job_id, sandbox.path, "synthetic", sandbox=sandbox),
            timeout_seconds=30,
            remote_session=files,
            transfer_port=files,
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), FileProvider) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                options = ClaudeAgentOptions(
                    model="synthetic",
                    system_prompt="合成测试",
                    cwd=sandbox.path,
                    env={
                        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                        "ANTHROPIC_API_KEY": "synthetic",
                        "CLAUDE_CONFIG_DIR": str(root / "config"),
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                        "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
                    },
                    tools=["Read"],
                    allowed_tools=[],
                    permission_mode="default",
                    max_turns=8,
                    mcp_servers={"file_service": bridge.server},
                    strict_mcp_config=True,
                    setting_sources=[],
                    skills=[],
                    can_use_tool=deny,
                    **_code_source_hook_options(sdk, sandbox, context, ToolCallBudget(8)),
                )
                terminal = None
                async with aclosing(sdk.query(prompt="读取合成附件", options=options)) as messages:
                    async for message in messages:
                        if type(message).__name__ == "ResultMessage":
                            terminal = message
                assert terminal and not terminal.is_error
                assert len(Provider.facts) == 5 and not mount.evidence
                print("已通过目录选择、按需物化、正文回读和未授权源码拒绝。未调用真实模型。")
            finally:
                server.shutdown()
                sandbox.cleanup()


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=60))
