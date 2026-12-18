"""隔离的源码、SDK、文件和知识桥测试。"""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from app.modules.agent.domain.runtime import ToolCallBudget
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.python_runtime import branch_contract as contract
from app.python_runtime.claude_client import load_claude_agent_sdk
from app.python_runtime.sdk_event_normalizer import SdkEventNormalizer
from app.python_runtime.source_branches import SourceBranches, combine_accounting, _Child
from app.python_runtime.turn_budget import TurnBudget
from app.shared.exceptions import DiagnosticLoopExhausted
from backend.tests.test_code_source_search import setup as search_setup
from backend.tests.test_knowledge_runtime_dispatch import bridge, Remote

setup = search_setup
PLAN = {
    "branches": [
        {"topic": "conditions", "symbol": "Review"},
        {"topic": "failure", "symbol": "Publish"},
    ]
}


def make_batch(setup, query):
    reader, sandbox, mount = setup

    def check(value):
        if value["action"] == "evidence":
            return {
                "evidence_id": value["evidence"]["tool_call_id"][:7] + "_proof",
                "svn_revision": 7,
            }
        return deepcopy(reader.grant)

    mount.check = check
    mount.answers.analyses[reader.grant["analysis_id"]] = {
        "required_outcomes": [],
        "environment": "env-a",
        "knowledge_base_id": "kb",
    }
    audit = {"usage": {}, "model_requests": []}
    mount.parallel = SourceBranches(
        mount=mount,
        sdk=replace(load_claude_agent_sdk(), query=query),
        binding=SimpleNamespace(model="synthetic", effort_level="high"),
        turns=TurnBudget(12, 40, contract.READS),
        budget=ToolCallBudget(40),
        limits=SimpleNamespace(max_tool_response_chars=4096),
        audit=SdkEventNormalizer(),
        recorder=SimpleNamespace(audit=audit, observe_code_tool_events=lambda items: None),
        tool_events=[],
    )
    return mount.parallel


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setenv("CODE_INVESTIGATION_BRANCHES", "2")


@pytest.mark.parametrize("bad", ["", "forged", "missing", "unknown", "conflict"])
def test_parallel_results_have_separate_proofs_and_one_budget(setup, bad):  # noqa: PLR0915
    entered = []
    barrier = asyncio.Event()

    async def query(*, prompt, options):
        assert options.tools == list(contract.READS) and not options.mcp_servers
        assert "交接" in options.system_prompt and "实际生效" in options.system_prompt
        assert options.setting_sources == [] and options.allowed_tools == []
        assert options.model == "synthetic" and options.effort == "high"
        entered.append(options.cwd)
        task = json.loads((await anext(prompt))["message"]["content"])
        first = task["topic"] == "conditions"
        if len(entered) == 2:
            barrier.set()
        await asyncio.wait_for(barrier.wait(), 2)
        data = {"file_path": "source/src/Review.cpp", "offset": 1, "limit": 1}
        event = {"tool_name": "Read", "tool_input": data}
        yield {
            "type": "assistant",
            "id": "same",
            "model": "synthetic",
            "content": [{"type": "tool_use", "name": "Read", "id": "local_id", "input": data}],
        }
        hook = options.hooks["PreToolUse"][0].hooks[0]
        result = await hook(event, "local_id", None)
        args = result["hookSpecificOutput"]["updatedInput"]
        after = options.hooks["PostToolUse"][0].hooks[0]
        file = {
            "filePath": args["file_path"],
            "content": "ignored",
            "numLines": 1,
            "startLine": 1,
            "totalLines": 1,
        }
        result = await after(
            {**event, "tool_response": {"type": "text", "file": file}}, "local_id", None
        )
        proof = (
            result["hookSpecificOutput"]["additionalContext"].split("evidence: ")[1].split(";")[0]
        )
        yield {
            "type": "user",
            "content": [{"type": "tool_result", "tool_use_id": "local_id", "content": "ignored"}],
        }
        report = {
            "conclusion": "需要审核",
            "conditions": "待审核",
            "exceptions": "失败不能发布",
            "unknowns": "",
            "evidence_ids": [proof],
        }
        if first and bad == "forged":
            report["evidence_ids"] = ["branch2_proof"]
        if first and bad == "missing":
            del report["conditions"]
        if first and bad == "unknown":
            report["unknowns"] = "未定位失败条件"
        if first and bad == "conflict":
            report["conclusion"] = "无需审核"
        yield {"type": "assistant", "id": "answer", "model": "synthetic", "content": []}
        yield {
            "type": "result",
            "result": json.dumps(report),
            "duration_api_ms": 80,
            "duration_ms": 100,
            "usage": {"input_tokens": 15, "output_tokens": 5},
        }

    async def run():
        batch = make_batch(setup, query)
        remote = Remote()
        client = bridge(remote, source_guard=batch.mount, timeout=100)
        try:
            await client.connect()
            async with asyncio.timeout(5):
                response = await client.call_tool(contract.NAME, PLAN)
            assert not response.is_error
            data = json.loads(response.content[0].text)
            assert "同一业务对象" in data["review"]
            reports = data["branches"]
            assert not remote.calls and not batch.active and not batch.mount.pending
            assert len(set(entered)) == 2 and not any(Path(p).exists() for p in entered)
            assert batch.budget.attempted == 2 and batch.turns.charged == 2
            assert batch.turns.snapshot()["exempt"] == 2
            assert len({e["payload"]["model_call_id"] for e in batch.audit.events}) == 4
            assert len({e["tool_call_id"] for e in batch.tool_events}) == 2
            assert "ignored" not in str(batch.tool_events)
            assert len(batch.summary) == 2 and reports[1]["evidence_ids"] == ["branch2_proof"], data
            assert batch.mount.progress.progress_counts == (0, 0, 0)
            assert not batch.mount.evidence and not batch.reviewed
            batch.mount.resume_pending = True
            summary, _ = await batch.mount.investigation_hint("Grep", {"path": "source/src"})
            assert "branch1_proof" not in summary and "branch2_proof" not in summary
            if bad in {"forged", "missing"}:
                assert "error" in reports[0]
            elif bad == "conflict":
                assert reports[0]["conclusion"] != reports[1]["conclusion"]
                assert "冲突" in data["review"]
            else:
                assert reports[0]["evidence_ids"] == ["branch1_proof"]
            if bad in {"forged", "missing", "unknown"}:
                with pytest.raises(CodeKnowledgeError, match="CODE_FILE_EVIDENCE_REQUIRED"):
                    await batch.mount.before_mcp(
                        "knowledge_save_code_answer", {"result": {"support_status": "supported"}}
                    )
            assert (await client.call_tool(contract.NAME, PLAN)).is_error
            assert len(entered) == 2
            parent = dict(batch.results[1], duration_ms=130)
            total = combine_accounting(parent, batch.results)
            assert total["duration_ms"] == 130 and total["duration_api_ms"] == 240
            assert total["status"] == "PARTIAL" and total["usage"]["input_tokens"] == 45
            assert total == combine_accounting(parent, batch.results)
        finally:
            await client.close()

    asyncio.run(run())


def test_no_grant_capacity_budget_and_duplicate_fallback(setup, monkeypatch):
    batch = make_batch(setup, None)

    async def run():
        grant = batch.mount.grant
        batch.mount.grant = None
        for plan in [PLAN, {"branches": [PLAN["branches"][0]] * 2}]:
            assert "error" in await batch.dispatch(plan, time.monotonic() + 90)
        batch.mount.grant = grant
        assert "error" in await batch.dispatch(PLAN, time.monotonic() + 10)
        monkeypatch.setattr("app.python_runtime.source_branches._capacity", lambda _: False)
        assert "error" in await batch.dispatch(PLAN, time.monotonic() + 90)
        assert not batch.used

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["cancel", "revoked"])
def test_cancel_waits_for_branches_and_denies_early_save(setup, mode):
    exited = []
    started = asyncio.Event()

    async def query(**kwargs):
        try:
            if len(batch.summary) == 2:
                started.set()
            await asyncio.Event().wait()
            yield {}
        finally:
            exited.append(1)

    batch = make_batch(setup, query)

    async def run():
        work = asyncio.create_task(batch.dispatch(PLAN, time.monotonic() + 90))
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(CodeKnowledgeError):
            await batch.mount.before_mcp("knowledge_save_code_answer", {})
        if mode == "revoked":
            batch.mount.closing = True
            with pytest.raises(CodeKnowledgeError):
                await asyncio.wait_for(work, 1)
        else:
            await batch.stop()
            assert work.cancelled()
        assert len(exited) == 2 and not batch.active and not batch.mount.pending

    asyncio.run(run())


@pytest.mark.parametrize(
    "tool,path",
    [
        ("Read", "inputs/report.txt"),
        ("Read", "work/notes/a.md"),
        ("Read", "../inputs/x"),
        ("Read", "source/../inputs/report.txt"),
        ("Write", "source/src/Review.cpp"),
        ("Glob", "."),
        ("Grep", "tmp"),
        ("Read", "source/other/password.txt"),
        ("Agent", "source"),
        ("mcp__file_service__file_create_commit_intent", "source"),
    ],
)
def test_mixed_job_children_never_fall_back_to_workspace(setup, tool, path):
    batch = make_batch(setup, None)
    child = _Child(batch, 1, 10)
    child.cwd = batch.mount.sandbox.path / "tmp"
    child.turns.observe(
        {
            "type": "assistant",
            "id": "test",
            "content": [{"type": "tool_use", "id": "use", "name": tool}],
        }
    )
    result = asyncio.run(
        child.before(
            {"tool_name": tool, "tool_input": {"file_path": path, "path": path}}, "use", None
        )
    )
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert not batch.mount.pending


def test_forked_streams_cannot_multiply_turns():
    parent = TurnBudget(1, 10, contract.READS)
    left, right = parent.fork(), parent.fork()
    for stream in (left, right):
        stream.observe({"type": "assistant", "id": "same", "content": []})
    left.observe({"type": "result"})
    with pytest.raises(DiagnosticLoopExhausted):
        right.observe({"type": "result"})
    assert parent.failure and parent.charged == 2


@pytest.mark.parametrize(
    "limit,capable,registered",
    [
        ("0", True, False),
        ("3", True, True),
        ("2", False, False),
        ("2", True, True),
        ("4", True, False),
    ],
)
def test_derived_tool_and_prompt_contract(monkeypatch, limit, capable, registered):
    from app.python_runtime.tool_contract import build_tool_contract_observation
    from app.python_runtime.tool_policy import normalize_tool_events
    from app.shared.build_identity import BuildIdentity

    monkeypatch.setenv("CODE_INVESTIGATION_BRANCHES", limit)
    from app.python_runtime import source_lookup

    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "true")
    identity = BuildIdentity("runtime", "local", "probe", "linux/arm64")
    source = {"code_source": {"contract": "code-source-capability/v3"}} if capable else {}
    tools = [
        SimpleNamespace(server_code="knowledge-mcp", tool_name=t, tool_schema_hash="a" * 64)
        for t in contract.DEPENDENCIES
    ]
    context = SimpleNamespace(
        mcp_bindings=tools,
        allowed_tools=[],
        retrieved_context=source,
        control_plane_build_identity=identity.to_dict(),
        worker_build_identity=identity.to_dict(),
        job_tool_snapshot_hash="a" * 64,
    )
    observed = build_tool_contract_observation(
        context, file_live=None, runtime_build_identity=identity
    )
    assert observed["status"] == "MATCH"
    assert (source_lookup.SDK_NAME in observed["prompt"]["declared_tools"]) == capable
    assert (contract.SDK_NAME in observed["prompt"]["declared_tools"]) == registered
    assert [
        t["origin"] for t in observed["effective_tools"] if t["tool_name"] == contract.NAME
    ] == (["runtime_derived"] if registered else [])
    request = {
        "protocol_version": "1.5",
        "prompt": {"retrieved_context": source},
        "mcp_servers": [
            {"server_code": "knowledge-mcp", "tools": [{"tool_name": t.tool_name} for t in tools]}
        ],
    }
    event = normalize_tool_events(
        [{"tool_call_id": "task", "tool_name": contract.SDK_NAME, "status": "SUCCEEDED"}], request
    )[0]
    assert (event["tool_name"] == contract.NAME) == registered
    tools.pop()
    assert (
        source_lookup.SDK_NAME
        not in build_tool_contract_observation(
            context, file_live=None, runtime_build_identity=identity
        )["prompt"]["declared_tools"]
    )
    assert (
        contract.SDK_NAME
        not in build_tool_contract_observation(
            context, file_live=None, runtime_build_identity=identity
        )["prompt"]["declared_tools"]
    )


def test_grep_sessions_share_only_original_verified_index(setup):
    batch = make_batch(setup, None)
    mount = batch.mount

    async def search(child):
        child.cwd = mount.sandbox.path / "tmp"
        child.turns.observe(
            {
                "type": "assistant",
                "id": "msg",
                "content": [{"type": "tool_use", "name": "Grep", "id": "same"}],
            }
        )
        event = {
            "tool_name": "Grep",
            "tool_input": {"path": "source/src", "pattern": "absentLiteral"},
        }
        args = await child.before(event, "same", None)
        assert args["hookSpecificOutput"]["permissionDecision"] == "allow"
        await child.after({"tool_response": {"filenames": [], "content": ""}}, "same", None)

    async def run():
        await asyncio.wait_for(asyncio.gather(*(search(_Child(batch, i, 10)) for i in (1, 2))), 4)
        metrics = list(mount._metrics.values())
        assert len(metrics) == 2
        assert sum(m["verified_files"] for m in metrics) == 2
        assert sum(m["reused_files"] for m in metrics) == 2
        assert not mount.pending and not mount.search_lock.locked()
        assert mount.sandbox.usage() == (0, 0)

    asyncio.run(run())


def test_two_runtimes_same_names_are_isolated(tmp_path):
    from backend.tests.support.code_search_fixture import make_reader
    from app.python_runtime.job_sandbox import JobSandboxManager
    from app.python_runtime.code_source_mount import CodeSourceMount

    reader = make_reader(tmp_path / "checkout")
    sandboxes = []
    for node in ("a", "b"):
        box = JobSandboxManager(tmp_path / node).create("job-" + node)
        source = CodeSourceMount(
            root=tmp_path / "checkout", capability={}, check=lambda _: deepcopy(reader.grant)
        )
        source.reader, source.grant, source.sandbox = reader, deepcopy(reader.grant), box
        box.source_mount = source
        (box.path / "inputs" / "report.txt").write_text(node)
        sandboxes.append(box)
    a, b = sandboxes
    try:
        for caller, target in ((a, b), (b, a)):
            with pytest.raises(CodeKnowledgeError):
                asyncio.run(
                    caller.source_mount.before_native(
                        "Read", {"file_path": str(target.path / "inputs/report.txt")}, "same"
                    )
                )
        a.source_mount.close()
        a.cleanup()
        assert not b.source_mount.closing
        assert (b.path / "inputs/report.txt").read_text() == "b"
    finally:
        b.cleanup()


def test_supported_save_requires_parent_review_after_join(setup):
    batch = make_batch(setup, None)
    mount = batch.mount
    analysis = mount.grant["analysis_id"]
    mount.answers.analyses[analysis]["question"] = "synthetic"
    batch.used = True
    ids = ["branch1_proof"]
    arguments = {
        "analysis_id": analysis,
        "knowledge_base_id": "kb",
        "environment": "env-a",
        "result": {
            "support_status": "supported",
            "coverage": {},
            "claims": [{"evidence_ids": ids}],
        },
    }

    async def run():
        with pytest.raises(CodeKnowledgeError, match="CODE_FILE_EVIDENCE_REQUIRED"):
            await mount.before_mcp("knowledge_save_code_answer", arguments)
        assert not mount.closing
        args = await mount.before_native(
            "Read", {"file_path": "source/src/Review.cpp", "offset": 1, "limit": 1}, "main_id"
        )
        file = {
            "filePath": args["file_path"],
            "content": "ignored",
            "numLines": 1,
            "startLine": 1,
            "totalLines": 1,
        }
        await mount.after_native("main_id", {"type": "text", "file": file})
        assert batch.reviewed == {"main_id_proof"}
        with pytest.raises(CodeKnowledgeError, match="CODE_FILE_EVIDENCE_REQUIRED"):
            await mount.before_mcp("knowledge_save_code_answer", arguments)
        ids.append("main_id_proof")
        await mount.before_mcp("knowledge_save_code_answer", arguments)
        assert mount.closing and arguments["question"] == "synthetic"

    asyncio.run(run())


def test_cancelled_read_remains_pending_until_worker_thread_returns(setup, monkeypatch):
    from threading import Event

    reader, _, mount = setup
    make_batch(setup, None)
    entered, release = Event(), Event()
    original = type(reader).read

    def blocked_read(self, *args, **kwargs):
        entered.set()
        assert release.wait(timeout=4)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(reader), "read", blocked_read)

    async def run():
        call = asyncio.create_task(
            mount.before_native("Read", {"file_path": "source/src/Review.cpp"}, "delayed")
        )
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            call.cancel()
            await asyncio.sleep(0)
            assert "delayed" in mount.pending and not call.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 2)
        assert not mount.pending

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["deadline", "disconnect", "cancel"])
def test_local_investigation_never_blocks_keepalive_and_stops_with_bridge(setup, stop):
    from threading import Event

    entered, exited = asyncio.Event(), []

    async def query(**_):
        try:
            if len(batch.summary) == 2:
                entered.set()
            await asyncio.Event().wait()
            yield {}
        finally:
            exited.append(1)

    batch = make_batch(setup, query)
    cancelled = Event()

    async def run():
        client = bridge(
            Remote(), source_guard=batch.mount, timeout=100, cancellation_event=cancelled
        )
        try:
            await client.connect()
            task = asyncio.create_task(client.call_tool(contract.NAME, PLAN))
            await asyncio.wait_for(entered.wait(), 2)
            async with asyncio.timeout(2):
                async with client._lock:
                    assert batch.active
                if stop == "deadline":
                    client.deadline = time.monotonic()
                elif stop == "cancel":
                    cancelled.set()
                else:
                    await client.close()
                assert (await task).is_error
            assert len(exited) == 2 and not client._pending
            assert not batch.active and not batch.mount.pending and not batch.reviewed
        finally:
            await client.close()

    asyncio.run(run())


def test_branch_plan_limits_and_incomplete_results(setup, monkeypatch):
    async def query(*, prompt, options):
        task = json.loads((await anext(prompt))["message"]["content"])
        if task["topic"] == "conditions":
            raise TimeoutError
        yield {"type": "result", "result": ""}

    batch = make_batch(setup, query)
    plan = {"branches": [*PLAN["branches"], {"topic": "entry", "symbol": "Request"}]}

    async def run():
        deadline = time.monotonic() + 100
        for invalid in (
            plan,
            {"branches": [PLAN["branches"][0]]},
            {"branches": [dict(PLAN["branches"][0], model="other"), PLAN["branches"][1]]},
            {"branches": [dict(PLAN["branches"][0], symbol="../report"), PLAN["branches"][1]]},
        ):
            assert "error" in await batch.dispatch(invalid, deadline)
        assert not batch.used
        monkeypatch.setenv("CODE_INVESTIGATION_BRANCHES", "3")
        result = await batch.dispatch(plan, deadline)
        assert [item["status"] for item in batch.summary] == ["timeout", "incomplete", "incomplete"]
        assert all("error" in r for r in result["branches"])
        assert not batch.active and not batch.mount.pending

    asyncio.run(run())


def test_parallel_tool_budget_is_one_counter_even_with_reused_local_ids(setup):
    batch = make_batch(setup, None)
    batch.budget = ToolCallBudget(1)
    event = {"tool_name": "Read", "tool_input": {"file_path": "source/src/Review.cpp"}}
    children = [_Child(batch, n, 5) for n in (1, 2)]
    for child in children:
        child.turns.observe(
            {
                "type": "assistant",
                "id": "msg",
                "content": [{"type": "tool_use", "name": "Read", "id": "id"}],
            }
        )

    async def run():
        results = await asyncio.gather(*(child.before(event, "id", None) for child in children))
        assert all(result.get("decision") == "block" for result in results)
        assert batch.budget.exhausted and batch.budget.attempted == 2 and not batch.mount.pending

    asyncio.run(run())


async def primary_read(mount, key, path="src/Review.cpp", *, child_proofs=None):
    args = await mount.before_native(
        "Read", {"file_path": "source/" + path, "offset": 1, "limit": 1}, key
    )
    file = {
        "filePath": args["file_path"],
        "content": "ignored",
        "numLines": 1,
        "startLine": 1,
        "totalLines": 1,
    }
    result = await mount.after_native(key, {"type": "text", "file": file}, evidence=child_proofs)
    return result["hookSpecificOutput"]["additionalContext"]


def test_verified_reads_prompt_parallel_decision_at_most_twice(setup):
    batch = make_batch(setup, None)
    batch.deadline = time.monotonic() + 120
    mount = batch.mount

    async def run():
        assert contract.SDK_NAME not in await primary_read(mount, "first")
        assert contract.SDK_NAME in await primary_read(mount, "second", "src/订单.cpp")
        assert batch.decision["status"] == "not_requested"
        assert batch.decision["files"] == 2 and batch.decision["requests"] == 0
        hints = [await primary_read(mount, f"read-{i}") for i in range(12)]
        assert sum(contract.SDK_NAME in hint for hint in hints) == 1
        assert "Review.cpp" not in str(batch.decision)
        assert batch.decision["hints"] == 2 and not batch.used

    asyncio.run(run())


@pytest.mark.parametrize(
    "reason", ["capacity", "disabled", "deadline", "tool_budget", "turn_budget"]
)
def test_planning_hints_respect_actual_admission_policy(setup, monkeypatch, reason):
    batch = make_batch(setup, None)
    batch.deadline = time.monotonic() + (5 if reason == "deadline" else 120)
    if reason == "disabled":
        monkeypatch.setenv("CODE_INVESTIGATION_BRANCHES", "0")
    if reason == "capacity":
        monkeypatch.setattr("app.python_runtime.source_branches._capacity", lambda _: False)
    if reason == "tool_budget":
        batch.budget.attempted = 38
    if reason == "turn_budget":
        batch.turns.charged = 10

    async def run():
        await primary_read(batch.mount, "first")
        assert contract.SDK_NAME not in await primary_read(batch.mount, "second", "src/订单.cpp")
        assert batch.decision["hints"] == 0 and batch.decision["status"] == reason

    asyncio.run(run())


def review_fixture(setup):
    from app.python_runtime.code_answer_finalization import CriticalReview
    from backend.tests.test_knowledge_save_diagnostics import save_args

    batch = make_batch(setup, None)
    mount = batch.mount
    review = CriticalReview(batch.turns, batch.budget, time.monotonic() + 100)
    mount.critical_review = review
    analysis = mount.grant["analysis_id"]
    args = save_args()
    args.update(analysis_id=analysis, knowledge_base_id="kb", environment="env-a")
    mount.answers.analyses[analysis]["question"] = args["question"]
    args["result"].update(
        support_status="partial", unknowns=[{"critical": True, "reason": "private synthetic gap"}]
    )
    return batch, review, args


def test_each_unresolved_outcome_requires_its_own_reviewed_claim(setup):
    batch, review, args = review_fixture(setup)
    mount = batch.mount
    remote = Remote()
    name = "knowledge_save_code_answer"
    result = args["result"]
    result.update(unknowns=[], support_status="supported")
    outcomes = {"生产结束": None, "生产终止": None}
    result["coverage"]["outcome_claims"] = outcomes

    async def run():
        client = bridge(remote, source_guard=mount, timeout=100)
        try:
            await client.connect()
            await primary_read(mount, "cache01")
            result["claims"][0]["evidence_ids"] = ["cache01_proof"]
            response = await client.call_tool(name, args)
            assert response.structured_content["error_code"] == "CODE_CRITICAL_REVIEW_REQUIRED"
            assert "生产结束" not in str(response) + str(review.metrics)
            await primary_read(mount, "finish1")
            await primary_read(mount, "stop001", "src/订单.cpp")
            result["claims"].append(
                dict(result["claims"][0], claim_id="finish", evidence_ids=["finish1_proof"])
            )
            result["coverage"] = {}
            response = await client.call_tool(name, args)
            assert response.structured_content["error_code"] == "CODE_REVIEW_EVIDENCE_REQUIRED"
            result["coverage"]["outcome_claims"] = {"生产结束": "finish", "生产终止": "rule"}
            response = await client.call_tool(name, args)
            assert response.structured_content["error_code"] == "CODE_REVIEW_EVIDENCE_REQUIRED"
            assert not remote.calls and not mount.closing
            result["claims"][0]["evidence_ids"].append("stop001_proof")
            response = await client.call_tool(name, args)
            assert not response.is_error and len(remote.calls) == 1
            assert review.metrics["status"] == "new_evidence_cited"
        finally:
            await client.close()

    asyncio.run(run())


def test_invalid_or_unresolved_outcome_does_not_drain_reads_before_correction(setup):
    batch, review, args = review_fixture(setup)
    review.deadline = time.monotonic() + 5
    remote = Remote()
    name = "knowledge_save_code_answer"
    result = args["result"]
    result.update(unknowns=[], support_status="supported")
    outcomes = {"synthetic-private-path": "absent"}
    result["coverage"]["outcome_claims"] = outcomes

    async def run():
        client = bridge(remote, source_guard=batch.mount, timeout=100)
        try:
            await client.connect()
            response = await client.call_tool(name, args)
            assert response.structured_content["error_code"] == "CODE_OUTCOME_CLAIM_INVALID"
            assert "synthetic-private-path" not in str(response) + str(review.metrics)
            outcomes["synthetic-private-path"] = None
            response = await client.call_tool(name, args)
            assert response.structured_content["error_code"] == "CODE_CRITICAL_DEPENDENCY_UNKNOWN"
            assert not remote.calls and not batch.mount.closing
            assert review.metrics["status"] == "no_review_budget" and not review.metrics["prompted"]
            result["coverage"] = {}
            response = await client.call_tool(name, args)
            assert response.structured_content["error_code"] == "CODE_REVIEW_EVIDENCE_REQUIRED"
            result["coverage"]["outcome_claims"] = outcomes
            result["support_status"] = "partial"
            response = await client.call_tool(name, args)
            assert not response.is_error and len(remote.calls) == 1
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["supported", "partial", "conflicted"])
def test_critical_gap_stays_open_and_only_new_parent_evidence_can_upgrade(setup, outcome):
    batch, review, args = review_fixture(setup)
    mount = batch.mount
    remote = Remote()
    name = "knowledge_save_code_answer"

    async def run():
        client = bridge(remote, source_guard=mount, timeout=100)
        try:
            await client.connect()
            await primary_read(mount, "before1")
            reply = await client.call_tool(name, args)
            assert reply.is_error and not remote.calls and not mount.closing
            assert reply.structured_content["error_code"] == "CODE_CRITICAL_REVIEW_REQUIRED"
            assert "private synthetic gap" not in str(reply) + str(review.metrics)
            assert review.metrics["prompted"] and not review.proofs
            result = args["result"]
            result["support_status"] = outcome
            if outcome == "supported":
                result["unknowns"] = []
                await primary_read(mount, "child01", child_proofs={})
                result["claims"][0]["evidence_ids"] = ["before1_proof", "child01_proof"]
                reply = await client.call_tool(name, args)
                assert reply.structured_content["error_code"] == "CODE_REVIEW_EVIDENCE_REQUIRED"
                assert not mount.closing and not remote.calls
                await primary_read(mount, "parent2", "src/订单.cpp")
                result["claims"][0]["evidence_ids"].append("parent2_proof")
            reply = await client.call_tool(name, args)
            assert not reply.is_error and len(remote.calls) == 1
            assert review.metrics["status"] == (
                "new_evidence_cited" if outcome == "supported" else "unresolved"
            )
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case", ["deadline", "tools", "turns", "reminder", "noncritical", "revoked"]
)
def test_critical_review_does_not_loop_or_override_revocation(setup, case):
    batch, review, args = review_fixture(setup)
    mount = batch.mount
    if case == "deadline":
        review.deadline = time.monotonic() + 5
    if case == "tools":
        batch.budget.attempted = 39
    if case == "turns":
        batch.turns.charged = 11
    if case == "reminder":
        mount.answers.reminded = True
    if case == "noncritical":
        args["result"]["unknowns"][0]["critical"] = False
    if case == "revoked":
        mount.answers.unavailable = True

    async def run():
        if case == "revoked":
            with pytest.raises(CodeKnowledgeError, match="CODE_SOURCE_GRANT_CHANGED"):
                await mount.before_mcp("knowledge_save_code_answer", args)
        else:
            await mount.before_mcp("knowledge_save_code_answer", args)
            assert mount.closing
        assert not review.metrics["prompted"]

    asyncio.run(run())


def test_parent_rereads_and_expands_exact_requested_window_after_join(setup):
    batch = make_batch(setup, None)
    mount = batch.mount

    async def run():
        await primary_read(mount, "early01")
        batch.used = True
        batch.reviewed.clear()
        child = {}
        hint = await primary_read(mount, "child01", child_proofs=child)
        assert "early01_proof" not in hint and "child01_proof" in child
        assert len(mount.evidence) == 1 and not batch.reviewed
        with pytest.raises(CodeKnowledgeError, match="CODE_FILE_EVIDENCE_REQUIRED"):
            await mount.before_mcp(
                "knowledge_save_code_answer",
                {
                    "result": {
                        "support_status": "supported",
                        "claims": [{"evidence_ids": ["early01_proof", "child01_proof"]}],
                    }
                },
            )
        hint = await primary_read(mount, "parent1")
        assert "early01_proof" in hint and "child01_proof" not in hint
        assert batch.reviewed == {"parent1_proof"}
        args = await mount.before_native(
            "Read", {"file_path": "source/src/Review.cpp", "offset": 1, "limit": 3}, "parent2"
        )
        assert (args["offset"], args["limit"]) == (1, 3)
        response = {
            "type": "text",
            "file": dict(
                filePath=args["file_path"], content="", numLines=3, startLine=1, totalLines=3
            ),
        }
        result = (await mount.after_native("parent2", response))["hookSpecificOutput"]
        assert "return reject;" in result["updatedToolOutput"]["file"]["content"]
        assert batch.reviewed == {"parent1_proof", "parent2_proof"}
        assert mount.progress.progress_counts == (3, 1, 0)

    asyncio.run(run())
