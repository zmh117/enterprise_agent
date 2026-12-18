"""Actual bundled SDK/CLI plus synthetic Provider and source; no external model.

Mount only this support directory at /smoke (read-only) in the fresh Runtime image.
Run --network none --read-only --user 10002 --tmpfs /tmp:rw,size=256m,mode=1777.
"""

import asyncio
from contextlib import aclosing
from copy import deepcopy
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from http.server import ThreadingHTTPServer

from claude_agent_sdk import ClaudeAgentOptions
from claude_turn_budget_smoke import Provider
from code_search_fixture import make_reader
from app.modules.agent.domain.runtime import ToolCallBudget
from app.python_runtime.claude_client import load_claude_agent_sdk
from app.python_runtime.code_source_mount import CodeSourceMount
from app.python_runtime.job_sandbox import JobSandboxManager
from app.python_runtime.mcp_config import _code_source_hook_options
from app.python_runtime.turn_budget import TurnBudget


from app.python_runtime import source_lookup
from app.python_runtime.branch_contract import DEPENDENCIES
from app.python_runtime.knowledge_mcp_bridge import KnowledgeMcpBridge
from app.shared.knowledge_tool_contracts import KNOWLEDGE_TOOL_CONTRACTS
from app.shared.tool_contract import tool_schema_hash


POLL = "mcp__knowledge_mcp__knowledge_get_source_operation"


def synthetic_bridge(sdk, mount, reader):
    os.environ["CODE_SOURCE_INDEX_ENABLED"] = "true"
    reader.grant.update(
        source_id="source",
        checkout_id="checkout",
        generation=1,
        capability_hash="f" * 64,
        source_index_sha256="b" * 64,
    )
    bridge = KnowledgeMcpBridge(
        sdk=sdk,
        source_guard=mount,
        headers={},
        url="http://127.0.0.1:1",
        timeout=60,
        frozen={
            name: tool_schema_hash(KNOWLEDGE_TOOL_CONTRACTS[name].input_schema)
            for name in DEPENDENCIES
        },
    )

    async def rpc(*args, **kwargs):
        return {
            "content": [],
            "structuredContent": {"state": "succeeded", "source_access": reader.grant},
        }

    # 本探针只核对 SDK 向模型发送的内容，索引检索另有隔离测试。
    bridge._rpc = rpc
    # 本夹具仅两份文件，模拟小范围原扫描，真实 SQLite 过滤由 source_index_probe 覆盖。
    source_lookup.exclusions = lambda *_: {}
    source_lookup.lookup = lambda *_: dict(
        status="indexed",
        truncated=False,
        matches=[dict(path="source/src/Review.cpp", line=2, end=None, role="definition")],
    )
    return bridge


class SearchProvider(Provider):
    """从真实 SDK 下一请求里的定位信息生成同轮读取，不预填窗口。"""

    def next_tools(self, index, messages):
        context = json.dumps(messages, ensure_ascii=False)
        if index == 1:
            assert "参数示例 Glob" in context and source_lookup.SDK_NAME in context
        if index == 3:
            assert "source/src/Review.cpp:2:发布失败" in context
            assert ".code-search/" not in context
            plan = re.findall(r"#(\d+) L2,3 offset=(\d+) limit=(\d+) 词1,2", context)
            files = next(
                block["content"].splitlines()[1:]
                for message in messages
                if message["role"] == "user"
                for block in message["content"]
                if isinstance(block, dict) and block.get("tool_use_id") == "tool_2_0"
            )
            assert len(plan) == len(files) == 2
            return [
                (
                    "Read",
                    {
                        "file_path": "source/src/" + Path(files[int(n) - 1]).name,
                        "offset": int(offset),
                        "limit": int(limit),
                    },
                )
                for n, offset, limit in plan
            ]
        if index == 4:
            for n in range(2):
                assert f"ev-tool_3_{n}; SVN r7; lines 1-3 Read(tool_3_{n})" in context
            assert "中文规则" in context
        if index == 5:
            assert "CODE_SOURCE_DIRECTORY_REQUIRED" in context
            assert "pattern 只填相对模式" in context
        if index == 6:
            assert "只列近期记录" in context and "source/src/Review.cpp" in context
        if index == 7:
            assert "已有 ev-tool_3_" in context and "沿用引用" in context
        if index == 8:
            assert "候选 #1 已读 ev-tool_3_" in context and "只定位起始行" in context
        if index == 11:
            assert "查询刚才的精确名称" in context
        return super().next_tools(index, messages)


async def main():  # noqa: PLR0915
    with tempfile.TemporaryDirectory(prefix="code-search-smoke-") as directory:
        root = Path(directory)
        reader = make_reader(root / "sources")
        manager = JobSandboxManager(root / "jobs")
        sandbox = manager.create("synthetic-sdk-job")
        mount = CodeSourceMount(
            root=root / "sources",
            capability=dict(contract="code-source-capability/v3", capability_hash="f" * 64),
            check=lambda request: (
                {"evidence_id": "ev-" + request["evidence"]["tool_call_id"], "svn_revision": 7}
                if request["action"] == "evidence"
                else deepcopy(reader.grant)
            ),
        )
        sandbox.source_mount = mount
        sdk = load_claude_agent_sdk()
        bridge = synthetic_bridge(sdk, mount, reader)
        tools = ("Read", "Glob", "Grep", "Write")
        context = SimpleNamespace(
            effective_tool_names=(*tools, POLL, source_lookup.SDK_NAME),
            mcp_bindings=(),
            timeout_seconds=60,
        )
        calls, turns = ToolCallBudget(20), TurnBudget(10, 20, tools)
        hooks = _code_source_hook_options(sdk, sandbox, context, calls, turns)
        after = hooks["hooks"]["PostToolUse"][0].hooks[0]
        before = hooks["hooks"]["PreToolUse"][0].hooks[0]
        results = []
        decisions = []
        tool_results = []

        async def capture_before(event, call_id, ctx):
            result = await before(event, call_id, ctx)
            decisions.append((event.get("tool_name"), result))
            return result

        hooks["hooks"]["PreToolUse"][0].hooks = [capture_before]

        async def capture(event, call_id, ctx):
            result = await after(event, call_id, ctx)
            if event.get("tool_name") == "Grep":
                results.append(result)
                if result.get("decision") == "block":
                    print(
                        json.dumps(
                            {"synthetic_grep_output": event.get("tool_response")},
                            ensure_ascii=False,
                        )
                    )
            return result

        hooks["hooks"]["PostToolUse"][0].hooks = [capture]
        Provider.sequence = [
            [(POLL, {"operation_id": "op", "environment": "test", "knowledge_base_id": "kb"})],
            [
                (
                    "Grep",
                    {
                        "path": str(reader.root / "src"),
                        "pattern": "发布失败",
                        "output_mode": "content",
                        "-C": 1,
                    },
                )
            ],
            [
                (
                    "Grep",
                    {
                        "path": str(reader.root / "src"),
                        "pattern": "发布失败|return",
                        "output_mode": "files_with_matches",
                    },
                )
            ],
            [],  # SearchProvider 从实际定位生成这一轮的读取
            [("Glob", {"pattern": "Review*.cpp"})],
            [("Glob", {"path": "source/src", "pattern": "Review*.cpp"})],
            [
                (
                    "Grep",
                    {
                        "path": "source/src",
                        "pattern": "发布失败|return",
                        "output_mode": "files_with_matches",
                    },
                )
            ],
            [(source_lookup.SDK_NAME, {"name": "Review"})],
            [
                (
                    "Write",
                    {
                        "file_path": "work/notes/findings.md",
                        "content": "SVN r7; search located two files; source verification still needed.",
                    },
                )
            ],
            [("Read", {"file_path": "work/notes/findings.md"})],
            [("Grep", {"path": str(reader.root / "src"), "pattern": "neverMatchesSynthetic"})],
            [("Write", {"file_path": "outputs/forbidden.md", "content": "must not execute"})],
        ]
        Provider.requests, Provider.facts = 0, []
        server = ThreadingHTTPServer(("127.0.0.1", 0), SearchProvider)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            terminal = None
            async with aclosing(
                sdk.query(
                    prompt="Execute synthetic tool test.",
                    options=ClaudeAgentOptions(
                        model="synthetic",
                        include_partial_messages=True,
                        system_prompt="Synthetic fixture test.",
                        cwd=str(sandbox.path),
                        env={
                            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                            "ANTHROPIC_API_KEY": "synthetic-key",
                            "CLAUDE_CONFIG_DIR": str(root / "config"),
                            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                            "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
                        },
                        tools=list(tools),
                        allowed_tools=[],
                        permission_mode="default",
                        max_turns=turns.sdk_maximum,
                        mcp_servers={"knowledge_mcp": bridge.server},
                        strict_mcp_config=True,
                        setting_sources=[],
                        skills=[],
                        **hooks,
                    ),
                )
            ) as messages:
                async for message in messages:
                    turns.observe(message)
                    if type(message).__name__ == "UserMessage":
                        tool_results.append(str(message))
                    if type(message).__name__ == "ResultMessage":
                        terminal = message
            assert terminal and not terminal.is_error
            assert len(results) == 4, results
            first = results[0]["hookSpecificOutput"]["updatedToolOutput"]
            assert "订单.cpp:2:发布失败" in first["content"], first
            assert "Review.cpp:2:发布失败" in first["content"], first
            assert ".code-search" not in json.dumps(results, ensure_ascii=False)
            assert len(results[1]["hookSpecificOutput"]["updatedToolOutput"]["filenames"]) == 2
            assert results[3]["hookSpecificOutput"]["updatedToolOutput"]["content"] == ""
            assert (sandbox.path / "work/notes/findings.md").exists(), (decisions, tool_results)
            assert not (sandbox.path / "outputs/forbidden.md").exists()
            assert not list((sandbox.path / ".code-search").glob("**/*.md"))
            advice = results[1]["hookSpecificOutput"]["additionalContext"]
            assert "#1 L2,3 offset=1" in advice and "#2 L2,3 offset=1" in advice
            assert Provider.facts[3]["responded_tools"] == ["Read", "Read"]
            assert len(mount.evidence) == 2 and mount.reader.index_hits == 6
            assert calls.attempted == 13 and turns.snapshot()["exempt"] == 8
            assert mount.navigation_metrics["glob_later_corrected"] == 1
            assert mount.navigation_metrics["resume_hints"] == 1
            assert mount.navigation_metrics["symbol_suggestions"] == 1
            assert mount.symbol_metrics["calls"] == 1
            print(
                json.dumps(
                    {
                        "passed": True,
                        "searched_files": 2,
                        "gb18030_chinese_match": True,
                        "notes_write_read": True,
                        "parallel_verified_reads": len(mount.evidence),
                        "verified_search_reuse": mount.reader.index_hits,
                        "outside_notes_denied": True,
                        "directory_recovered": True,
                        "grant_and_symbol_hints_visible": True,
                        "targeted_suggestions": mount.navigation_metrics["symbol_suggestions"],
                        "symbol_calls": mount.symbol_metrics["calls"],
                        "verified_ranges_visible": True,
                        "search_cache_cleaned": True,
                        "turn_budget": turns.snapshot(),
                        "real_model_invoked": False,
                    }
                )
            )
        finally:
            await bridge.close()
            server.shutdown()
            sandbox.cleanup()
            assert not sandbox.path.exists()


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=60))
