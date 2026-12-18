import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.modules.agent.domain.runtime import ToolCallBudget
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.python_runtime.code_source_mount import CodeSourceMount
from app.python_runtime.code_source_search import SourceSearchBatch, search_options
from app.python_runtime.job_sandbox import JobSandboxManager, JobSandboxError, JobSandboxLimits
from app.python_runtime.mcp_config import _code_source_hook_options
from backend.tests.support.code_search_fixture import make_reader, add_file


@pytest.fixture
def setup(tmp_path):
    reader = make_reader(tmp_path / "sources")
    sandbox = JobSandboxManager(tmp_path / "jobs").create("synthetic-job")
    mount = CodeSourceMount(
        root=tmp_path / "sources", capability={}, check=lambda _: deepcopy(reader.grant)
    )
    mount.reader, mount.grant, mount.sandbox = reader, reader.grant, sandbox
    sandbox.source_mount = mount
    yield reader, sandbox, mount
    sandbox.cleanup()


def test_search_only_tracked_scoped_files_and_normalizes_chinese(setup):
    reader, sandbox, _ = setup
    assert list(reader.search_candidates("src", "*.cpp")) == ["src/Review.cpp", "src/订单.cpp"]
    assert [p for p in reader.search_candidates("src", "**/*订单*.cpp") if p] == ["src/订单.cpp"]
    with pytest.raises(CodeKnowledgeError, match="PATH_DENIED"):
        list(reader.search_candidates("other", "*"))
    batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": "发布", "-C": 1}))
    args = batch.prepare("src")
    assert args["glob"] == "*.md" and len(batch.paths) == 2
    paths = [str(sandbox.path / p) for p in batch.paths]
    output = batch.render({"filenames": [], "content": "\n".join(p + ":2:发布失败" for p in paths)})
    rendered = output["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert "订单.cpp:2:发布失败" in rendered and ".code-search" not in rendered
    assert "searched_files=2" in output["hookSpecificOutput"]["additionalContext"]
    assert sandbox.usage()[0] == 2
    batch.close()
    assert sandbox.usage() == (0, 0)


def test_nontext_is_explicitly_incomplete_without_path_disclosure(setup):
    reader, sandbox, _ = setup
    add_file(reader, "src/credentials.cpp", b"synthetic fixture")
    add_file(reader, "src/image.cpp", b"\x00binary")
    batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": "needle"}))
    batch.prepare("src")
    result = str(batch.render({"filenames": [], "content": ""}))
    assert batch.scanned == 3 and batch.skipped == 1
    assert "skipped_nontext_or_oversized=1" in result and "complete=false" in result
    assert "credentials" not in result and "image.cpp" not in result
    batch.close()


@pytest.mark.parametrize("change", ["dirty", "wrong_revision", "symlink"])
def test_changed_source_stops_batch_and_releases_files(setup, change):
    reader, sandbox, mount = setup
    target = reader.root / "src/订单.cpp"
    if change == "dirty":
        target.write_text("changed")
    elif change == "wrong_revision":
        reader.grant["revision"] = 8
    else:
        target.unlink()
        target.symlink_to(reader.root / "src/untracked.cpp")

    async def run():
        with pytest.raises(CodeKnowledgeError):
            await mount.before_native("Grep", {"path": "source/src", "pattern": "needle"}, "t")
        assert not mount.pending and not mount.search_lock.locked()
        assert sandbox.usage() == (0, 0)

    asyncio.run(run())


def test_candidate_and_sandbox_capacity_limits_never_return_false_no_matches(setup):
    reader, sandbox, mount = setup
    for n in range(63):
        add_file(reader, f"src/f{n}.cpp", b"needle")
    assert len(list(reader.search_candidates("src", "*"))) == 65
    assert [p for p in reader.search_candidates("src", "*Review*") if p] == ["src/Review.cpp"]
    sandbox.limits = JobSandboxLimits(capacity_bytes=10, max_file_bytes=10)

    async def run():
        with pytest.raises(JobSandboxError):
            await mount.before_native(
                "Grep", {"path": "source/src", "glob": "*Review*", "pattern": "needle"}, "t"
            )
        assert not mount.pending and sandbox.usage() == (0, 0)

    asyncio.run(run())


@pytest.mark.parametrize(
    "args",
    [
        {"head_limit": -1},
        {"-C": -1},
        {"glob": "../*.cpp"},
        {"output_mode": "count"},
        {"multiline": True},
    ],
)
def test_search_rejects_unbounded_or_unknown_options(args):
    with pytest.raises(CodeKnowledgeError, match="SEARCH_INVALID"):
        search_options({"pattern": "x", **args})


def test_unknown_output_and_tool_failure_clean_search_cache(setup):
    _, sandbox, mount = setup

    async def run():
        args = {"path": "source/src", "pattern": "发布"}
        await mount.before_native("Grep", args, "bad")
        with pytest.raises(CodeKnowledgeError):
            await mount.after_native("bad", {"content": "/outside:1:injected"})
        assert sandbox.usage() == (0, 0) and not mount.search_lock.locked()
        await mount.before_native("Grep", args, "failed")
        await mount.failed("failed")
        assert sandbox.usage() == (0, 0) and not mount.pending

    asyncio.run(run())


def test_concurrent_searches_are_serial_and_cancel_waiter_is_clean(setup):
    _, sandbox, mount = setup

    async def run():
        args = {"path": "source/src", "pattern": "发布"}
        await mount.before_native("Grep", args, "first")
        next_search = asyncio.create_task(mount.before_native("Grep", args, "second"))
        await asyncio.sleep(0.01)
        assert not next_search.done() and sandbox.usage()[0] == 2
        next_search.cancel()
        with pytest.raises(asyncio.CancelledError):
            await next_search
        assert mount.search_lock.locked() and set(mount.pending) == {"first"}
        await mount.after_native("first", {"filenames": [], "content": ""})
        assert not mount.search_lock.locked() and sandbox.usage() == (0, 0)

    asyncio.run(run())


def test_cancel_preparation_waits_for_thread_before_removing_cache(setup, monkeypatch):
    import threading

    _, sandbox, mount = setup
    entered, finish = threading.Event(), threading.Event()
    prepare = SourceSearchBatch.prepare

    def slow_prepare(batch, path):
        entered.set()
        assert finish.wait(5)
        return prepare(batch, path)

    monkeypatch.setattr(SourceSearchBatch, "prepare", slow_prepare)

    async def run():
        task = asyncio.create_task(
            mount.before_native("Grep", {"path": "source/src", "pattern": "x"}, "cancel")
        )
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done() and mount.search_lock.locked()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not mount.pending and not mount.search_lock.locked()
        assert sandbox.usage() == (0, 0)

    asyncio.run(run())


def test_notes_only_write_and_cleanup_do_not_expand_source_or_other_job_access(setup, tmp_path):
    reader, sandbox, mount = setup
    context = SimpleNamespace(
        timeout_seconds=300, effective_tool_names=("Read", "Glob", "Grep", "Write"), mcp_bindings=()
    )
    hooks = _code_source_hook_options(
        SimpleNamespace(hook_matcher=lambda **k: SimpleNamespace(**k)),
        sandbox,
        context,
        ToolCallBudget(20),
    )
    before = hooks["hooks"]["PreToolUse"][0].hooks[0]
    other = JobSandboxManager(tmp_path / "jobs").create("other-job")

    async def run():
        def call(p):
            return before(
                {
                    "tool_name": "Write",
                    "tool_input": {"file_path": p, "content": "SVN r7; provisional finding"},
                },
                p,
                None,
            )

        result = await call("work/notes/investigation.md")
        assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
        (sandbox.path / "work/notes/investigation.md").write_text("synthetic note")
        for p in (
            "outputs/note.md",
            "inputs/note.md",
            ".code-search/note.md",
            "work/note.md",
            "work/notes/../../escape.md",
            str(other.path / "work/notes/x.md"),
            str(reader.root / "src/订单.cpp"),
        ):
            assert (await call(p))["hookSpecificOutput"]["permissionDecision"] == "deny"
        (sandbox.path / "work/notes/link.md").symlink_to(other.path / "work/x.md")
        assert (await call("work/notes/link.md"))["hookSpecificOutput"][
            "permissionDecision"
        ] == "deny"
        (sandbox.path / "work/notes/link.md").unlink()
        await mount.before_native("Grep", {"path": "source/src", "pattern": "发布"}, "search")
        for name, args in (
            ("Read", {"file_path": next(iter(mount.searches["search"].paths))}),
            ("Glob", {"path": ".", "pattern": "**/*.md"}),
        ):
            with pytest.raises(JobSandboxError):
                sandbox.authorize_tool(name, args)
        await mount.failed("search")

    try:
        asyncio.run(run())
        sandbox.cleanup()
        assert not sandbox.path.exists() and other.path.exists()
    finally:
        other.cleanup()


def test_automatic_batches_find_business_reference_after_old_candidate_limit(setup):
    reader, sandbox, _ = setup
    for n in range(80):
        add_file(reader, f"src/F{n:03}.cpp", b"// unrelated business logic\n")
    add_file(reader, "src/ZSplit.cpp", b"throw ERR_SPLIT_QUALITY;\n")
    batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": "ERR_SPLIT_QUALITY"}))
    try:
        batch.prepare("src")
        assert batch.scanned == 83 and batch.batches >= 3
        assert list(batch.paths.values()) == [str(reader.root / "src/ZSplit.cpp")]
        assert not batch.stopped_reason
        assert sandbox.usage()[0] == 1
    finally:
        batch.close()
    assert sandbox.usage() == (0, 0)


def test_filtering_pages_beyond_10000_metadata_entries_without_exposing_siblings(setup):
    import sqlite3

    reader, sandbox, _ = setup
    with sqlite3.connect(reader.root / ".svn/wc.db") as conn:
        conn.executemany(
            "INSERT INTO NODES(local_relpath,kind) VALUES(?,'file')",
            [(f"src/A{n:05}.txt",) for n in range(10005)],
        )
    batch = SourceSearchBatch(
        sandbox, reader, search_options({"pattern": "发布", "glob": "*.{cpp,h}", "type": "cpp"})
    )
    try:
        batch.prepare("")  # parent of the grant is a search anchor, never a read permission
        assert batch.enumerated == 10007 and batch.scanned == 2
        assert len(batch.paths) == 2 and not batch.stopped_reason
        assert all("/src/" in path for path in batch.paths.values())
        with pytest.raises(CodeKnowledgeError, match="PATH_DENIED"):
            reader.read("other/hidden.cpp", 1, 20)
    finally:
        batch.close()


def test_high_match_rate_returns_partial_and_bounds_live_artifacts(setup):
    reader, sandbox, _ = setup
    for n in range(80):
        add_file(reader, f"src/F{n:03}.cpp", b"needle\n")
    batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": "needle"}))
    try:
        batch.prepare("src")
        assert len(batch.paths) == 32 and batch.stopped_reason == "match_capacity"
        context = batch.render({"filenames": [], "content": ""})["hookSpecificOutput"][
            "additionalContext"
        ]
        assert "complete=false" in context and "match_capacity" in context
        assert sandbox.usage()[0] == 32
    finally:
        batch.close()


def test_native_search_settings_are_safely_corrected_without_guessing_query():
    args = search_options(
        {
            "pattern": "ERR_SPLIT_QUALITY",
            "glob": "*.{cpp,h}",
            "type": "cpp",
            "-C": 20,
            "head_limit": 1000,
            "-n": False,
            "multiline": False,
        }
    )
    assert args["pattern"] == "ERR_SPLIT_QUALITY"
    assert args["glob"] == ("*.cpp", "*.h")
    assert args["head_limit"] == 200 and args["-C"] == 5 and args["-n"] is True
    assert args["corrections"]
    for glob in ("{..,src}/*.cpp", "*.{cpp,{h,hpp}}", "../*.cpp"):
        with pytest.raises(CodeKnowledgeError):
            search_options({"pattern": "x", "glob": glob})


def test_parameter_refusal_has_field_specific_hint_without_echoing_values(setup):
    from app.python_runtime.tool_policy import normalize_tool_events
    from app.shared.tool_response_summary import tool_response_summary

    reader, sandbox, mount = setup
    hooks = _code_source_hook_options(
        SimpleNamespace(hook_matcher=lambda **k: SimpleNamespace(**k)),
        sandbox,
        SimpleNamespace(
            timeout_seconds=300, effective_tool_names=("Read", "Glob", "Grep"), mcp_bindings=()
        ),
        ToolCallBudget(20),
    )
    before = hooks["hooks"]["PreToolUse"][0].hooks[0]

    async def run():
        result = await before(
            {
                "tool_name": "Grep",
                "tool_input": {
                    "path": "source/src",
                    "pattern": "synthetic private pattern",
                    "output_mode": "count",
                },
            },
            "bad",
            None,
        )
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "output_mode" in reason and "count" in reason
        assert "synthetic private" not in reason
        events = [{"tool_name": "Grep", "tool_call_id": "bad", "status": "FAILED"}]
        mount.apply_denials(events)
        audited = normalize_tool_events(
            events, request={"protocol_version": "1.5", "mcp_servers": []}
        )[0]
        summary = tool_response_summary({"failure": audited["failure"]})
        assert summary["error_code"] == "CODE_SOURCE_SEARCH_INVALID"
        assert "output_mode" in summary["error"] and "不支持 count" in summary["error"]
        assert "synthetic private" not in str(audited)
        assert not mount.pending and not mount.answers.unavailable
        corrected = await before(
            {
                "tool_name": "Grep",
                "tool_input": {
                    "path": "source/src",
                    "pattern": "发布",
                    "output_mode": "files_with_matches",
                },
            },
            "corrected",
            None,
        )
        assert corrected["hookSpecificOutput"]["permissionDecision"] == "allow"
        await mount.failed("corrected")
        assert not mount.pending and not mount.search_lock.locked()

    asyncio.run(run())


def test_invalid_regex_is_actionable_and_cleans_temporary_files(setup):
    _, sandbox, mount = setup

    async def run():
        with pytest.raises(CodeKnowledgeError) as failure:
            await mount.before_native("Grep", {"path": "source/src", "pattern": "("}, "regex")
        assert failure.value.location == "regex"
        assert sandbox.usage() == (0, 0) and not mount.search_lock.locked()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("path", "source"),
    [
        (
            "src/zh-CN.js",
            "export default { password: '请输入密码', access_token: '访问令牌' };\n"
            "const splitError = '该批次质量状态不允许拆批！';\n",
        ),
        ("src/config.ts", "// ordinary configuration\nconst splitError = '批次不能拆批';\n"),
        ("src/token.cpp", '// ordinary field\nconst char *splitError = "批次不能拆批";\n'),
        (
            "src/Split.cpp",
            'const char *password = "synthetic-fixture-only";\n'
            'const char *splitError = "批次不能拆批";\n',
        ),
    ],
)
def test_authorized_source_names_and_content_reach_batch_search_and_read(setup, path, source):
    reader, sandbox, _ = setup
    add_file(reader, path, source.encode())
    batch = SourceSearchBatch(
        sandbox, reader, search_options({"pattern": "拆批", "output_mode": "files_with_matches"})
    )
    try:
        batch.prepare("src")
        original = str(reader.root / path)
        assert batch.skipped == 0 and list(batch.paths.values()) == [original]
        staged = sandbox.path / next(iter(batch.paths))
        assert staged.read_text() == source
        result = batch.render({"filenames": [str(staged)], "content": ""})["hookSpecificOutput"]
        assert result["updatedToolOutput"]["filenames"] == [original]
        assert "complete=true" in result["additionalContext"]
        assert reader.read(path, 1, 2)["text"] == source
        assert reader.read(path, 2, 1)["text"] == source.splitlines(keepends=True)[1]
    finally:
        batch.close()
    assert sandbox.usage() == (0, 0)


def test_closed_grant_stops_later_batches_and_cleans_every_file(setup, monkeypatch):
    reader, sandbox, mount = setup
    for n in range(80):
        add_file(reader, f"src/F{n:03}.cpp", b"irrelevant\n")
    original = SourceSearchBatch._filter

    def filter_then_revoke(batch, pending, deadline):
        original(batch, pending, deadline)
        mount.closing = True

    monkeypatch.setattr(SourceSearchBatch, "_filter", filter_then_revoke)

    async def run():
        with pytest.raises(CodeKnowledgeError, match="READS_CLOSED"):
            await mount.before_native(
                "Grep", {"path": "source/src", "pattern": "missing"}, "cancel"
            )
        assert sandbox.usage() == (0, 0) and not mount.pending and not mount.search_lock.locked()

    asyncio.run(run())


def test_split_error_trace_reaches_condition_and_state_definition(setup):
    reader, sandbox, _ = setup
    for n in range(70):
        add_file(reader, f"src/A{n:03}.cpp", b"// unrelated\n")
    add_file(reader, "src/Errors.h", 'ERR_SPLIT_QUALITY = "批次质量状态不允许拆批";\n'.encode())
    add_file(
        reader,
        "src/Quality.h",
        "enum Quality { Pending, Released, RiskReleased }; // 待检、放行、风险放行\n".encode(),
    )
    add_file(
        reader,
        "src/Split.cpp",
        b"void split(Quality quality) {\n if (quality != Released && quality != RiskReleased)\n  throw ERR_SPLIT_QUALITY;\n createChildBatch();\n}\n",
    )
    found = []
    for pattern in ("批次质量状态不允许拆批", "ERR_SPLIT_QUALITY", "enum Quality"):
        batch = SourceSearchBatch(
            sandbox, reader, search_options({"pattern": pattern, "glob": "*.{cpp,h}"})
        )
        try:
            batch.prepare("src")
            assert not batch.stopped_reason
            found.append({str(p).rsplit("/", 1)[-1] for p in batch.paths.values()})
        finally:
            batch.close()
    assert found == [{"Errors.h"}, {"Errors.h", "Split.cpp"}, {"Quality.h"}]
    branch = reader.read("src/Split.cpp", 1, 20)
    assert "quality != Released && quality != RiskReleased" in branch["text"]
    assert branch["text"].index("throw ERR_SPLIT_QUALITY") < branch["text"].index(
        "createChildBatch"
    )
    assert reader.read("src/Quality.h", 1, 20)["repository_content_hash"]


@pytest.mark.parametrize(
    "bound,value,reason",
    [
        ("MAX_SCAN_BYTES", 1, "byte_budget"),
        ("MAX_ENUMERATED", 1, "enumeration_budget"),
        ("MAX_SEARCH_SECONDS", 0, "time_budget"),
    ],
)
def test_scan_budgets_return_explicit_incomplete_and_release_cache(
    setup, monkeypatch, bound, value, reason
):
    import app.python_runtime.code_source_search as search

    reader, sandbox, _ = setup
    monkeypatch.setattr(search, bound, value)
    batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": "发布"}))
    try:
        batch.prepare("src")
        context = batch.render({"filenames": [], "content": ""})["hookSpecificOutput"][
            "additionalContext"
        ]
        assert f"stopped_reason={reason}" in context
        assert "complete=false" in context
    finally:
        batch.close()
    assert sandbox.usage() == (0, 0)


def test_oversized_dependency_does_not_abort_search_or_weaken_direct_read(setup, monkeypatch):
    import app.modules.knowledge.infrastructure.code_checkout_reader as reader_module
    from app.python_runtime.code_tool_errors import code_tool_failure

    reader, sandbox, _ = setup
    add_file(reader, "src/A-large.lib", b"x" * 2000)
    add_file(reader, "src/Z-rule.cpp", b"ERR_SPLIT_QUALITY\n")
    monkeypatch.setattr(reader_module, "MAX_FILE", 1024)
    batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": "ERR_SPLIT_QUALITY"}))
    try:
        batch.prepare("src")
        assert len(batch.paths) == 1 and batch.skipped == 1
        context = batch.render({"filenames": [], "content": ""})["hookSpecificOutput"][
            "additionalContext"
        ]
        assert "complete=false" in context and "A-large.lib" not in context
        with pytest.raises(CodeKnowledgeError, match="code_source_file_size_or_type"):
            reader.read("src/A-large.lib", 1, 1)
        assert (
            code_tool_failure("code_source_file_size_or_type")["code"]
            == "code_source_file_size_or_type"
        )
    finally:
        batch.close()
    assert sandbox.usage() == (0, 0)


def test_literal_search_reuses_verified_content_but_detects_changed_files(setup, monkeypatch):
    import app.modules.knowledge.infrastructure.code_checkout_reader as checkout

    reader, sandbox, _ = setup
    for n in range(35):
        add_file(reader, f"src/Other{n}.cpp", f"// ignored {n}".encode())
    calls = []
    decode = checkout.decode_source

    def counted(raw):
        calls.append(len(raw))
        return decode(raw)

    monkeypatch.setattr(checkout, "decode_source", counted)
    for pattern in ("发布|never", "reject"):
        batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": pattern}))
        try:
            batch.prepare("src")
            assert batch.scanned == 37 and batch._sequence == len(batch.paths) == 2
        finally:
            batch.close()
        assert len(calls) == 37
    (reader.root / "src/Other1.cpp").write_text("// changed")
    batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": "ignored"}))
    try:
        with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_DIRTY"):
            batch.prepare("src")
    finally:
        batch.close()


def test_regex_batches_count_quota_once_and_do_not_shortcut_case(setup, monkeypatch):
    reader, sandbox, _ = setup
    calls = []
    original = type(sandbox).partition_usage

    def census(self):
        calls.append(1)
        return original(self)

    monkeypatch.setattr(type(sandbox), "partition_usage", census)
    for n in range(35):
        add_file(reader, f"src/Other{n}.cpp", b"// ignored")
    for pattern, count in (("REJECT", 2), ("^//.*review", 1)):
        calls.clear()
        batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": pattern, "-i": True}))
        try:
            batch.prepare("src")
            assert batch.batches == len(calls) == 2
            assert len(batch.paths) == count
        finally:
            batch.close()


def test_batch_quota_failure_preserves_prior_reservations(setup):
    _, sandbox, _ = setup
    sandbox.limits = JobSandboxLimits(capacity_bytes=20, max_file_bytes=20)
    old = sandbox.reserve_runtime_artifact(relative_path="work/original.md", maximum_size_bytes=5)
    try:
        with pytest.raises(JobSandboxError, match="capacity"):
            sandbox.reserve_runtime_batch([("work/1.md", 10), ("work/2.md", 10)])
        assert set(sandbox._pending) == {old.token}
    finally:
        sandbox.release_runtime_artifact(old)


def test_resume_only_current_grant_and_measure_host_search(setup):
    reader, sandbox, mount = setup
    reader.grant.update(source_id="src", checkout_id="co")
    update = "mcp__knowledge__knowledge_svn_update"
    hooks = _code_source_hook_options(
        SimpleNamespace(hook_matcher=lambda **k: SimpleNamespace(**k)),
        sandbox,
        SimpleNamespace(
            timeout_seconds=300, effective_tool_names=("Read", "Grep", update), mcp_bindings=()
        ),
        ToolCallBudget(20),
    )["hooks"]
    before = hooks["PreToolUse"][0].hooks[0]
    compact = hooks["PreCompact"][0].hooks[0]

    async def run():
        mount.evidence.extend(f"ev-{n}" for n in range(10))
        await compact({}, None, None)
        grep = {
            "tool_name": "Grep",
            "tool_input": {"path": "source/src", "pattern": "private-search"},
        }
        result = (await before(grep, "scan", None))["hookSpecificOutput"]
        assert "ev-9" in result["additionalContext"] and "ev-0" not in result["additionalContext"]
        assert result["updatedInput"]["head_limit"] == 40
        await mount.after_native("scan", {"content": "", "filenames": []})
        assert not mount.resume_pending
        events = [{"status": "SUCCEEDED", "tool_call_id": "scan"}]
        mount.apply_denials(events)
        metrics = events[0]["source_metrics"]
        assert (
            metrics["scanned_files"] == 2 and metrics["duration_ms"] >= metrics["prepare_ms"] >= 0
        )
        assert metrics["lock_wait_ms"] >= 0 and "private-search" not in str(metrics)
        assert not mount._metrics
        identity = {"knowledge_base_id": "kb", "environment": "synthetic"}
        mount.answers.analyses["synthetic-analysis"] = identity
        args = {"source_id": "src", "checkout_id": "co", "revision": 7, **identity}
        assert await mount.investigation_hint(update, {**args, "environment": "other"}) == (
            "",
            False,
        )
        result = await before({"tool_name": update, "tool_input": args}, "again", None)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "synthetic-analysis" in str(result) and "ev-9" in str(result)
        assert await mount.investigation_hint(update, {**args, "revision": 8}) == ("", False)
        await compact({}, None, None)
        mount.check = lambda _: {**reader.grant, "revision": 8}
        result = await before(grep, "expired", None)
        assert (
            "ev-9" not in str(result)
            and result["hookSpecificOutput"]["permissionDecision"] == "deny"
        )

    asyncio.run(run())


def test_metadata_replacement_during_scan_fails_even_with_identical_bytes(setup):
    reader, sandbox, mount = setup
    metadata = reader.root / ".svn" / "wc.db"
    replacement = metadata.with_suffix(".replacement")
    replacement.write_bytes(metadata.read_bytes())
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_CHANGED"):
        with reader.search_session() as load:
            assert load("src/订单.cpp")
            replacement.replace(metadata)


def test_read_defaults_remain_overridable_and_evidence_is_rechecked(setup, monkeypatch):
    reader, _, mount = setup
    add_file(reader, "src/large.cpp", b"// line\n" * 500)
    args = {"file_path": "source/src/large.cpp"}
    calls = []
    read = reader.read

    def observe(*args):
        calls.append(1)
        return read(*args)

    monkeypatch.setattr(reader, "read", observe)

    async def run():
        result = await mount.before_native("Read", args, "r1")
        assert result["limit"] == 120 and len(calls) == 1
        (reader.root / "src/large.cpp").write_text("// changed")
        response = {
            "type": "text",
            "file": {
                "filePath": result["file_path"],
                "content": "fixture",
                "numLines": 120,
                "startLine": 1,
                "totalLines": 500,
            },
        }
        with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_DIRTY"):
            await mount.after_native("r1", response)
        assert len(calls) == 2 and not mount.evidence and not mount.pending

    assert mount.authorize("Read", {**args, "limit": 400})["limit"] == 400
    calls.clear()
    asyncio.run(run())


def test_index_reuses_large_verified_content_without_rereading_or_changing_proof(
    setup, monkeypatch
):
    import app.modules.knowledge.infrastructure.code_checkout_reader as module

    reader, sandbox, mount = setup
    add_file(reader, "src/target.cpp", b"// header\n" * 1400 + b"late_test\n")
    expected = reader.read("src/target.cpp", 1400, 2)
    reads = []
    read = module.read_stamped

    def count(*args):
        reads.append(1)
        return read(*args)

    monkeypatch.setattr(module, "read_stamped", count)
    for i, pattern in enumerate(("late_test", "missing|late_test", "late_t.st")):
        batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": pattern}))
        try:
            batch.prepare("src")
            assert batch.reused_files == (3 if i else 0)
            assert batch.first_lines == {str(reader.root / "src/target.cpp"): 1401}
            assert len(reads) == 6
        finally:
            batch.close()
    assert reader.read("src/target.cpp", 1400, 2) == expected and len(reads) == 8
    assert sandbox.usage() == (0, 0)


@pytest.mark.parametrize("change", ["mtime_reset", "pristine", "db", "link", "scope"])
def test_warm_index_rechecks_file_pristine_grant_and_database(setup, change):
    import os
    import sqlite3
    from hashlib import sha1

    reader, sandbox, _ = setup
    path = "src/Review.cpp"
    with reader.search_session() as load:
        assert load(path)
    target = reader.root / path
    before = target.stat()
    raw = target.read_bytes()
    if change == "mtime_reset":
        target.write_bytes(raw.replace(b"review", b"forged"))
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == "pristine":
        checksum = sha1(raw).hexdigest()
        (reader.root / f".svn/pristine/{checksum[:2]}/{checksum}.svn-base").write_bytes(b"bad")
    elif change == "db":
        with sqlite3.connect(reader.root / ".svn/wc.db") as db:
            db.execute("UPDATE NODES SET revision=8 WHERE local_relpath=?", (path,))
    elif change == "link":
        target.unlink()
        target.symlink_to(reader.root / "src/订单.cpp")
    else:
        reader.grant["allowed_paths"] = ["other"]
    with pytest.raises(CodeKnowledgeError):
        with reader.search_session() as load:
            load(path)
    assert sandbox.usage() == (0, 0)


def test_cache_full_and_warm_byte_budget_preserve_coverage(setup, monkeypatch):
    import app.modules.knowledge.infrastructure.code_checkout_reader as module
    import app.python_runtime.code_source_search as search

    reader, sandbox, _ = setup
    monkeypatch.setattr(module, "SEARCH_CACHE_ENTRIES", 1)
    for i in range(3):
        if i == 2:
            monkeypatch.setattr(search, "MAX_SCAN_BYTES", 1)
        batch = SourceSearchBatch(sandbox, reader, search_options({"pattern": "发布"}))
        try:
            batch.prepare("src")
            if i < 2:
                assert len(batch.paths) == 2 and batch.reused_files == i
            else:
                assert batch.stopped_reason == "byte_budget" and not batch.paths
                assert "complete=false" in str(batch.render({"filenames": []}))
            assert len(reader._index) == 1
        finally:
            batch.close()


@pytest.mark.parametrize(
    "pattern",
    [
        r"^alpha$",
        r"^Alph[ab]$",
        r"\bALPHA\b",
        r"\Aalpha",
        r"(?i)alpha",
        r"不存在|没有",
        r"^$",
        r"alpha\s*$",
        r"^\w+_rule$",
    ],
)
def test_batch_prefilter_agrees_with_individual_rg_files(setup, pattern):
    reader, sandbox, _ = setup
    for i, text in enumerate(["alpha", "Alpha\n", "alpha\n\n", "alpha_rule\n", ""]):
        add_file(
            reader,
            f"src/F{i}.ts",
            (text + "// abcdefghijklmnop\n" * 200 if i > 0 else text).encode(),
        )

    def run(full):
        batch = SourceSearchBatch(
            sandbox, reader, search_options({"pattern": pattern, "-i": True, "glob": "*.ts"})
        )
        if full:
            batch._prefilter = lambda candidates, deadline: candidates
        try:
            batch.prepare("src")
            return batch.first_lines, batch.skipped, batch.scanned, batch.stopped_reason
        finally:
            batch.close()

    assert run(True) == run(False)
    assert sandbox.usage() == (0, 0)


def test_source_control_char_classification_is_unchanged():
    from app.modules.knowledge.domain.code_text import decode_source

    for value in range(128):
        data = bytes([value])
        if value < 9 or 13 < value < 32:
            with pytest.raises(CodeKnowledgeError, match="CODE_SOURCE_BINARY"):
                decode_source(data)
        else:
            assert decode_source(data)[0] == chr(value)


def test_navigation_links_current_read_evidence_and_keeps_incomplete_search_open(setup):
    reader, sandbox, mount = setup
    add_file(reader, "src/other.dat", b"\0")
    add_file(reader, "src/last.cpp", b"// setup\n" * 45 + b"releaseRule();\n")
    checks = []

    def check(request):
        checks.append(request["action"])
        if request["action"] == "evidence":
            return {"evidence_id": "ev-unique", "svn_revision": 7}
        return deepcopy(reader.grant)

    mount.check = check

    async def grep(key):
        await mount.before_native(
            "Grep",
            {
                "path": "source/src",
                "pattern": "releaseRule|missing",
                "output_mode": "files_with_matches",
            },
            key,
        )
        batch = mount.searches[key]
        files = [str(sandbox.path / p) for p in batch.paths]
        original = await mount.after_native(key, {"filenames": files})
        payload = original["hookSpecificOutput"]
        assert payload["updatedToolOutput"]["filenames"] == [str(reader.root / "src/last.cpp")]
        msg = payload["additionalContext"]
        assert "complete=false" in msg and "other.dat" not in msg
        assert "releaseRule" not in msg
        return msg

    async def run():
        initial = await grep("g1")
        assert "#1 L46 offset=26" in initial
        assert "ev-unique" not in initial and "evidence" not in checks
        args = await mount.before_native(
            "Read", {"file_path": "source/src/last.cpp", "offset": 26, "limit": 40}, "r"
        )
        output = await mount.after_native(
            "r",
            {
                "type": "text",
                "file": {
                    "filePath": args["file_path"],
                    "content": "fixture",
                    "numLines": 21,
                    "startLine": 26,
                    "totalLines": 46,
                },
            },
        )
        assert (
            "releaseRule();" in output["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
        )
        again = await grep("g2")
        assert "#1 L46 已有 ev-unique" in again and "相同检索" in again and "覆盖不完整" in again
        assert checks.count("evidence") == 1
        assert await mount.before_native(
            "Read", {"file_path": "source/src/last.cpp", "offset": 1, "limit": 46}, "expand"
        )
        await mount.failed("expand")
        assert sandbox.usage() == (0, 0)

    asyncio.run(run())


def test_progress_keeps_early_evidence_and_does_not_hide_other_branches():
    from app.python_runtime.code_investigation import CodeInvestigation
    from app.python_runtime.code_search_options import search_options

    first = CodeInvestigation()
    second = CodeInvestigation()
    first.read("a.cpp", 1, 5, "ev-a")
    places = [("b.cpp", 4), ("a.cpp", 5), ("c.cpp", 100)]
    args = search_options({"pattern": "synthetic_only"})
    hint = first.search(args, 7000, places, False)
    assert "#1 L4 offset=1" in hint and "#2 L5 已有 ev-a" in hint
    assert "#3 L100 offset=80" in hint and "并行 Read" in hint
    assert "ev-a" not in second.search(args, 7000, places, False)
    assert "ev-a" not in first.search(args, 7000, [("a.cpp", 6)], False)
    follow = first.search({**args, "pattern": "follow_up"}, 7000, places, True)
    assert "合并" in follow and "覆盖不完整" in follow
    assert "synthetic_only" not in follow and "follow_up" not in follow
    first.read("a.cpp", 4, 8, "ev-b")
    for n in range(50):
        first.read(f"other-{n}.cpp", 1, 5, f"recent-{n}")

    metrics = {}
    hits = [("a.cpp", i) for i in (1, 5, 9)]
    hint = first.search(args, 7000, hits, True, metrics=metrics)
    assert "#1 L1 已有 ev-a" in hint and "#1 L5 已有 ev-b" in hint
    assert "#1 L9 offset=9" in hint
    assert metrics == {"located_lines": 3, "covered_locations": 2, "suggested_reads": 1}
    assert "ev-a" in first.read("a.cpp", 1, 2, "ev-recheck", metrics=metrics)
    first.read("a.cpp", 2, 10, "ev-expand", metrics=metrics)
    assert metrics["read_lines"] == 9 and metrics["overlap_lines"] == 7
    assert first.progress_counts == (54, 51, 4)
    assert second.progress_counts == (0, 0, 1)


@pytest.mark.parametrize(
    "pattern,expected", [("initial_symbol", "相同检索"), ("different_symbol", "已有多次检索")]
)
def test_progress_retains_early_search_and_scope_with_real_counts(pattern, expected):
    from app.python_runtime.code_investigation import CodeInvestigation

    progress = CodeInvestigation()
    original = {"path": "src/initial", "pattern": "initial_symbol", "glob": "*.py"}
    assert not progress.search(original, 512, [], False)
    for n in range(40):
        progress.search({**original, "path": f"src/other-{n}"}, 700, [], False)
    assert not progress.search({**original, "glob": "*.cpp"}, 512, [], False)
    query = {**original, "pattern": pattern}
    hint = progress.search(query, 512, [], True)
    assert expected in hint and "覆盖不完整" in hint
    assert "src/initial" not in hint and "symbol" not in hint
    assert progress.progress_counts == (0, 0, 43)
    assert not CodeInvestigation().search(query, 512, [], True)


def test_navigation_history_outlives_resume_summary_and_clears_after_save(setup):
    reader, _, mount = setup

    async def run():
        path = str(reader.root / "src/Review.cpp")
        for i in range(60):
            mount.progress.read(path, i + 1, i + 1, f"ev-{i}")
            mount.evidence.append(f"ev-{i} L{i + 1}-{i + 1}")
        mount.resume_pending = True
        summary, _ = await mount.investigation_hint("Grep", {})
        assert summary.count("ev-") == 8 and "ev-0 " not in summary
        hits = [(path, i) for i in range(1, 61)]
        hint = mount.progress.search({}, 1, hits, False)
        assert "已有 ev-0" in hint and hint.count("已有 ev-") == 4 and "仅列部分定位" in hint
        saved = SimpleNamespace(
            is_error=False,
            structured_content={"saved": True, "analysis_id": reader.grant["analysis_id"]},
        )
        await mount.after_mcp("knowledge_save_code_answer", saved, {})
        assert mount.progress.progress_counts == (0, 0, 0) and not mount.evidence
        fresh = mount.progress.search({}, 1, hits, False)
        assert "已有 ev-" not in fresh and "相同检索" not in fresh

    asyncio.run(run())


def test_merged_search_keeps_late_alternative_and_only_plans_visible_files(setup):
    reader, sandbox, mount = setup
    add_file(reader, "src/dense.cpp", b"dense\n" * 18 + b"//\n" * 281 + b"lateSymbol\n")
    add_file(reader, "src/unshown.cpp", b"//\n" * 181 + b"lateSymbol\n")

    async def run():
        await mount.before_native(
            "Grep",
            {
                "path": "source/src",
                "pattern": "dense|lateSymbol",
                "output_mode": "files_with_matches",
                "head_limit": 1,
            },
            "combined",
        )
        batch = mount.searches["combined"]
        files = [str(sandbox.path / p) for p in batch.paths]
        output = (await mount.after_native("combined", {"filenames": files}))["hookSpecificOutput"]
        hint = output["additionalContext"]
        assert "complete=false" in hint and "仅列部分定位" in hint
        assert "L1,2,3,4,5,6,7 offset=1 limit=50 词1" in hint
        assert "L300 offset=280 limit=64 词2" in hint and "L182" not in hint
        assert "dense|" not in hint and "并行 Read" in hint
        assert not mount.evidence and not mount.pending and sandbox.usage() == (0, 0)
        events = [{"tool_call_id": "combined", "status": "SUCCEEDED"}]
        mount.apply_denials(events)
        metrics = events[0]["source_metrics"]
        assert metrics["located_lines"] == 8 and metrics["suggested_reads"] == 2
        assert metrics["covered_locations"] == 0 and all(type(x) is int for x in metrics.values())

    asyncio.run(run())


def test_plan_trims_covered_ranges_without_merging_across_verified_branch(setup):
    _, _, mount = setup
    progress = mount.progress
    progress.read("a", 50, 70, "ev1")
    progress.read("a", 60, 80, "ev2")
    metrics = {}
    progress.read("a", 55, 74, "ev3", metrics=metrics)
    assert metrics == {"read_lines": 20, "overlap_lines": 20}
    hint = progress.search(
        {}, 2, [("a", i) for i in (38, 44, 63, 81, 220)] + [("b", 63)], False, metrics=metrics
    )
    assert "#1 L38,44 offset=18 limit=32" in hint
    assert "#1 L63 已有 ev3" in hint and "#1 L81 offset=81 limit=44" in hint
    assert "#2 L63 offset=43" in hint and "#1 L220 offset=200" in hint
    assert metrics["covered_locations"] == 1 and metrics["suggested_reads"] == 4
    more = progress.search({}, 5, [(str(x), 25) for x in range(6)], False)
    assert more.count("offset=") == 4 and "仅列部分定位" in more
    # 前四个文件重复命中第一个符号时，保留靠后的不同分支。
    terms = {str(i): {1 if i < 5 else 2: 25} for i in range(6)}
    rare = progress.search({}, 6, [(str(i), 25) for i in range(6)], False, terms=terms)
    assert rare.count("offset=") == 4 and "#6 L25 offset=5 limit=64 词2" in rare


def test_parallel_read_receipts_retain_call_identity_and_short_paths(setup):
    reader, sandbox, mount = setup

    def check(request):
        if request["action"] == "evidence":
            return {"evidence_id": "ev-" + request["evidence"]["tool_call_id"], "svn_revision": 7}
        return deepcopy(reader.grant)

    mount.check = check

    async def run():
        await mount.before_native("Grep", {"path": "source/src", "pattern": "发布.败"}, "g")
        response = {"content": "\n".join(p + ":2:发布失败" for p in mount.searches["g"].paths)}
        result = (await mount.after_native("g", response))["hookSpecificOutput"]
        assert "词1" not in result["additionalContext"]
        rows = result["updatedToolOutput"]["content"].splitlines()
        assert len(rows) == 2 and all(row.startswith("source/src/") for row in rows)
        for n, row in enumerate(rows):
            await mount.before_native("Read", {"file_path": row.split(":")[0]}, f"r{n}")
        for n in (1, 0):
            data = {
                "filePath": rows[n].split(":")[0],
                "content": "",
                "numLines": 3,
                "startLine": 1,
                "totalLines": 3,
            }
            output = await mount.after_native(f"r{n}", {"type": "text", "file": data})
            hint = output["hookSpecificOutput"]["additionalContext"]
            assert f"Read(r{n})" in hint and f"ev-r{n}" in hint
        assert not mount.pending and sandbox.usage() == (0, 0)

    asyncio.run(run())


def test_missing_path_after_grant_never_searches_root_or_repeats_update(setup):
    _, sandbox, mount = setup
    sdk = SimpleNamespace(hook_matcher=lambda **kwargs: SimpleNamespace(**kwargs))
    context = SimpleNamespace(
        timeout_seconds=300, effective_tool_names=("Glob", "Grep", "Read"), mcp_bindings=()
    )
    hooks = _code_source_hook_options(sdk, sandbox, context, ToolCallBudget(10))["hooks"]
    before = hooks["PreToolUse"][0].hooks[0]

    async def run():
        for tool in ("Glob", "Grep"):
            event = {"tool_name": tool, "tool_input": {"pattern": "synthetic"}}
            result = (await before(event, tool, None))["hookSpecificOutput"]
            assert result["permissionDecision"] == "deny"
            assert "CODE_SOURCE_DIRECTORY_REQUIRED" in result["permissionDecisionReason"]
            assert "knowledge_svn_update" not in str(result)
        assert not mount.searches and not mount.evidence and not mount.pending
        assert sandbox.normalize_source_alias("Grep", {"path": str(sandbox.path / "source")}) == {
            "path": "source"
        }
        invalid = str(sandbox.path / "source-other")
        assert sandbox.normalize_source_alias("Grep", {"path": invalid}) == {"path": invalid}

    asyncio.run(run())


def source_hooks(sandbox, budget, turns=None, extra_tools=()):
    sdk = SimpleNamespace(hook_matcher=lambda **kwargs: SimpleNamespace(**kwargs))
    context = SimpleNamespace(
        timeout_seconds=300,
        effective_tool_names=("Glob", "Grep", "Read", *extra_tools),
        mcp_bindings=(),
    )
    return {
        key: items[0].hooks[0]
        for key, items in _code_source_hook_options(sdk, sandbox, context, budget, turns)[
            "hooks"
        ].items()
    }


def test_glob_correction_preserves_denials_and_resets_on_success(setup):
    reader, sandbox, mount = setup
    budget = ToolCallBudget(7)
    hooks = source_hooks(sandbox, budget)

    async def glob(identifier, **args):
        event = {"tool_name": "Glob", "tool_input": {"pattern": "**/*.cpp", **args}}
        return (await hooks["PreToolUse"](event, identifier, None))["hookSpecificOutput"]

    async def run():
        first = await glob("missing", pattern="private-pattern")
        assert first["permissionDecision"] == "deny"
        reason = first["permissionDecisionReason"]
        assert (
            "CODE_SOURCE_DIRECTORY_REQUIRED" in reason and "pattern" in reason and "path" in reason
        )
        assert "private-pattern" not in reason and str(reader.root) not in reason
        assert "停止原样重试" in str(await glob("again", path="."))
        root = await glob("root", path="source")
        assert "CODE_SOURCE_GLOB_DIRECTORY_REQUIRED" in str(root) and "收窄" in str(root)
        assert not mount.pending and not mount.searches and budget.attempted == 3
        assert set(mount.tool_denials) == {"missing", "again", "root"}
        assert "停止原样重试" in str(await glob("broad", path="source"))
        corrected = await glob("ok", path="source/src")
        assert corrected["updatedInput"]["path"] == str(reader.root / "src")
        await mount.after_native("ok", {"filenames": [str(reader.root / "src/Review.cpp")]})
        assert "停止原样重试" not in str(await glob("fresh", path="source"))
        narrowed = await glob("prefix", path="source", pattern="src/**/*.cpp")
        assert narrowed["updatedInput"] == corrected["updatedInput"]
        await mount.after_native("prefix", {"filenames": []})
        assert budget.attempted == 7 and not mount.pending

    asyncio.run(run())


@pytest.mark.parametrize("state", ["scope", "escape", "link", "revoked", "closed"])
def test_glob_recovery_cannot_mask_path_or_lease_failure(setup, state):
    reader, sandbox, mount = setup
    hooks = source_hooks(sandbox, ToolCallBudget(5))
    path = "source/src"
    if state == "link":
        (reader.root / "src").rename(reader.root / "moved")
        (reader.root / "src").symlink_to(reader.root / "moved")
    elif state == "scope":
        path = "source/other"
    elif state == "escape":
        path = "source/../other"
    elif state == "revoked":
        mount.check = lambda _: dict(reader.grant, allowed_paths=[])
    else:
        mount.closing = True
    event = {"tool_name": "Glob", "tool_input": {"path": path, "pattern": "*.cpp"}}
    result = asyncio.run(hooks["PreToolUse"](event, "blocked", None))["hookSpecificOutput"]
    assert result["permissionDecision"] == "deny"
    assert "DIRECTORY_REQUIRED" not in str(result) and "pattern" not in str(result)
    assert not mount.pending and not mount.progress.last_glob_error


def test_directory_guidance_stays_out_of_grep_and_workspace_glob(setup):
    _, sandbox, mount = setup
    hooks = source_hooks(sandbox, ToolCallBudget(6))
    sandbox.code_notes_only = False
    (sandbox.path / "work/notes").mkdir(exist_ok=True)

    async def run():
        grep = {"tool_name": "Grep", "tool_input": {"pattern": "missing"}}
        denied = await hooks["PreToolUse"](grep, "grep", None)
        assert "CODE_SOURCE_DIRECTORY_REQUIRED" in str(denied)
        assert not mount.progress.last_glob_error and "pattern 只填" not in str(denied)
        for path in ("inputs", "work/notes"):
            event = {"tool_name": "Glob", "tool_input": {"path": path, "pattern": "*.md"}}
            result = (await hooks["PreToolUse"](event, path, None))["hookSpecificOutput"]
            assert result["permissionDecision"] == "allow"
            assert "additionalContext" not in result and not mount.pending
            assert await hooks["PostToolUse"](event, path, None) == {}

    asyncio.run(run())


def test_coverage_keeps_individual_proofs_gaps_and_unknown_end():
    from app.python_runtime.code_investigation import CodeInvestigation

    p = CodeInvestigation()
    path = "src/a.cpp"
    p.read(path, 35, 50, "B")
    p.read(path, 10, 30, "A")
    partial = p.coverage(path, 20, 45)
    assert "A L10-30" in partial and "B L35-50" in partial and "未读 L31-34" in partial
    assert p.coverage("other/a.cpp", 20, 45) == p.coverage(path, 31, 34) == ""
    assert "只定位起始行" in p.coverage(path, 20, None)
    assert "B " not in p.coverage(path, 20, None)
    p.read(path, 31, 32, "C")
    p.read(path, 32, 34, "D")
    assert "未读" not in p.coverage(path, 20, 45)
    metrics = {}
    hint = p.read(path, 20, 45, "recheck", metrics=metrics)
    assert "A L10-30" in hint and "D L32-34" in hint and "必要时重读" in hint
    assert metrics["read_lines"] == metrics["overlap_lines"] == 26
    for i in range(60, 200, 2):
        p.read(path, i, i, f"test-{i}")
    limited = p.coverage(path, 1, 220)
    assert "引用省略" in limited and "缺口省略" in limited and len(limited) < 800


def test_broad_route_counts_scanned_files_scopes_and_turns():
    from app.python_runtime.code_investigation import CodeInvestigation

    progress = CodeInvestigation()
    options = search_options({"pattern": "DO_NOT_COPY", "path": "src"})
    metrics = dict(index_fallback=1, pattern_fallback=3)
    assert not progress.route_hint(options, metrics, 511, 1)
    assert not progress.route_hint(options, {"index_used": 1}, 512, 1)
    hint = progress.route_hint(options, metrics, 512, 1)
    assert "跨目录" in hint and metrics["broad_hint"] == 1
    assert "DO_NOT_COPY" not in hint + str(metrics)
    assert not progress.route_hint(dict(options, path="other"), metrics, 513, 1)
    assert not progress.route_hint(options, metrics, 513, 2)
    assert progress.route_hint(dict(options, path="other"), metrics, 513, 2)
    assert progress.route_hint(options, dict(index_fallback=1, pattern_fallback=2), 512, 3)


def test_mistyped_grep_target_can_recover_in_same_grant(setup):
    reader, _, mount = setup

    async def run():
        with pytest.raises(CodeKnowledgeError, match="CODE_SOURCE_TARGET_NOT_FOUND"):
            await mount.before_native("Grep", dict(path="source/src/typo.cpp", pattern="ab"), "bad")
        assert not mount.closing and not mount.answers.unavailable and not mount.pending
        good = await mount.before_native("Read", {"file_path": "source/src/Review.cpp"}, "evidence")
        assert good["file_path"] == str(reader.root / "src/Review.cpp")
        await mount.failed("evidence")

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "parent",
        "duplicate",
        "orphan",
        "actual",
        "selected",
        "removed",
        "replaced",
        "link",
        "untracked",
        "outside",
        "traversal",
    ],
)
def test_absence_requires_stable_authorized_parent(tmp_path, case):
    import sqlite3

    reader = make_reader(tmp_path)
    db = reader.root / ".svn/wc.db"
    path = "src/missing"
    sql = {
        "parent": "DELETE FROM NODES WHERE local_relpath='src'",
        "duplicate": "INSERT INTO NODES SELECT * FROM NODES WHERE local_relpath='src'",
        "orphan": "INSERT INTO NODES(local_relpath) VALUES('src/missing/child')",
        "actual": "INSERT INTO ACTUAL_NODE VALUES('src/missing')",
    }
    expected = "CODE_CHECKOUT_DIRTY"
    if case in sql:
        with sqlite3.connect(db) as conn:
            conn.execute(sql[case])
        reader = type(reader)(tmp_path, reader.grant)
    elif case == "selected":
        reader.grant["allowed_paths"] = [path + "/subdir"]
        path += "/subdir/x"
    elif case == "removed":
        path = "src/Review.cpp"
        (reader.root / path).unlink()
    elif case == "replaced":
        data = db.read_bytes()
        db.rename(db.with_suffix(".old"))
        db.write_bytes(data)
        expected = "CODE_CHECKOUT_CHANGED"
    elif case == "link":
        (reader.root / path).symlink_to(reader.root / "other")
        expected = "CODE_SOURCE_PATH_DENIED"
    elif case == "untracked":
        path = "src/untracked.cpp"
    elif case == "outside":
        path = "other/missing"
        expected = "CODE_SOURCE_PATH_DENIED"
    else:
        path = "src/../missing"
        expected = "CODE_PATH_INVALID"
    with pytest.raises(CodeKnowledgeError, match=expected):
        reader.check_target(path)
        reader.tracked(path)


def test_missing_explicit_read_and_symbol_are_recoverable(setup):
    _, _, mount = setup

    async def run():
        with pytest.raises(CodeKnowledgeError, match="CODE_SOURCE_TARGET_NOT_FOUND"):
            await mount.before_native("Read", {"file_path": "source/src/absent.cpp"}, "a")
        with pytest.raises(CodeKnowledgeError, match="CODE_SOURCE_TARGET_NOT_FOUND"):
            await mount.lookup_symbol(dict(name="check", path="src/absent.cpp"), lambda: None)
        assert (
            mount.navigation_metrics["target_misses"] == 2
            and not mount.pending
            and not mount.closing
        )

    asyncio.run(run())


def test_terminal_discards_queued_search_and_late_read(setup):
    _, _, mount = setup

    async def run():
        await mount.before_native("Read", dict(file_path="source/src/Review.cpp"), "late")
        async with mount.search_lock:
            queued = asyncio.create_task(
                mount.before_native("Grep", dict(path="source/src", pattern="reject"), "waiting")
            )
            async with asyncio.timeout(3):
                while not mount.search_lock._waiters:
                    await asyncio.sleep(0.001)
            mount.terminate("CODE_CHECKOUT_DIRTY", "source")
        with pytest.raises(CodeKnowledgeError, match="INVESTIGATION_STOPPED"):
            await queued
        with pytest.raises(CodeKnowledgeError, match="INVESTIGATION_STOPPED"):
            await mount.after_native("late", {})
        assert not mount.pending and not mount.evidence and not mount.search_lock.locked()

    asyncio.run(run())
