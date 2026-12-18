from __future__ import annotations

import json
from pathlib import Path
from dataclasses import replace

import pytest

from app.modules.agent.domain.runtime import AgentExecutionContext, McpRuntimeBinding
from app.python_runtime.job_sandbox import JobSandboxManager
from app.python_runtime.run_audit import (
    RunAuditRecorder,
    decode_audit_chunks,
    encode_audit_chunks,
)


def _context(marker: str) -> AgentExecutionContext:
    return AgentExecutionContext(
        system_role=f"system::{marker}",
        business_instructions=f"business::{marker}",
        safety_rules=["safe"],
        user_question=f"user::{marker}",
        project_code="default",
        allowed_tools=[],
        tool_restrictions=["governed"],
        skills={"audit-skill": f"skill::{marker}"},
        retrieved_context={
            "session": f"session::{marker}",
            "file": f"file::{marker}",
        },
        conversation_summary=f"conversation::{marker}",
        model="claude-test",
        publication_id="publication-1",
        application_publication_id="application-publication-1",
        runtime_protocol_version="1.5",
        effective_tool_names=("mcp__example__lookup",),
        mcp_bindings=(
            McpRuntimeBinding(
                server_code="example",
                tool_name="lookup",
                required_scope="mcp:example:lookup:invoke",
                tool_schema_hash="a" * 64,
            ),
        ),
    )


def test_code_tool_audit_keeps_denial_and_pending_status_without_source_bodies(tmp_path):
    context = replace(_context("synthetic"), retrieved_context={"code_source": {"job_id": "job"}})
    recorder = RunAuditRecorder(
        context, system_prompt="synthetic", raw_api_dir=tmp_path, permission_snapshot={}
    )
    recorder.observe_code_tool_events(
        [
            {
                "tool_call_id": "read-1",
                "tool_name": "Read",
                "status": "STARTED",
                "request_payload": {"file_path": "DO_NOT_COPY/private.cpp"},
            },
            {
                "tool_call_id": "read-1",
                "tool_name": "Read",
                "status": "DENIED",
                "error_code": "CODE_SOURCE_SENSITIVE",
                "response_summary": {"text": "DO_NOT_COPY"},
                "source_metrics": {
                    "duration_ms": 42,
                    "scan_bytes": -1,
                    "pattern": "DO_NOT_COPY",
                    "pattern_kind": 2,
                    "pattern_fallback": 1,
                    "broad_hint": 1,
                    "symbol_hint": 1,
                    "read_lines": 40,
                    "overlap_lines": 2,
                    "covered_locations": 0,
                    "located_lines": "DO_NOT_COPY",
                    "suggested_reads": True,
                },
            },
            {
                "tool_call_id": "glob-2",
                "tool_name": "Glob",
                "status": "STARTED",
                "request_payload": {"pattern": "DO_NOT_COPY"},
            },
        ]
    )
    audit = recorder.finalize(status="FAILED")
    assert [(item["tool_name"], item["status"]) for item in audit["tool_executions"]] == [
        ("Read", "DENIED"),
        ("Glob", "STARTED"),
    ]
    assert audit["tool_executions"][0]["error_code"] == "CODE_SOURCE_SENSITIVE"
    assert audit["tool_executions"][0]["source_metrics"] == {
        "duration_ms": 42,
        "pattern_kind": 2,
        "pattern_fallback": 1,
        "broad_hint": 1,
        "symbol_hint": 1,
        "read_lines": 40,
        "overlap_lines": 2,
        "covered_locations": 0,
    }
    assert "started_at" in audit["tool_executions"][0]
    assert "source_metrics" not in audit["tool_executions"][1]
    assert audit["summary"]["tool_call_count"] == 2
    assert "DO_NOT_COPY" not in json.dumps(audit)
    assert audit["sdk_messages"] == []


@pytest.mark.parametrize("shape", ["flat", "nested", "sdk"])
def test_extraction_init_projects_observed_metadata_without_message_body(tmp_path, shape):
    from claude_agent_sdk import SystemMessage
    from app.python_runtime.claude_client import _permission_snapshot

    context = replace(_context("synthetic"), retrieved_context={"code_source": {"job_id": "job"}})
    permissions = _permission_snapshot(context)
    assert permissions["sdk_version"] != "unknown"
    assert permissions["cli_version"] not in {"unknown", "unavailable"}
    recorder = RunAuditRecorder(
        context, system_prompt="synthetic", raw_api_dir=tmp_path, permission_snapshot=permissions
    )
    data = {
        "tools": ["Read", "Glob", "Grep", "Write", "Edit", "UnexpectedTool"],
        "skills": ["bundled-skill"],
        "mcp_servers": [{"name": "unexpected-mcp", "status": "connected", "token": "DO_NOT_COPY"}],
        "cwd": "/DO_NOT_COPY/private",
        "apiKeySource": "DO_NOT_COPY",
        "system_prompt": "DO_NOT_COPY source code",
        "extra": {"body": "DO_NOT_COPY"},
    }
    message = (
        SystemMessage(subtype="init", data=data)
        if shape == "sdk"
        else {
            "type": "system",
            "subtype": "init",
            **({"data": data} if shape == "nested" else data),
        }
    )
    recorder.observe_message(message)
    result = recorder.finalize(status="SUCCEEDED")
    snapshot = result["init_snapshot"]
    assert snapshot["data"] == {
        "tools": data["tools"],
        "skills": ["bundled-skill"],
        "mcp_servers": [{"name": "unexpected-mcp", "status": "connected"}],
        "metadata_complete": True,
    }
    assert snapshot["sdk_version"] == permissions["sdk_version"]
    assert snapshot["cli_version"] == permissions["cli_version"]
    assert result["summary"]["registered_tool_count"] == 6
    assert result["sdk_messages"] == result["api_requests"] == result["api_responses"] == []
    assert "DO_NOT_COPY" not in json.dumps(result)
    digest, chunks = encode_audit_chunks(result)
    # The existing invocation transport must preserve the restricted init snapshot.
    restored = decode_audit_chunks(chunks, expected_sha256=digest, expected_count=len(chunks))
    assert restored["init_snapshot"] == snapshot


def test_extraction_init_is_bounded_and_does_not_invent_missing_lists(tmp_path):
    context = replace(_context("synthetic"), retrieved_context={"code_source": {"job_id": "job"}})
    recorder = RunAuditRecorder(
        context, system_prompt="synthetic", raw_api_dir=tmp_path, permission_snapshot={}
    )
    assert recorder.audit["init_snapshot"] == {}
    recorder.observe_message({"type": "system", "subtype": "init", "data": {}})
    assert recorder.audit["init_snapshot"]["data"] == {
        "tools": None,
        "skills": None,
        "mcp_servers": None,
        "metadata_complete": False,
    }
    recorder.observe_message(
        {
            "type": "system",
            "subtype": "init",
            "data": {
                "tools": ["Read"] * 300,
                "skills": ["safe-skill", "/private/path", "DO_NOT_COPY secret", {}, "x" * 129],
                "mcp_servers": [
                    {"name": "safe", "status": "DO_NOT_COPY"},
                    {"name": "/DO_NOT_COPY", "status": "connected"},
                ],
            },
        }
    )
    snapshot = recorder.audit["init_snapshot"]
    assert len(snapshot["data"]["tools"]) == 256
    assert snapshot["data"]["skills"] == ["safe-skill"]
    assert snapshot["data"]["mcp_servers"] == [{"name": "safe", "status": "unknown"}]
    assert snapshot["data"]["metadata_complete"] is False
    assert "DO_NOT_COPY" not in json.dumps(snapshot)


def test_recorder_keeps_complete_model_visible_content_and_raw_bodies(
    tmp_path: Path,
) -> None:
    marker = "secret-like-business-text::api_key=kept-because-model-visible"
    raw_dir = tmp_path / "raw-api"
    raw_dir.mkdir()
    (raw_dir / "001.request.json").write_text(
        json.dumps(
            {
                "system": f"raw-system::{marker}",
                "messages": [{"role": "user", "content": marker}],
                "tools": [
                    {
                        "name": "mcp__example__lookup",
                        "input_schema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (raw_dir / "001.response.json").write_text(
        json.dumps({"content": [{"type": "text", "text": marker}]}),
        encoding="utf-8",
    )
    recorder = RunAuditRecorder(
        _context(marker),
        system_prompt=f"built-system::{marker}",
        raw_api_dir=raw_dir,
        permission_snapshot={"allowed_tools": ["mcp__example__lookup"]},
    )
    recorder.observe_message(
        {
            "type": "system",
            "subtype": "init",
            "data": {"tools": ["mcp__example__lookup"]},
        }
    )
    recorder.observe_message(
        {
            "type": "assistant",
            "message": {
                "id": "message-1",
                "model": "claude-test",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cache_creation_input_tokens": 10,
                    "cache_read_input_tokens": 30,
                },
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool-1",
                        "name": "mcp__example__lookup",
                        "input": {"query": marker},
                    }
                ],
            },
        }
    )
    recorder.observe_message(
        {
            "type": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "tool-1",
                    "content": f"tool-result::{marker}",
                }
            ],
        }
    )
    recorder.observe_message(
        {
            "type": "result",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 20,
                "cache_creation_input_tokens": 10,
                "cache_read_input_tokens": 30,
            },
            "total_cost_usd": 0.123,
            "num_turns": 1,
        }
    )

    audit = recorder.finalize(status="SUCCEEDED", final_answer=marker)

    serialized = json.dumps(audit, ensure_ascii=False)
    assert marker in serialized
    assert audit["system_prompt"] == f"built-system::{marker}"
    assert all("rendered_text" not in item for item in audit["context_manifest"]["sources"])
    session_source = next(
        item
        for item in audit["context_manifest"]["sources"]
        if item["source_type"] == "retrieved_context" and item["name"] == "session"
    )
    assert session_source["content"] == f"session::{marker}"
    assert session_source["character_count"] == len(f"session::{marker}")
    assert audit["api_requests"][0]["body"]["messages"][0]["content"] == marker
    assert audit["api_responses"][0]["body"]["content"][0]["text"] == marker
    assert audit["tool_executions"][0]["input"]["query"] == marker
    assert audit["tool_executions"][0]["output"] == f"tool-result::{marker}"
    assert audit["summary"] == {
        "model_request_count": 1,
        "max_request_context_tokens": 140,
        "cumulative_input_tokens": 100,
        "cumulative_output_tokens": 20,
        "cache_creation_input_tokens": 10,
        "cache_read_input_tokens": 30,
        "total_cost_usd": 0.123,
        "registered_tool_count": 1,
        "max_loaded_tool_count": 1,
        "auto_approved_tool_count": 1,
        "tool_call_count": 1,
        "distinct_tool_count": 1,
    }
    assert any(
        item.get("source") == "raw_api_request"
        and item["definition"]["input_schema"]["properties"]["query"] == {"type": "string"}
        for item in audit["tool_definitions"]
    )


def test_recorder_drains_completed_raw_api_files_within_tmp_budget(
    tmp_path: Path,
) -> None:
    sandbox = JobSandboxManager(tmp_path / "sandboxes").create("job-audit-budget")
    try:
        raw_dir = sandbox.path / "tmp" / "raw-api"
        raw_dir.mkdir(parents=True)
        recorder = RunAuditRecorder(
            _context("budget"),
            system_prompt="built-system::budget",
            raw_api_dir=raw_dir,
            permission_snapshot={"allowed_tools": []},
        )

        for index in range(10):
            (raw_dir / "current.request.json").write_text(
                json.dumps({"messages": [{"index": index}], "tools": []}),
                encoding="utf-8",
            )
            (raw_dir / "current.response.json").write_text(
                json.dumps({"content": [{"index": index}]}),
                encoding="utf-8",
            )
            recorder.observe_message(
                {"type": "system", "subtype": "progress", "data": {"index": index}}
            )
            sandbox.assert_within_limits()

        assert list(raw_dir.rglob("*.json")) == []
        audit = recorder.finalize(status="SUCCEEDED")
        assert len(audit["api_requests"]) == 10
        assert len(audit["api_responses"]) == 10
        assert len(audit["usage"]["raw_api_request_metrics"]) == 10
        assert audit["summary"]["model_request_count"] == 10
    finally:
        sandbox.cleanup()


def test_audit_chunks_round_trip_complete_unicode_and_detect_tampering() -> None:
    audit = {
        "system_prompt": "完整提示词" * 20_000,
        "tool_executions": [{"output": "完整工具结果" * 10_000}],
    }

    digest, chunks = encode_audit_chunks(audit)

    assert len(chunks) > 1
    assert (
        decode_audit_chunks(
            chunks,
            expected_sha256=digest,
            expected_count=len(chunks),
        )
        == audit
    )

    tampered = [dict(item) for item in chunks]
    tampered[0]["content"] = tampered[0]["content"][:-4] + "AAAA"
    with pytest.raises(ValueError, match="digest"):
        decode_audit_chunks(
            tampered,
            expected_sha256=digest,
            expected_count=len(tampered),
        )


def test_long_tool_history_projects_every_terminal_event():
    from app.python_runtime.tool_policy import normalize_tool_events

    events = [
        {"tool_call_id": f"t-{i}", "tool_name": "Grep", "status": status, "duration_ms": i}
        for i in range(500)
        for status in ("STARTED", "SUCCEEDED")
    ]
    result = normalize_tool_events(events, {"protocol_version": "1.5"})
    assert len(result) == 1000
    assert result[-1]["status"] == "SUCCEEDED" and result[-1]["duration_ms"] == 499


def test_stream_usage_updates_single_model_call_without_partial_text(tmp_path):
    from app.python_runtime.sdk_event_normalizer import SdkEventNormalizer

    audit = SdkEventNormalizer()
    recorder = RunAuditRecorder(
        replace(_context("synthetic"), retrieved_context={"code_source": {"job_id": "job"}}),
        system_prompt="synthetic",
        raw_api_dir=tmp_path,
        permission_snapshot={},
    )
    recorder.response_usage = audit.response_usage

    def stream(event, **extra):
        audit.consume({"type": "stream_event", "event": event, **extra})

    stream({"type": "message_start", "message": {"id": "msg1", "usage": {"input_tokens": 11}}})
    for n in (0, 3):
        message = {"type": "assistant", "message": {"id": "msg1", "usage": {"output_tokens": n}}}
        audit.consume(message)
        recorder.observe_message(message)
    stream({"type": "content_block_delta", "delta": {"text": "DO_NOT_COPY"}})
    stream({"type": "message_delta", "usage": {"output_tokens": 9}})
    stream({"type": "message_delta", "usage": {"output_tokens": 100}}, parent_tool_use_id="child")
    stream({"type": "message_stop"})
    stream({"type": "message_delta", "usage": {"output_tokens": 99}})
    data = recorder.finalize(status="SUCCEEDED")
    assert len(audit.events) == len(data["model_requests"]) == 1
    for usage in (audit.events[0]["payload"]["usage"], data["model_requests"][0]["usage"]):
        assert usage["output_tokens"] == 9 and usage["input_tokens"] == 11
    assert "DO_NOT_COPY" not in str(data)


def test_directory_feedback_is_correlated_to_observed_not_charged_turns(tmp_path):
    import asyncio
    from app.modules.agent.domain.runtime import ToolCallBudget
    from app.python_runtime.turn_budget import TurnBudget
    from app.python_runtime.code_source_mount import CodeSourceMount
    from backend.tests.support.code_search_fixture import make_reader
    from backend.tests.test_code_source_search import source_hooks
    from backend.tests.test_runtime_turn_budget import message

    reader = make_reader(tmp_path / "source")
    sandbox = JobSandboxManager(tmp_path / "sandbox").create("job")
    mount = CodeSourceMount(
        root=reader.root.parent, capability={}, check=lambda _: reader.grant.copy()
    )
    mount.reader, mount.grant = reader, reader.grant
    sandbox.source_mount = mount
    turns, budget = TurnBudget(10, 20, ("Glob", "Grep", "Read")), ToolCallBudget(20)
    hooks = source_hooks(sandbox, budget, turns)

    async def run():
        turns.observe(message("t1", ("a", "Glob"), ("b", "Glob")))
        bad = {"tool_name": "Glob", "tool_input": {"pattern": "DO_NOT_COPY"}}
        for call in ("a", "b", "c"):
            if call == "c":
                turns.observe(message("t2", ("c", "Glob")))
            response = await hooks["PreToolUse"](bad, call, None)
            assert ("停止原样重试" in str(response)) == (call == "c")
        turns.observe(message("t3", ("d", "Glob")))
        good = {"tool_name": "Glob", "tool_input": {"path": "source/src", "pattern": "*.cpp"}}
        await hooks["PreToolUse"](good, "d", None)
        await hooks["PostToolUse"]({**good, "tool_response": {"filenames": []}}, "d", None)
        turns.observe({"type": "result"})
        assert turns.snapshot()["observed"] == 3 and turns.charged == 0 and budget.attempted == 4
        stats = mount.navigation_metrics
        assert stats["glob_directory_denials"] == 3
        assert stats["glob_same_turn_denials"] == stats["glob_later_repeat"] == 1
        assert stats["glob_later_corrected"] == 1
        mount.navigation_guide(symbols=True)
        assert stats["symbol_guides"] == 1 and mount.symbol_metrics["calls"] == 0
        assert all(type(value) is int and value >= 0 for value in stats.values())
        assert "DO_NOT_COPY" not in str(stats) and "source/src" not in str(stats)

    try:
        asyncio.run(run())
    finally:
        sandbox.cleanup()


def test_repeated_read_metrics_derived_only_from_completed_reads(tmp_path):
    context = replace(_context("test"), retrieved_context={"code_source": {"job_id": "job"}})
    recorder = RunAuditRecorder(
        context, system_prompt="test", raw_api_dir=tmp_path, permission_snapshot={}
    )
    recorder.observe_code_tool_events(
        [
            {
                "tool_call_id": f"r{n}",
                "tool_name": "Read",
                "status": status,
                "source_metrics": dict(
                    read_lines=4,
                    overlap_lines=overlap,
                    full_overlap="DO_NOT_COPY",
                    path="DO_NOT_COPY",
                    evidence_id="DO_NOT_COPY",
                ),
            }
            for n, (status, overlap) in enumerate(
                [("SUCCEEDED", 4), ("SUCCEEDED", 1), ("FAILED", 4)]
            )
        ]
    )
    audit = recorder.finalize(status="SUCCEEDED")
    assert [r["source_metrics"].get("full_overlap") for r in audit["tool_executions"]] == [
        1,
        0,
        None,
    ]
    assert "DO_NOT_COPY" not in json.dumps(audit)


def test_outcome_repair_audit_contains_only_host_counters(tmp_path):
    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
    from app.python_runtime.code_answer_finalization import CodeAnswerFinalization
    from backend.tests.test_code_answer_finalization import search_code
    from backend.tests.test_knowledge_save_diagnostics import save_args

    context = replace(_context("synthetic"), retrieved_context={"code_source": {"job_id": "job"}})
    recorder = RunAuditRecorder(
        context, system_prompt="test", raw_api_dir=tmp_path, permission_snapshot={}
    )
    state = CodeAnswerFinalization()
    recorder.audit["usage"]["source_coverage"] = state.coverage_metrics
    search = search_code(state)
    args = {**search, "revision": 100, "required_outcomes": ["DO_NOT_COPY"]}
    state.observe(
        "knowledge_svn_update", args, dict(state="queued", analysis_id="analysis", svn_revision=100)
    )
    save = save_args()
    with pytest.raises(CodeKnowledgeError, match="CODE_OUTCOME_COVERAGE_MISSING"):
        state.check_coverage(save)
    save["result"]["coverage"] = {"outcome_claims": {"DO_NOT_COPY": "rule"}}
    state.check_coverage(save)
    audit = recorder.finalize(status="SUCCEEDED")
    assert audit["usage"]["source_coverage"] == dict(
        required=1, missing=1, corrections=1, corrected=1, rejected=1
    )
    assert "DO_NOT_COPY" not in json.dumps(audit)


def test_source_filter_and_terminal_audit_are_safe(tmp_path):
    from app.python_runtime.code_source_mount import CodeSourceMount

    recorder = RunAuditRecorder(
        replace(_context("synthetic"), retrieved_context={"code_source": {"job_id": "job"}}),
        system_prompt="test",
        raw_api_dir=tmp_path,
        permission_snapshot={},
    )
    mount = CodeSourceMount(root=tmp_path, capability={}, check=lambda _: {})
    recorder.audit["usage"]["source_termination"] = mount.termination
    mount.terminate("CODE_CHECKOUT_DIRTY", "source")
    mount.terminate("DO_NOT_COPY", "grant")
    recorder.observe_code_tool_events(
        [
            dict(
                tool_call_id="lookup",
                tool_name="Grep",
                status="SUCCEEDED",
                source_metrics=dict(
                    pair_considered=1, pair_used=1, output_truncated=0, query="DO_NOT_COPY"
                ),
            )
        ]
    )
    assert recorder.audit["usage"]["source_termination"]["reason"] == "CODE_CHECKOUT_DIRTY"
    assert recorder.audit["tool_executions"][0]["source_metrics"]["pair_used"] == 1
    assert "DO_NOT_COPY" not in json.dumps(recorder.audit)
