"""Question binding, bounded Stop hooks and durable save failures with synthetic evidence."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
import threading

import pytest

from app.modules.agent.domain.runtime import ToolCallBudget, AgentExecutionContext, AgentRunRequest
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure.code_checkout_store import json_value
from app.modules.knowledge.infrastructure.code_save_outcome import record_save_outcomes
from app.python_runtime.code_answer_finalization import CodeAnswerFinalization
from app.python_runtime.code_source_mount import CodeSourceMount
from app.python_runtime.claude_client import (
    _code_save_fallback,
    load_claude_agent_sdk,
    ClaudeSdkClient,
    ClaudeSdk,
    _LocalExecutionTimeout,
)
from app.python_runtime.job_sandbox import JobSandboxManager
from app.python_runtime.mcp_config import _code_source_hook_options
from app.python_runtime.turn_budget import TurnBudget
from backend.tests.test_code_answer_store import prepared, workspace as workspace_fixture
from backend.tests.test_knowledge_runtime_dispatch import Remote, bridge
from backend.tests.test_knowledge_save_diagnostics import save_args
from backend.tests.support.runtime import test_settings as build_settings
from app.shared.exceptions import NonRetryableExecutionError, DiagnosticLoopExhausted
from app.modules.mcp_audit import McpAuditCoordinator, McpAuditContext

workspace = workspace_fixture


def search_code(state, *, question="Synthetic code question", base="kb-synthetic"):
    search = dict(
        source_kind="code",
        search_id="search",
        environment="test",
        knowledge_base_id=base,
        source_id="source",
        checkout_id="checkout",
        requested_revision=100,
    )
    state.observe("knowledge_search", {"query": question}, search)
    return search


def bind(state, analysis="analysis", *, question="Synthetic code question", base="kb-synthetic"):
    search = search_code(state, question=question, base=base)
    update = {
        k: search[k] for k in ("environment", "knowledge_base_id", "source_id", "checkout_id")
    }
    update.update(search_id="search", revision=100, required_outcomes=[])
    state.prepare("knowledge_svn_update", update)
    state.observe(
        "knowledge_svn_update",
        update,
        {
            "analysis_id": analysis,
            "svn_revision": 100,
            "state": "queued",
        },
    )
    return update


def test_workspace_file_mistakes_do_not_start_source_investigation(tmp_path):
    from app.python_runtime.tool_policy import normalize_tool_events

    sandbox = JobSandboxManager(tmp_path / "sandboxes").create("mixed-job")
    sources = tmp_path / "sources"
    sources.mkdir()
    mount = CodeSourceMount(root=sources, capability={}, check=lambda _: {})
    sandbox.source_mount = mount
    context = SimpleNamespace(
        timeout_seconds=300,
        effective_tool_names=("Glob", "Grep", "Read"),
        mcp_bindings=(SimpleNamespace(server_code="file-service"),),
    )
    hooks = _code_source_hook_options(
        load_claude_agent_sdk(), sandbox, context, ToolCallBudget(20)
    )["hooks"]
    before = hooks["PreToolUse"][0].hooks[0]

    async def run():
        for index, (tool, args, code) in enumerate(
            [
                ("Glob", {"pattern": "**/*.md"}, "sandbox_path_invalid"),
                ("Grep", {"pattern": "private", "path": "."}, "sandbox_path_invalid"),
                ("Grep", {"pattern": "private", "path": "inputs"}, "sandbox_file_type_denied"),
                ("Read", {"file_path": str(sandbox.path / "private.md")}, "sandbox_path_invalid"),
                ("Read", {"file_path": "inputs/private.md"}, "sandbox_entry_missing"),
                ("Read", {"file_path": "../private.md"}, "sandbox_path_invalid"),
            ]
        ):
            call_id = f"file-{index}"
            result = await before({"tool_name": tool, "tool_input": args}, call_id, None)
            decision = result["hookSpecificOutput"]
            assert decision["permissionDecision"] == "deny"
            assert code in decision["permissionDecisionReason"]
            events = [{"tool_name": tool, "tool_call_id": call_id, "status": "FAILED"}]
            mount.apply_denials(events)
            event = normalize_tool_events(
                events, request={"protocol_version": "1.5", "mcp_servers": []}
            )[0]
            assert event["status"] == "DENIED" and event["failure"]["code"] == code
            assert "relative_path" in event["failure"]["safe_message"]
            assert "private" not in str((decision, event))
            assert "knowledge_" not in str((decision, event))
        assert not mount.pending and not mount.evidence
        assert mount.answers.qualify("合成附件摘要") == "合成附件摘要"
        search_code(mount.answers)
        denial = await before(
            {"tool_name": "Glob", "tool_input": {"pattern": "*.cpp"}}, "src", None
        )
        assert "CODE_READ_GRANT_REQUIRED" in str(denial)
        assert "未能核验" in mount.answers.qualify("合成代码结论")

    try:
        asyncio.run(run())
    finally:
        sandbox.cleanup()


@pytest.mark.parametrize("path", [None, ".", "src", "source/src", "sandbox", "alias"])
def test_ungranted_investigation_is_denied_and_corrected_once(tmp_path, path):
    sandbox = JobSandboxManager(tmp_path / "sandboxes").create("recover-test")
    mount = CodeSourceMount(root=tmp_path, capability={}, check=lambda _: {})
    sandbox.source_mount = mount
    search_code(mount.answers)
    context = SimpleNamespace(
        timeout_seconds=300, effective_tool_names=("Glob", "Grep", "Read"), mcp_bindings=()
    )
    budget = ToolCallBudget(12)
    hooks = _code_source_hook_options(load_claude_agent_sdk(), sandbox, context, budget)["hooks"]
    before = hooks["PreToolUse"][0].hooks[0]
    stop = hooks["Stop"][0].hooks[0]
    if path == "sandbox":
        path = str(sandbox.path)
    if path == "alias":
        path = str(sandbox.path / "source")
    args = {"pattern": "private-pattern"}
    if path is not None:
        args["path"] = path

    async def run():
        for tool in ("Glob", "Grep"):
            result = await before({"tool_name": tool, "tool_input": args}, tool, None)
            output = result["hookSpecificOutput"]
            assert output["permissionDecision"] == "deny"
            assert "CODE_READ_GRANT_REQUIRED" in output["permissionDecisionReason"]
            assert "knowledge_get_source_operation" in str(output)
            assert "private-pattern" not in str(output)
        assert budget.attempted == 2 and not mount.pending and not mount.evidence
        # Another search changes neither the grant nor the evidence.
        search_code(mount.answers)
        event = {"last_assistant_message": "合成结论"}
        assert await stop({**event, "stop_hook_active": True}, None, None) == {}
        recovery = await stop(event, None, None)
        assert recovery["decision"] == "block"
        assert "knowledge_get_code_answer" in recovery["reason"]
        assert "knowledge_svn_update" in recovery["reason"]
        assert await stop(event, None, None) == {}
        answer = mount.answers.qualify("合成结论")
        assert "未能核验" in answer and answer.endswith("合成结论")
        assert _code_save_fallback(sandbox, None, budget_failed=True) == answer
        assert mount.answers.qualify(answer) == answer
        bind(mount.answers)
        assert "未能核验" in mount.answers.qualify("合成结论")
        mount.answers.verified_read("analysis")
        assert mount.answers.qualify("合成结论") == "合成结论"
        mount.grant = {"analysis_id": "analysis"}
        assert "knowledge_save_code_answer" in (await stop(event, None, None))["reason"]

    try:
        asyncio.run(run())
    finally:
        sandbox.cleanup()


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "different_version",
        "hint",
        "other_environment",
        "other_source",
        "missing_ref",
        "summary",
        "other_search",
    ],
)
def test_only_observed_exact_full_answer_with_citation_satisfies_denied_scope(case):
    state = CodeAnswerFinalization()
    value = search_code(state)
    state.missing_grant()
    value.update(
        content_scope="full_answer",
        support_status="supported",
        match_kind="exact",
        requires_verification=False,
        svn_revision=100,
        matched_revision=100,
        document_id="doc",
        revision_id="rev",
    )
    value.update(
        {
            "different_version": {"matched_revision": 101},
            "hint": {"match_kind": "higher_revision_hint", "requires_verification": True},
            "other_environment": {"environment": "different"},
            "other_source": {"source_id": "other"},
            "summary": {"content_scope": "matched_chunks_with_conditions"},
            "other_search": {"search_id": "unbound"},
        }.get(case, {})
    )
    state.observe("knowledge_get_code_answer", {}, value)
    answer = "合成结论" + ("" if case == "missing_ref" else "\n<!-- code-answer:doc@rev -->")
    assert (state.qualify(answer) == answer) == (case == "ok")
    assert bool(state.stop(None, budget_available=True, answer=answer)) == (case != "ok")


@pytest.mark.parametrize("blocked", ["budget", "terminal", "submitted", "no_code_search"])
def test_denied_recovery_never_restarts_failed_or_submitted_update(blocked):
    state = CodeAnswerFinalization()
    if blocked != "no_code_search":
        search_code(state)
    state.missing_grant()
    if blocked == "submitted":
        bind(state)
    if blocked == "terminal":
        state.failed("knowledge_authorization_changed")
    assert not state.stop(None, budget_available=blocked != "budget", answer="合成回答")
    assert ("未能核验" in state.qualify("合成回答")) == (blocked != "no_code_search")


def test_rephrased_save_uses_bound_question_and_keeps_server_evidence_gate(workspace):
    _, store, _, _ = workspace
    ctx, analysis, result = prepared(workspace)
    state = CodeAnswerFinalization()
    bind(state, analysis["id"], base="code-kb")
    arguments = dict(
        analysis_id=analysis["id"],
        environment="test",
        knowledge_base_id="code-kb",
        question="A paraphrased title",
    )
    with pytest.raises(CodeKnowledgeError, match="CODE_QUESTION_MISMATCH"):
        store.save(
            ctx,
            analysis["id"],
            question=arguments["question"],
            result=result,
            visibility_scope={"paths": ["set_server"]},
            request_key="save",
        )
    state.prepare("knowledge_save_code_answer", arguments)
    invalid = deepcopy(result)
    invalid["claims"][0]["evidence_ids"] = ["unobserved"]
    with pytest.raises(CodeKnowledgeError, match="CODE_EVIDENCE_UNVERIFIED"):
        store.save(
            ctx,
            analysis["id"],
            question=arguments["question"],
            result=invalid,
            visibility_scope={"paths": ["set_server"]},
            request_key="save",
        )
    first = store.save(
        ctx,
        analysis["id"],
        question=arguments["question"],
        result=result,
        visibility_scope={"paths": ["set_server"]},
        request_key="save",
    )
    arguments["question"] = "Another paraphrase during replay"
    state.prepare("knowledge_save_code_answer", arguments)
    replay = store.save(
        ctx,
        analysis["id"],
        question=arguments["question"],
        result=result,
        visibility_scope={"paths": ["set_server"]},
        request_key="save",
    )
    assert replay == first and first["index_state"] == "pending"
    assert len(store.db.execute(f"SELECT id FROM {store.t('code_index_task')}")) == 1


def test_unbound_other_analysis_or_changed_scope_never_substitutes_a_question():
    state = CodeAnswerFinalization()
    args = save_args()
    with pytest.raises(CodeKnowledgeError, match="CODE_SUCCESSFUL_SEARCH_REQUIRED"):
        state.prepare("knowledge_save_code_answer", args)
    update = bind(state)
    for field, value in (("environment", "other"), ("revision", 101), ("search_id", "missing")):
        with pytest.raises(CodeKnowledgeError):
            state.prepare("knowledge_svn_update", {**update, field: value})
    with pytest.raises(CodeKnowledgeError):
        state.prepare("knowledge_save_code_answer", {**args, "analysis_id": "other"})
    with pytest.raises(CodeKnowledgeError, match="CODE_ANALYSIS_MISMATCH"):
        state.prepare("knowledge_save_code_answer", {**args, "knowledge_base_id": "other"})


def test_bridge_canonicalizes_actual_wire_request_without_mutating_model_input(tmp_path):
    async def run():
        mount = CodeSourceMount(
            root=tmp_path, capability={}, check=lambda _: {"state": "validating"}
        )
        bind(mount.answers)
        mount.grant = {"analysis_id": "analysis"}
        client = bridge(Remote(), source_guard=mount)
        sent = []

        async def rpc(method, params, **kwargs):
            sent.append(deepcopy(params["arguments"]))
            return {
                "content": [],
                "structuredContent": {
                    "analysis_id": "analysis",
                    "saved": True,
                    "support_status": "partial",
                },
                "isError": False,
            }

        client._rpc = rpc
        original = save_args()
        original["question"] = "模型重新组织的问题"
        try:
            assert not (await client.call_tool("knowledge_save_code_answer", original)).is_error
            assert sent[0]["question"] == "Synthetic code question"
            assert original["question"] == "模型重新组织的问题"
            assert mount.grant is None and mount.saved_analysis_id == "analysis"
            assert not (await client.call_tool("knowledge_save_code_answer", original)).is_error
            assert sent[0] == sent[1]
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("blocked", [None, "tools", "turns", "auth", "already_saved", "recursive"])
def test_real_sdk_stop_hook_is_once_and_respects_budget_and_save_state(tmp_path, blocked):
    sandbox = JobSandboxManager(tmp_path / "sandboxes").create("stop-test")
    mount = CodeSourceMount(root=tmp_path, capability={}, check=lambda _: {})
    bind(mount.answers)
    mount.grant = {"analysis_id": "analysis"}
    sandbox.source_mount = mount
    context = SimpleNamespace(
        timeout_seconds=300,
        effective_tool_names=("Read", "Glob", "Grep"),
        mcp_bindings=(),
    )
    tools, turns = ToolCallBudget(10), TurnBudget(10, 10, context.effective_tool_names)
    if blocked == "tools":
        tools.attempted = 10
    elif blocked == "turns":
        turns.charged = 8
    elif blocked == "auth":
        mount.answers.failed("knowledge_principal_refresh_failed")
    elif blocked == "already_saved":
        mount.grant = None
    options = _code_source_hook_options(load_claude_agent_sdk(), sandbox, context, tools, turns)
    stop = options["hooks"]["Stop"][0].hooks[0]
    event = {
        "last_assistant_message": "已核验的业务回答",
        "stop_hook_active": blocked == "recursive",
    }
    try:
        first = asyncio.run(stop(event, None, None))
        assert (first.get("decision") == "block") == (blocked is None)
        assert asyncio.run(stop(event, None, None)) == {}
        if blocked is None:
            assert "coverage.outcome_claims" in first["reason"]
            assert _code_save_fallback(sandbox, None, budget_failed=True) == "已核验的业务回答"
            cancelled = threading.Event()
            cancelled.set()
            assert _code_save_fallback(sandbox, cancelled, budget_failed=True) == ""
        assert _code_save_fallback(sandbox, None, budget_failed=False) == ""
    finally:
        sandbox.cleanup()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("missing", "not_attempted"),
        ("failure", "failed"),
        ("partial", "saved_partial"),
        ("supported", "saved"),
    ],
)
def test_persisted_save_outcome_is_independent_of_index_tasks(workspace, case, expected):
    _, store, _, _ = workspace
    ctx, analysis, result = prepared(workspace)
    if case == "failure":
        audit = McpAuditCoordinator(store.db, max_payload_bytes=16384)
        handle = audit.begin(
            McpAuditContext(
                correlation_id=ctx.job_id,
                job_id=ctx.job_id,
                session_id=store.db.execute_one(
                    "SELECT session_id FROM agent_job WHERE id=?", (ctx.job_id,)
                )["session_id"],
                invocation_id=ctx.invocation_id,
                actor_user_id=ctx.actor_id,
                server_code="knowledge-mcp",
                tool_identifier="knowledge_save_code_answer",
            ),
            business_request={"tool": "knowledge_save_code_answer", "analysis_id": analysis["id"]},
        )
        audit.complete(
            handle,
            status="FAILED",
            duration_ms=1,
            error_code="CODE_QUESTION_MISMATCH",
            business_response={"error_code": "CODE_QUESTION_MISMATCH"},
        )
        store.db.execute(
            "UPDATE agent_runtime_invocation SET execution_quiesced_at=? WHERE invocation_id=?",
            (analysis["created_at"], ctx.invocation_id),
        )
        store.release_stopped(ctx, analysis["id"])
        store.db.execute(
            "UPDATE agent_tool_call SET created_at='2099-01-01T00:00:00+00:00' WHERE id=?",
            (handle.agent_tool_call_id,),
        )
    elif case in {"partial", "supported"}:
        result["support_status"] = case
        store.save(
            ctx,
            analysis["id"],
            question="Synthetic code question",
            result=result,
            visibility_scope={"paths": ["set_server"]},
            request_key="save",
        )
    record_save_outcomes(store.db, ctx.job_id, ctx.invocation_id)
    record_save_outcomes(store.db, ctx.job_id, ctx.invocation_id)
    report = json_value(store.row("code_analysis", analysis["id"])["report_json"])
    outcome = report["knowledge_save"]
    assert outcome["state"] == expected
    assert "private-text" not in json.dumps(outcome)
    assert outcome["error_code"] == ("CODE_QUESTION_MISMATCH" if case == "failure" else None)
    assert len(store.db.execute(f"SELECT id FROM {store.t('code_index_task')}")) == int(
        case == "supported"
    )


@pytest.mark.parametrize(
    "failure", ["timeout", "tool_budget", "turn_budget", "cancelled", "unverifiable"]
)
def test_sdk_budget_failure_during_save_reminder_preserves_answer_but_not_cancellation(
    tmp_path, failure
):
    cancellation = threading.Event()
    captured = {}

    class Sandboxes(JobSandboxManager):
        def create(self, job_id):
            sandbox = super().create(job_id)
            mount = CodeSourceMount(root=tmp_path, capability={}, check=lambda _: {})
            bind(mount.answers)
            mount.grant = {"analysis_id": "analysis"}
            sandbox.source_mount = mount
            return sandbox

    class Client(ClaudeSdkClient):
        def _build_options(self, sdk, context, server, stderr, binding, **kwargs):
            options = super()._build_options(sdk, context, server, stderr, binding, **kwargs)
            captured["budget"] = kwargs["tool_call_budget"]
            captured["turn_budget"] = kwargs["turn_budget"]
            options.update(
                _code_source_hook_options(
                    sdk,
                    self._sandbox.get(),
                    context,
                    kwargs["tool_call_budget"],
                    kwargs["turn_budget"],
                )
            )
            return options

    async def query(*, options, **kwargs):
        yield {
            "type": "assistant",
            "message": {
                "id": "draft",
                "content": [{"type": "text", "text": "保留的业务回答"}],
            },
        }
        stop = options["hooks"]["Stop"][0].hooks[0]
        assert (await stop({"last_assistant_message": "保留的业务回答"}, None, None))[
            "decision"
        ] == "block"
        if failure == "timeout":
            raise _LocalExecutionTimeout()
        if failure == "turn_budget":
            raise DiagnosticLoopExhausted("SDK max turns reached", error_code="max_turns_exhausted")
        if failure == "cancelled":
            cancellation.set()
            raise NonRetryableExecutionError("cancelled", error_code="runtime_cancelled")
        if failure == "unverifiable":
            captured["turn_budget"].failure = NonRetryableExecutionError(
                "unverifiable", error_code="runtime_turn_budget_unverifiable"
            )
            captured["turn_budget"].raise_if_failed()
        budget = captured["budget"]
        budget.attempted = budget.maximum
        budget.consume()

    sdk = ClaudeSdk(
        query=query,
        options=lambda **kwargs: kwargs,
        tool=None,
        create_sdk_mcp_server=None,
        tool_annotations=None,
        hook_matcher=load_claude_agent_sdk().hook_matcher,
    )
    client = Client(
        model="synthetic-model",
        limits=build_settings().execution,
        api_key="runtime-model-key-value",
        sdk_loader=lambda: sdk,
        sandbox_manager=Sandboxes(tmp_path / "runtime"),
        cancellation_event=cancellation,
    )
    context = AgentExecutionContext(
        system_role="synthetic",
        safety_rules=[],
        user_question="合成问题",
        project_code="test",
        allowed_tools=[],
        tool_restrictions=[],
        skills={},
        conversation_summary="",
        retrieved_context={"code_source": {"contract": "code-source-capability/v3"}},
        effective_tool_names=("Read",),
    )
    request = AgentRunRequest(
        job_id="test-save-reminder", user_id="user", project_code="test", context=context
    )
    if failure in {"cancelled", "unverifiable"}:
        with pytest.raises(NonRetryableExecutionError) as error:
            client.run(request)
        assert error.value.error_code == (
            "runtime_cancelled" if failure == "cancelled" else "runtime_turn_budget_unverifiable"
        )
    else:
        assert client.run(request).final_answer == "保留的业务回答"
    assert not list((tmp_path / "runtime").glob("job-*"))


def test_coverage_is_reusable_but_does_not_discharge_critical_review(workspace):
    import time
    from app.python_runtime.code_answer_finalization import CriticalReview
    from app.python_runtime.code_investigation import CodeInvestigation
    from backend.tests.test_code_answer_store import save

    _, store, _, _ = workspace
    ctx, analysis, result = prepared(workspace)
    ref = result["claims"][0]["evidence_ids"][0]
    progress = CodeInvestigation()
    progress.read("Order.cpp", 10, 20, ref)
    assert ref in progress.coverage("Order.cpp", 12, 15)
    review = CriticalReview(
        TurnBudget(10, 20, ("Read",)), ToolCallBudget(20), time.monotonic() + 60
    )
    args = {"analysis_id": analysis["id"], "result": deepcopy(result)}
    review.observe(analysis["id"], ref)
    args["result"].update(support_status="partial", unknowns=[{"critical": True}])
    with pytest.raises(CodeKnowledgeError, match="CODE_CRITICAL_REVIEW_REQUIRED"):
        review.check(args, can_review=True)
    args["result"] = deepcopy(result)
    with pytest.raises(CodeKnowledgeError, match="CODE_REVIEW_EVIDENCE_REQUIRED"):
        review.check(args, can_review=True)
    assert not review.proofs
    args["result"].update(support_status="partial", unknowns=[{"critical": True}])
    review.check(args, can_review=True)
    assert review.metrics["status"] == "unresolved"
    assert save(store, ctx, analysis, args["result"])["index_state"] == "not_applicable"


def test_targets_bind_to_confirmed_analysis_not_search():
    state = CodeAnswerFinalization()
    args = bind(state)
    assert "required_outcomes" not in state.searches["search"]
    assert state.analyses["analysis"]["required_outcomes"] == []
    changed = dict(args, required_outcomes=["撤回"])
    for analysis in ("next", "analysis"):
        value = dict(analysis_id=analysis, svn_revision=100, state="running")
        if analysis == "next":
            state.observe("knowledge_svn_update", changed, value)
        else:
            with pytest.raises(CodeKnowledgeError, match="CODE_ANALYSIS_MISMATCH"):
                state.observe("knowledge_svn_update", changed, value)
    assert state.analyses["next"]["required_outcomes"] == ["撤回"]
    assert state.analyses["analysis"]["required_outcomes"] == []


@pytest.mark.parametrize("mapping", [None, {"完成": "rule"}, {"完成": "rule", "改名": "rule"}])
def test_missing_targets_rejected_before_drain_then_reuse_evidence(tmp_path, mapping):
    async def run():
        checks = []

        def check(action):
            checks.append(action["action"])
            return {"state": "validating"}

        mount = CodeSourceMount(root=tmp_path, capability={}, check=check)
        bind(mount.answers)
        mount.answers.analyses["analysis"]["required_outcomes"] = ["完成", "撤回"]
        mount.grant = {"analysis_id": "analysis"}
        remote = Remote()
        client = bridge(remote, source_guard=mount)
        args = save_args()
        name = "knowledge_save_code_answer"
        coverage = args["result"]["coverage"]
        if mapping is not None:
            coverage["outcome_claims"] = mapping
        try:
            await client.connect()
            first = await client.call_tool(name, args)
            assert first.structured_content["error_code"] == "CODE_OUTCOME_COVERAGE_MISSING"
            assert first.structured_content["missing_count"] == (2 if mapping is None else 1)
            assert "撤回" not in str(first)
            second = await client.call_tool(name, args)
            assert second.structured_content["error_code"] == "CODE_OUTCOME_COVERAGE_UNRESOLVED"
            coverage["outcome_claims"] = {"完成": "rule", "撤回": "fake"}
            assert (await client.call_tool(name, args)).structured_content[
                "error_code"
            ] == "CODE_OUTCOME_CLAIM_INVALID"
            assert not mount.closing and not checks and not remote.calls
            coverage["outcome_claims"]["撤回"] = "rule"
            assert not (await client.call_tool(name, args)).is_error
            assert checks == ["quiesce"] and len(remote.calls) == 1
            assert mount.answers.coverage_metrics["corrections"] == 1
            assert mount.answers.coverage_metrics["corrected"] == 1
        finally:
            await client.close()

    asyncio.run(run())


def test_review_keeps_confirmed_paths_and_later_unknowns_without_reset():
    import time
    from app.python_runtime.code_answer_finalization import CriticalReview

    review = CriticalReview(
        TurnBudget(12, 20, ("Read",)), ToolCallBudget(20), time.monotonic() + 90
    )
    args = save_args()
    result = args["result"]
    mapping = {"完成": "rule", "撤回": None}
    result["coverage"]["outcome_claims"] = mapping
    with pytest.raises(CodeKnowledgeError, match="CODE_CRITICAL_REVIEW_REQUIRED"):
        review.check(args, can_review=True)
    review.observe("different", "new")
    review.observe(args["analysis_id"], "new")
    result["claims"][0]["evidence_ids"] = ["new"]
    mapping.pop("完成")
    mapping["撤回"] = "rule"
    with pytest.raises(CodeKnowledgeError, match="CODE_REVIEW_EVIDENCE_REQUIRED"):
        review.check(args, can_review=True)
    mapping.update({"完成": "rule", "失败": None})
    with pytest.raises(CodeKnowledgeError, match="CODE_REVIEW_EVIDENCE_REQUIRED"):
        review.check(args, can_review=True)
    mapping.pop("失败")
    with pytest.raises(CodeKnowledgeError, match="CODE_REVIEW_EVIDENCE_REQUIRED"):
        review.check(args, can_review=True)
    result["support_status"] = "partial"
    review.check(args, can_review=False)
    assert review.metrics["reads"] == 1 and review.metrics["status"] == "unresolved"


def test_terminal_cause_precedes_queued_save_and_stop(tmp_path):
    async def run():
        mount = CodeSourceMount(
            root=tmp_path, capability={}, check=lambda _: pytest.fail("unexpected grant or save")
        )
        update = bind(mount.answers)
        mount.grant = {"analysis_id": "analysis"}
        client = bridge(Remote(), source_guard=mount)
        try:
            async with client._lock:
                queued = asyncio.create_task(
                    client.call_tool("knowledge_save_code_answer", save_args())
                )
                await asyncio.sleep(0)
                mount.terminate("CODE_CHECKOUT_DIRTY", "source")
                mount.terminate("CODE_SOURCE_GRANT_CHANGED", "grant")
            first = await queued
            second = await client.call_tool("knowledge_save_code_answer", save_args())
            for response in [first, second]:
                assert (
                    response.structured_content["error_code"] == "CODE_SOURCE_INVESTIGATION_STOPPED"
                )
                assert "CODE_CHECKOUT_DIRTY" in response.structured_content["error"]
            assert (
                "列出" in first.structured_content["error"]
                and "列出" not in second.structured_content["error"]
            )
            assert mount.termination["local_save_denials"] == 2
            with pytest.raises(CodeKnowledgeError, match="INVESTIGATION_STOPPED"):
                await mount.before_mcp("knowledge_svn_update", update)
            for _ in range(2):
                assert not mount.answers.stop("analysis", budget_available=True, answer="test")
            assert not mount.answers.reminded and all(
                t["remote_ms"] is None for t in client.timings
            )
            assert "未能核验" in mount.answers.qualify("test")
        finally:
            await client.close()

    asyncio.run(run())


def test_local_stop_counts_are_separate_and_whitelisted():
    from app.modules.knowledge.infrastructure.code_save_outcome import _local_stop, _outcome

    terminal = dict(reason="CODE_CHECKOUT_DIRTY", local_save_denials=2, query="private")
    assert _local_stop({"source_termination": terminal}) == dict(
        reason="CODE_CHECKOUT_DIRTY", save_denials=2
    )
    assert not _local_stop({"source_termination": dict(terminal, reason="private")})
    analysis = dict(saved_revision_id=None, save_request_hash=None, state="closed")
    assert _outcome(analysis, [], admitted=True)["attempts"] == 0
    assert _outcome(analysis, [dict(status="STARTED")], admitted=True)["state"] == "unconfirmed"


def test_search_comparison_is_scoped_preserves_conditions_and_higher_hint():
    state = CodeAnswerFinalization()
    query = "未批准时是否不能发布"
    base = search_code(state, question=query)
    doc = dict(document_id="doc", revision_id="rev")
    for key, q, docs in [
        ("again", query, [doc]),
        ("extra", "未审批时是否禁止发布", [doc, dict(doc, revision_id="new")]),
    ]:
        state.observe("knowledge_search", dict(query=q), dict(base, search_id=key, documents=docs))
        assert "knowledge_get_code_answer" in state.search_hint
        assert (key == "again") == ("原样重搜" in state.search_hint)
        assert state.searches[key]["question"] == q
    state.observe(
        "knowledge_search",
        dict(query=query),
        dict(base, search_id="high", match_kind="higher_revision_hint", documents=[doc]),
    )
    state.observe(
        "knowledge_search",
        dict(query=query, top_k=2),
        dict(base, search_id="other", documents=[doc]),
    )
    assert (
        state.search_metrics["high"]["higher"] == 1 and state.search_metrics["other"]["first"] == 1
    )
    with pytest.raises(CodeKnowledgeError, match="SUCCESSFUL_SEARCH"):
        state.prepare("knowledge_svn_update", {"search_id": "high"})
    state.observe(
        "knowledge_get_code_answer",
        {},
        dict(
            base,
            **doc,
            content_scope="full_answer",
            support_status="supported",
            match_kind="exact",
            requires_verification=False,
            matched_revision=100,
            svn_revision=100,
        )
        | {"search_id": "extra"},
    )
    state.qualify("合成回答 <!-- code-answer:doc@rev -->")
    assert state.search_metrics["again"]["repeat"] == 1
    assert state.search_metrics["extra"] == dict(
        first=0,
        repeat=0,
        changed_query=1,
        higher=0,
        new_candidates=1,
        returned=2,
        partial=0,
        full_reads=1,
        cited=1,
    )
    assert query not in str(state.search_metrics) and "doc" not in str(state.search_metrics)
