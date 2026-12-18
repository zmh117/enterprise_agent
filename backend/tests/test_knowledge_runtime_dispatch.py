"""固定知识 bridge 的真实进程内 MCP 协议及合成 HTTP 派发回归。"""

import asyncio
import json
import logging
import threading
import time

import httpx
from mcp import ClientSession
from mcp.client._memory import InMemoryTransport
import pytest

from app.python_runtime.claude_client import load_claude_agent_sdk
from app.python_runtime.knowledge_mcp_bridge import KnowledgeMcpBridge
from app.shared.exceptions import NonRetryableExecutionError
from app.shared.knowledge_limits import (
    KNOWLEDGE_CONTINUATION_HEADER,
    KNOWLEDGE_DISPATCH_WAIT_HEADER,
)
from app.shared.knowledge_tool_contracts import KNOWLEDGE_TOOL_CONTRACTS
from app.shared.tool_contract import tool_schema_hash


class Remote:
    def __init__(self):
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.calls = []
        self.active = self.peak = 0
        self.block = False
        self.fail_first = False
        self.fail_status = 503
        self.delay = 0.0
        self.principal = "synthetic-original-principal"
        self.mismatch = False

    async def handle(self, request):
        body = json.loads(request.content)
        continuation = {}
        if body["method"] == "initialize":
            value = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "test", "version": "1"},
            }
        elif body["method"] == "tools/list":
            value = {
                "tools": [
                    {"name": name, "inputSchema": {} if self.mismatch else contract.input_schema}
                    for name, contract in KNOWLEDGE_TOOL_CONTRACTS.items()
                ]
            }
        else:
            assert request.headers["authorization"] == "Bearer " + self.principal
            self.calls.append(
                {
                    "name": body["params"]["name"],
                    "query": body["params"]["arguments"].get("query"),
                    "wait": int(request.headers[KNOWLEDGE_DISPATCH_WAIT_HEADER]),
                    "deadline": int(request.headers["X-Knowledge-Deadline-Ms"]),
                }
            )
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                if len(self.calls) == 1:
                    self.started.set()
                    if self.block:
                        await self.release.wait()
                    if self.fail_first:
                        self.principal = "synthetic-continued-principal"
                        return httpx.Response(
                            self.fail_status,
                            json={
                                "error": "synthetic-private-detail",
                                "error_code": "knowledge_search_budget_exhausted"
                                if self.fail_status == 408
                                else "unknown-private-code",
                            },
                            headers={
                                KNOWLEDGE_CONTINUATION_HEADER: self.principal,
                                "cache-control": "no-store",
                            },
                        )
                await asyncio.sleep(self.delay)
                self.principal = "synthetic-continued-principal"
                continuation = {
                    KNOWLEDGE_CONTINUATION_HEADER: self.principal,
                    "cache-control": "no-store",
                }
                value = {
                    "content": [{"type": "text", "text": "synthetic-result"}],
                    "structuredContent": {"ok": True},
                    "isError": False,
                    "_meta": {
                        "enterprise-agent/mcp-call-id": "synthetic-call",
                        "unexpected": "omit",
                    },
                }
            finally:
                self.active -= 1
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": value}, headers=continuation
        )


def bridge(remote, *, omit="", **kwargs):
    return KnowledgeMcpBridge(
        sdk=load_claude_agent_sdk(),
        url="http://knowledge-mcp:9108/mcp",
        headers={"Authorization": "Bearer " + remote.principal},
        frozen={
            name: tool_schema_hash(contract.input_schema)
            for name, contract in KNOWLEDGE_TOOL_CONTRACTS.items()
            if name != omit
        },
        timeout=kwargs.pop("timeout", 2),
        transport=httpx.MockTransport(remote.handle),
        **kwargs,
    )


def args(query):
    return {"knowledge_base_id": "kb-synthetic", "query": query}


def test_sdk_mcp_parallel_calls_serialize_before_budget_and_continue_principal(monkeypatch, caplog):
    from app.python_runtime import knowledge_mcp_bridge

    # 每次计算 120ms，三次总耗时超过 200ms；等待不能消耗下一次的请求预算。
    monkeypatch.setattr(knowledge_mcp_bridge, "MAX_RETRIEVAL_SECONDS", 0.2)
    caplog.set_level(logging.DEBUG)

    async def run():
        remote = Remote()
        remote.delay = 0.12
        client = bridge(remote)
        try:
            await client.connect()
            async with InMemoryTransport(client.server["instance"]) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    assert {tool.name for tool in (await session.list_tools()).tools} == set(
                        KNOWLEDGE_TOOL_CONTRACTS
                    )
                    results = await asyncio.gather(
                        *(session.call_tool("knowledge_search", args(str(i))) for i in range(3))
                    )
                    assert all(not result.is_error for result in results)
                    assert all(
                        result.meta == {"enterprise-agent/mcp-call-id": "synthetic-call"}
                        for result in results
                    )
                    assert "principal" not in json.dumps([r.model_dump() for r in results])
            assert [t["tool"] for t in client.timings] == ["knowledge_search"] * 3
            assert client.timings[2]["dispatch_wait_ms"] >= 200
            assert all(
                t["remote_ms"] >= 100 and t["elapsed_ms"] >= t["remote_ms"] for t in client.timings
            )
            assert "principal" not in json.dumps(client.timings)
            assert remote.peak == 1
            assert [c["query"] for c in remote.calls] == ["0", "1", "2"]
            assert remote.calls[2]["wait"] >= 200
            assert (
                max(c["deadline"] for c in remote.calls) - min(c["deadline"] for c in remote.calls)
                <= 5
            )
        finally:
            await client.close()
        assert not client.headers and not client._pending

    asyncio.run(run())
    assert "synthetic-original-principal" not in caplog.text
    assert "synthetic-continued-principal" not in caplog.text


@pytest.mark.parametrize("stop", ["cancel_waiter", "job_cancel", "deadline", "close"])
def test_waiting_search_never_dispatches_after_cancel_or_deadline(stop):
    async def run():
        remote = Remote()
        remote.block = True
        cancellation = threading.Event()
        client = bridge(remote, cancellation_event=cancellation)
        try:
            await client.connect()
            first = asyncio.create_task(client.call_tool("knowledge_search", args("first")))
            await remote.started.wait()
            second = asyncio.create_task(client.call_tool("knowledge_search", args("second")))
            await asyncio.sleep(0.01)
            if stop == "cancel_waiter":
                second.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await second
                remote.release.set()
                assert not (await first).is_error
                assert not (await client.call_tool("knowledge_search", args("third"))).is_error
                assert [c["query"] for c in remote.calls] == ["first", "third"]
            else:
                if stop == "job_cancel":
                    cancellation.set()
                elif stop == "deadline":
                    client.deadline = time.monotonic()
                else:
                    await client.close()
                await asyncio.gather(first, second, return_exceptions=True)
                assert len(remote.calls) == 1 and remote.active == 0
        finally:
            remote.release.set()
            await client.close()
        assert not client._pending
        assert client.timings[1]["remote_ms"] is None
        assert client.timings[1]["dispatch_wait_ms"] >= 0

    asyncio.run(run())


@pytest.mark.parametrize("status", [408, 503])
def test_failed_call_releases_dispatch_slot_without_retry(status):
    async def run():
        remote = Remote()
        remote.fail_first = True
        remote.fail_status = status
        client = bridge(remote)
        try:
            await client.connect()
            first, second = await asyncio.gather(
                client.call_tool("knowledge_search", args("first")),
                client.call_tool("knowledge_search", args("second")),
            )
            assert first.is_error and not second.is_error
            assert all(t["remote_ms"] is not None for t in client.timings)
            assert len(remote.calls) == 2 and remote.peak == 1
            assert "synthetic-private-detail" not in str(first)
            assert first.structured_content["error_code"] == (
                "knowledge_search_budget_exhausted"
                if status == 408
                else "knowledge_mcp_unavailable"
            )
            assert "principal" not in str(first)
        finally:
            await client.close()

    asyncio.run(run())


def test_frozen_contract_and_invalid_arguments_never_dispatch():
    async def run():
        remote = Remote()
        remote.mismatch = True
        client = bridge(remote)
        with pytest.raises(NonRetryableExecutionError, match="Knowledge MCP preflight"):
            await client.connect()
        assert not remote.calls and not client.headers
        remote.mismatch = False
        client = bridge(remote)
        try:
            await client.connect()
            assert (await client.call_tool("unknown", {})).is_error
            assert (
                await client.call_tool(
                    "knowledge_search", {**args("test"), "access_mode": "offline"}
                )
            ).is_error
            assert not remote.calls
        finally:
            await client.close()

    asyncio.run(run())


async def reject_legacy_update(session, update, calls, mount):
    stale = update.copy()
    stale.pop("required_outcomes")
    denied = await session.call_tool("knowledge_svn_update", stale)
    assert denied.is_error and not calls
    assert not mount.answers.analyses


@pytest.mark.parametrize("poll", [False, True])
@pytest.mark.parametrize("mode", ["enabled", "disabled", "incomplete"])
def test_sdk_navigation_only_after_verified_grant(tmp_path, monkeypatch, poll, mode):
    from app.python_runtime.code_source_mount import CodeSourceMount
    from app.python_runtime import source_lookup
    from backend.tests.support.code_search_fixture import make_reader

    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "false" if mode == "disabled" else "true")
    reader = make_reader(tmp_path)
    scope = dict(environment="test", knowledge_base_id="kb")
    source = dict(source_id="synthetic-source", checkout_id="synthetic-checkout")
    grant = dict(reader.grant, **source, generation=1, capability_hash="f" * 64)
    mount = CodeSourceMount(
        root=tmp_path,
        capability=dict(contract="code-source-capability/v3", capability_hash="f" * 64),
        check=lambda _: grant.copy(),
    )
    mount.answers.searches["search"] = dict(
        **scope, **source, requested_revision=7, question="合成"
    )
    update = dict(
        **scope,
        **source,
        search_id="search",
        revision=7,
        request_key="test",
        reason="核验",
        required_outcomes=[" 撤回 ", "完成"],
    )
    operation = dict(**scope, operation_id="op")
    response = dict(state="running", analysis_id=grant["analysis_id"], svn_revision=7)
    calls = []

    async def rpc(method, params, **kwargs):
        calls.append(params["name"])
        return {"content": [], "structuredContent": response.copy()}

    async def run():
        client = bridge(
            Remote(),
            source_guard=mount,
            omit="knowledge_save_code_answer" if mode == "incomplete" else "",
        )
        monkeypatch.setattr(client, "_rpc", rpc)
        try:
            async with InMemoryTransport(client.server["instance"]) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    available = {t.name for t in (await session.list_tools()).tools}
                    assert (source_lookup.NAME in available) == (mode == "enabled")
                    await reject_legacy_update(session, update, calls, mount)
                    if poll:
                        waiting = await session.call_tool("knowledge_svn_update", update)
                        assert not waiting.is_error and len(waiting.content) == 1
                        assert mount.grant is None
                    response.update(state="succeeded", source_access=grant)
                    result = await session.call_tool(
                        "knowledge_get_source_operation" if poll else "knowledge_svn_update",
                        operation if poll else update,
                    )
                    assert not result.is_error and len(result.content) == 2
                    assert mount.answers.analyses[grant["analysis_id"]]["required_outcomes"] == [
                        "完成",
                        "撤回",
                    ]
                    assert json.loads(result.content[0].text) == result.structured_content
                    guide = result.content[1].text
                    assert "实际引用" in guide and "已知行段直接 Read" in guide
                    assert (source_lookup.SDK_NAME in guide) == (mode == "enabled")
                    await check_grant_hook(
                        mount, calls[-1], operation if poll else update, result, guide
                    )
                    assert len(calls) == len(client.timings) == 1 + int(poll)
                    response.update(state="failed", source_access=None)
                    failed = await session.call_tool("knowledge_get_source_operation", operation)
                    assert (
                        len(failed.content) == 1
                        and source_lookup.NAME not in failed.content[0].text
                    )
                    response.update(state="succeeded", source_access=dict(grant, revision=8))
                    denied = await session.call_tool("knowledge_get_source_operation", operation)
                    assert denied.is_error and source_lookup.NAME not in str(denied.content)
        finally:
            await client.close()

    asyncio.run(run())


async def check_grant_hook(mount, name, args, result, guide):
    # 实际 CLI 对含 structuredContent 的 MCP 结果只传递结构化正文。
    from app.python_runtime.mcp_config import _source_post_tool

    event = {
        "tool_name": "mcp__knowledge_mcp__" + name,
        "tool_input": args,
        "tool_response": result.content[0].text,
    }
    post = await _source_post_tool(mount, set(), event, "admission")
    assert post["hookSpecificOutput"]["additionalContext"] == guide
    assert await _source_post_tool(mount, set(), event, "replay") == {}


def test_svn_guide_examples_match_the_published_contract():
    from pathlib import Path
    from app.shared.knowledge_tool_errors import input_issues

    name = "knowledge_svn_update"
    schema = KNOWLEDGE_TOOL_CONTRACTS[name].input_schema
    assert "required_outcomes" in schema["required"]
    guide = Path("docs/svn-source-index.md").read_text()
    base = dict(
        environment="demo",
        knowledge_base_id="kb",
        source_id="src",
        checkout_id="checkout",
        revision=7,
        search_id="sid",
        reason="合成",
        request_key="key",
    )
    assert input_issues(name, base)
    for targets in [[], ["完成后的库存", "撤回后的库存"]]:
        field = {"required_outcomes": targets}
        assert json.dumps(field, ensure_ascii=False, separators=(",", ":")) in guide
        assert not input_issues(name, {**base, **field})
