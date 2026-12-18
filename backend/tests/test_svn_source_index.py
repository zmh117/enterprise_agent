"""Synthetic control and indexed comparisons. No business working copy."""

from pathlib import Path

import pytest

from app.python_runtime.code_source_search import SourceSearchBatch, search_options
from backend.tests.support.code_search_fixture import add_file
from backend.tests.test_code_source_search import setup as search_setup

setup = search_setup

SOURCES = {
    "src/Weight.h": "enum State { Hold, Done };\nclass Weight { public: bool accept(int qty); };",
    "src/Weight.cpp": """bool Weight::accept(int qty) {
    if (strictMode && qty > limit) throw "称重超出范围";
    return true;
}""",
    "src/Other.cpp": "class Other { public: bool accept(double qty) { return false; } };",
    "src/actions.js": "function submitWeight() { return api.accept(qty); }",
    "src/view.vue": "<button @click='submitWeight'>提交称重</button>",
    "other/private.cpp": "bool accept() { return true; }",
}
CASES = [
    ("称重超出范围", {"Weight.cpp": [2]}),
    ("strictMode|State", {"Weight.cpp": [2], "Weight.h": [1]}),
    ("accept", {"Other.cpp": [1], "Weight.cpp": [1], "Weight.h": [2], "actions.js": [1]}),
    ("submitWeight", {"actions.js": [1], "view.vue": [1]}),
    ("missingSymbol", {}),
]


@pytest.fixture
def project(setup):
    reader, sandbox, mount = setup
    reader.grant.update(
        source_id="fixture", checkout_id="test-checkout", generation=1, selected_paths=[""]
    )
    for path, value in SOURCES.items():
        add_file(reader, path, (value + "\n").encode())
    return reader, sandbox, mount


def search(project, pattern, **kwargs):
    reader, sandbox, _ = project
    batch = SourceSearchBatch(sandbox, reader, search_options(dict(pattern=pattern, **kwargs)))
    try:
        batch.prepare("src")
        return {Path(p).name: lines for p, lines in batch.locations.items()}, batch
    finally:
        batch.close()


def test_control_evidence_map(project, monkeypatch):
    monkeypatch.delenv("CODE_SOURCE_INDEX_ENABLED", raising=False)
    for pattern, expected in CASES:
        actual, batch = search(project, pattern)
        assert list(actual.items()) == list(expected.items())
        assert not batch.stopped_reason
    reader = project[0]
    for path, source in SOURCES.items():
        if path.startswith("src/"):
            assert reader.verified_text(path)["text"] == source + "\n"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "gb18030"])
def test_shared_representation(project, encoding):
    import sqlite3

    reader = project[0]
    path = "src/Encoding.cpp"
    raw = "中文 $Rev$\n".encode(encoding)
    add_file(reader, path, raw)
    (reader.root / path).write_bytes("中文 $Rev: 7 $\r\n".encode(encoding))
    with sqlite3.connect(reader.root / ".svn/wc.db") as db:
        db.execute(
            "UPDATE NODES SET properties=? WHERE local_relpath=?",
            (b"(svn:eol-style native svn:keywords Rev)", path),
        )
    info = reader.verified_text(path)
    assert info["text"] == "中文 $Rev$\n"
    with reader.search_session() as load:
        assert load(path) == info["text"].encode()
    assert reader.read(path, 1, 1)["repository_content_hash"] == info["repository_content_hash"]


@pytest.mark.parametrize("collision", ["link", "mode", "foreign"])
def test_index_storage_is_reserved(tmp_path, collision):
    from app.modules.knowledge.domain.code_answers import code_path
    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
    from app.modules.knowledge.infrastructure.code_source_index import directory

    with pytest.raises(CodeKnowledgeError):
        code_path(".source-index/a")
    dest = tmp_path / ".source-index"
    if collision == "link":
        dest.symlink_to(tmp_path)
    else:
        dest.mkdir()
        dest.chmod(0o750 if collision == "foreign" else 0o777)
    with pytest.raises((ValueError, OSError)):
        directory(tmp_path, "one", create=True)
    assert not (dest / "one").exists()


def publish(reader):
    from app.modules.knowledge.infrastructure.code_source_index_builder import build

    reader.grant["source_index_sha256"] = build(reader.root.parent, reader.grant, lambda: None)


def test_build_and_delta(project, monkeypatch):
    from app.modules.knowledge.infrastructure import (
        code_source_index as ix,
        code_source_tags as tags,
    )
    import sqlite3

    reader = project[0]
    batches = []

    def extract(db, batch, check):
        batches.extend(batch)
        db.executemany("UPDATE source_files SET symbols=1 WHERE id=?", [(k,) for k, _, _ in batch])

    monkeypatch.setattr(tags, "extract", extract)
    add_file(reader, "src/file.bin", b"\0unsupported")
    publish(reader)

    def rows():
        with ix.open_snapshot(reader.root.parent, reader.grant, lambda: None) as db:
            assert db.execute(
                "SELECT x FROM source_fts WHERE source_fts MATCH '称重超'"
            ).fetchall() == [(None,)]
            return db.execute("SELECT path,hash,skip FROM source_files ORDER BY path").fetchall()

    original = rows()
    assert batches and any(row[-1] == "CODE_SOURCE_BINARY" for row in original)
    assert not any("untracked" in row[0] for row in original)
    batches.clear()
    publish(reader)
    assert not batches and rows() == original
    add_file(reader, "src/new.cpp", b"int uniqueName;")
    publish(reader)
    assert len(batches) == 1
    with sqlite3.connect(reader.root / ".svn/wc.db") as db:
        db.execute("DELETE FROM NODES WHERE local_relpath='src/new.cpp'")
    publish(reader)
    assert original == rows()


@pytest.fixture
def indexed(project, monkeypatch):
    import json
    from app.modules.knowledge.infrastructure import code_source_tags as tags

    def simulated(root, names, check):
        rows = []
        for n in names:
            body = (root / n).read_text()
            if "accept(" in body and not n.endswith(".js"):
                scope = "Weight" if "Weight" in body else "Other"
                rows.append(
                    dict(
                        _type="tag",
                        path=n,
                        kind="prototype" if n.endswith(".h") else "function",
                        name="accept",
                        line=2 if n.endswith(".h") else 1,
                        scope=scope,
                    )
                )
        return b"\n".join(json.dumps(item).encode() for item in rows)

    monkeypatch.setattr(tags, "_run", simulated)
    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "true")
    reader = project[0]
    for i in range(25):
        add_file(reader, f"src/irrelevant{i}.cpp", b"// common checkXYZ")
    publish(reader)
    return project


@pytest.mark.parametrize("pattern,expected", CASES)
def test_match_control(indexed, pattern, expected):
    actual, batch = search(indexed, pattern)
    assert list(actual.items()) == list(expected.items())
    assert batch.navigation_metrics["index_used"] == 1
    assert batch.navigation_metrics["index_excluded"] >= 25
    assert not batch.stopped_reason
    assert len(batch.locations) == len(expected)


@pytest.mark.parametrize(
    "pattern,opts",
    [
        ("称|strictMode", {}),
        ("a.c.pt", {}),
        ("ACCEPT", {"-i": True}),
        ("common", {}),
        ("发", {}),
    ],
)
def test_fallback_equal(indexed, pattern, opts, monkeypatch):
    a, batch = search(indexed, pattern, **opts)
    assert batch.navigation_metrics["index_fallback"]
    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "false")
    assert a == search(indexed, pattern, **opts)[0]


@pytest.mark.parametrize("issue", ["digest", "generation", "missing", "corrupt", "scope"])
def test_derived_mismatch_scans(indexed, issue):
    r = indexed[0]
    if issue == "generation":
        r.grant["generation"] += 1
    elif issue == "scope":
        r.grant["selected_paths"] = ["src"]
    elif issue == "missing":
        del r.grant["source_index_sha256"]
    elif issue == "digest":
        r.grant["source_index_sha256"] = "f" * 64
    else:
        f = next((r.root.parent / ".source-index" / "test-checkout").glob("*.db"))
        f.chmod(0o640)
        f.write_bytes(b"bad")
        f.chmod(0o440)
    a, batch = search(indexed, "strictMode")
    assert a == {"Weight.cpp": [2]} and batch.navigation_metrics["index_fallback"]


@pytest.mark.parametrize("issue", ["working", "base", "metadata", "link"])
@pytest.mark.parametrize("pattern", ["newState", r"\bnewState\b"])
def test_negative_hit_still_checks_source(indexed, issue, pattern):
    import os
    import sqlite3
    from hashlib import sha1
    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError

    r = indexed[0]
    p = r.root / "src/irrelevant0.cpp"
    if issue == "base":
        sha = sha1(p.read_bytes()).hexdigest()
        (r.root / f".svn/pristine/{sha[:2]}/{sha}.svn-base").write_bytes(b"!")
    elif issue == "link":
        p.unlink()
        p.symlink_to(r.root / "src/Weight.cpp")
    elif issue == "metadata":
        with sqlite3.connect(r.root / ".svn/wc.db") as db:
            db.execute("UPDATE NODES SET revision=8 WHERE local_relpath='src/irrelevant0.cpp'")
    else:
        old = p.stat()
        p.write_bytes(p.read_bytes().replace(b"checkXYZ", b"newState"))
        os.utime(p, ns=(old.st_atime_ns, old.st_mtime_ns))
    with pytest.raises(CodeKnowledgeError):
        search(indexed, pattern)


def test_lookup_rechecks_scope_and_never_proves(indexed):
    from app.python_runtime.source_lookup import lookup
    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError

    reader = indexed[0]
    result = lookup(reader, {"name": "accept"}, lambda: None)
    assert result["status"] == "partial"
    assert [item["path"] for item in result["matches"]] == [
        "source/src/Other.cpp",
        "source/src/Weight.cpp",
        "source/src/Weight.h",
    ]
    assert "evidence" not in str(result) and "strictMode" not in str(result)
    assert len(lookup(reader, {"name": "accept", "scope": "Weight"}, lambda: None)["matches"]) == 2
    for opt in ({"path": "other"}, {"path": "../src"}, {"revision": 8}, {"path": "/tmp"}):
        with pytest.raises(CodeKnowledgeError):
            lookup(reader, dict(name="accept", **opt), lambda: None)


def test_symbol_bridge_local_only(indexed, monkeypatch):
    import asyncio
    import json
    from backend.tests.test_knowledge_runtime_dispatch import bridge, Remote
    from app.python_runtime import source_lookup

    monkeypatch.setenv("CODE_INVESTIGATION_BRANCHES", "0")
    mount = indexed[2]
    mount.capability = {"contract": "code-source-capability/v3"}

    async def run():
        b = bridge(Remote(), source_guard=mount)
        try:
            assert b.symbol_enabled
            answer = await b.call_tool(source_lookup.NAME, {"name": "accept"})
            assert not answer.is_error and len(json.loads(answer.content[0].text)["matches"]) == 3
            assert not mount.pending and not mount.evidence
            mount.grant = None
            assert (await b.call_tool(source_lookup.NAME, {"name": "accept"})).is_error
        finally:
            await b.close()

    asyncio.run(run())


def test_cleanup_does_not_cross_checkout(indexed, tmp_path):
    from app.modules.knowledge.infrastructure.code_source_index_builder import cleanup
    from app.modules.knowledge.infrastructure.code_source_index import directory

    root = indexed[0].root.parent
    other = directory(root, "unrelated", create=True)
    mine = directory(root, "test-checkout")
    link = mine / "foreign"
    link.symlink_to(other)
    with pytest.raises(ValueError):
        cleanup(root, "test-checkout")
    link.unlink()
    cleanup(root, "test-checkout")
    cleanup(root, "test-checkout")
    assert not mine.exists() and other.exists()


@pytest.mark.parametrize(
    "invalid", [{"line": 0}, {"end": 9}, {"path": "untrusted.cpp"}, {"scope": "x\n"}]
)
def test_invalid_tags_never_escape(invalid):
    import json
    from app.modules.knowledge.infrastructure.code_source_tags import parse

    tag = {"_type": "tag", "path": "1.cpp", "name": "accept", "kind": "function", "line": 1}
    with pytest.raises((ValueError, KeyError)):
        parse(json.dumps(tag | invalid).encode(), {"1.cpp": (1, 4)})


def test_coverage_of_sparse_text_and_oversized(project, monkeypatch):
    from app.modules.knowledge.infrastructure import code_source_index as ix, code_checkout_reader

    reader = project[0]
    reader.grant.update(selected_paths=["src"])
    monkeypatch.setattr(code_checkout_reader, "MAX_FILE", 256)
    add_file(reader, "src/large.cpp", b"x" * 257)
    add_file(reader, "src/file.dat", b"\x00binary")
    publish(reader)
    with ix.open_snapshot(reader.root.parent, reader.grant, lambda: None) as db:
        assert db.execute("SELECT files,covered FROM index_metadata").fetchone() == (9, 7)
        assert not db.execute(
            "SELECT path FROM source_files WHERE path LIKE 'other/%' OR path LIKE '%untracked%'"
        ).fetchall()
        assert db.execute(
            "SELECT path,x FROM source_files JOIN source_fts ON source_fts.rowid=source_files.id WHERE source_fts MATCH 'ict'"
        ).fetchall() == [("src/Weight.cpp", None)]
    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "true")
    actual, batch = search(project, "strictMode")
    assert actual == {"Weight.cpp": [2]} and batch.skipped == 2
    actual, batch = search(project, r"\bstrictMode\b")
    assert actual == {"Weight.cpp": [2]} and batch.skipped == 2


def test_same_content_rename_properties_and_format_reindex(indexed, monkeypatch):
    import sqlite3
    from app.modules.knowledge.infrastructure import (
        code_source_index as ix,
        code_source_tags as tags,
    )

    reader = indexed[0]
    calls = []
    run = tags._run

    def traced(tmp, names, check):
        calls.extend(names)
        return run(tmp, names, check)

    monkeypatch.setattr(tags, "_run", traced)
    with sqlite3.connect(reader.root / ".svn/wc.db") as db:
        db.execute(
            "UPDATE NODES SET properties=? WHERE local_relpath='src/Weight.cpp'",
            (b"(svn:eol-style native)",),
        )
        db.execute("UPDATE NODES SET revision=8")
        db.execute("DELETE FROM NODES WHERE local_relpath='src/Other.cpp'")
    reader.grant.update(revision=8, generation=2)
    add_file(reader, "src/Renamed.cpp", (SOURCES["src/Other.cpp"] + "\n").encode())
    with sqlite3.connect(reader.root / ".svn/wc.db") as db:
        db.execute("UPDATE NODES SET revision=8")

    def snapshot():
        publish(reader)
        with ix.open_snapshot(reader.root.parent, reader.grant, lambda: None) as db:
            symbols = db.execute(
                "SELECT path,name,scope,role,start FROM source_symbols JOIN source_files ON file_id=id ORDER BY path,name"
            ).fetchall()
        return symbols, search(indexed, "accept")[0]

    delta = snapshot()
    assert len(calls) == 2 and "Renamed.cpp" in delta[1] and "Other.cpp" not in delta[1]
    calls.clear()
    monkeypatch.setattr(ix, "FORMAT", ("upgrade",))
    assert snapshot() == delta and len(calls) > 20


def test_symbol_quota_is_per_authorized_scope(indexed):
    from app.python_runtime.source_lookup import lookup

    reader = indexed[0]
    for prefix in ("other", "src"):
        for n in range(35):
            add_file(reader, f"{prefix}/{n:02}.cpp", b"int accept() { return 1; }")
    publish(reader)
    result = lookup(reader, {"name": "accept"}, lambda: False)
    assert result["truncated"] and len(result["matches"]) == 32
    assert [h["path"] for h in result["matches"]] == [f"source/src/{n:02}.cpp" for n in range(32)]
    assert all(h["end"] is None for h in result["matches"])
    assert (
        lookup(reader, {"name": "accept", "path": "src/Weight.h"}, lambda: False)["matches"][0][
            "role"
        ]
        == "declaration"
    )
    missing = lookup(reader, {"name": "absent"}, lambda: False)
    assert not missing["matches"]
    for response in (result, missing):
        assert "Grep 查实际引用" in response["hint"] and "Read" in response["hint"]
        assert "evidence" not in str(response)


def test_missing_index_recommends_scoped_fallback(project, monkeypatch):
    from app.python_runtime.source_lookup import lookup

    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "true")
    result = lookup(project[0], {"name": "accept"}, lambda: None)
    assert result["status"] == "unavailable" and not result["matches"]
    assert "Grep" in result["hint"] and "Read" in result["hint"]
    assert "evidence" not in str(result)


def test_expired_query_budget_and_publish_budget(indexed, monkeypatch):
    from app.python_runtime import source_lookup
    from app.modules.knowledge.infrastructure import code_source_index_builder as builder

    reader = indexed[0]
    metrics = {}
    assert not source_lookup.exclusions(reader, "src", (b"accept",), lambda: False, 0, metrics)
    assert metrics["index_fallback"] == 4
    row = dict(reader.grant, id="test-checkout", relative_dir="checkout")
    assert (
        builder.refresh(
            reader.root.parent, row, dict(row, operative_revision=7), lambda: False, 1e-10
        )
        is None
    )
    assert search(indexed, "strictMode")[0] == {"Weight.cpp": [2]}
    assert not list(reader.root.parent.rglob(".build-*"))


def test_cancel_and_timeout_reap_parser(tmp_path, monkeypatch):
    import subprocess
    from app.modules.knowledge.infrastructure import code_source_tags as tags
    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
    import sys

    saved = []
    spawn = subprocess.Popen

    def launch(args, **kw):
        assert "--options=NONE" in args and set(kw["env"]) == {"HOME", "TMPDIR", "LC_ALL"}
        proc = spawn([sys.executable, "-c", "import time; time.sleep(20)"], **kw)
        saved.append(proc)
        return proc

    monkeypatch.setattr(tags.subprocess, "Popen", launch)

    def revoke():
        raise CodeKnowledgeError("CODE_OPERATION_LEASE_LOST")

    with pytest.raises(CodeKnowledgeError):
        tags._run(tmp_path, ["1.cpp"], revoke)
    from types import SimpleNamespace

    clock = iter([0, 8])
    monkeypatch.setattr(tags, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(TimeoutError):
        tags._run(tmp_path, ["1.cpp"], lambda: False)
    assert len(saved) == 2 and all(p.returncode is not None for p in saved)


def test_cancellation_keeps_save_waiting_and_grant_revocation_closes(indexed, monkeypatch):
    import asyncio
    from threading import Event
    from app.python_runtime import source_lookup
    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
    from backend.tests.test_code_answer_finalization import bind
    from backend.tests.test_knowledge_save_diagnostics import save_args

    reader, _, mount = indexed
    started = Event()
    release = Event()
    original = source_lookup.lookup

    def blocked(*args):
        started.set()
        assert release.wait(4)
        return original(*args)

    monkeypatch.setattr(source_lookup, "lookup", blocked)
    arguments = dict(save_args(), analysis_id=reader.grant["analysis_id"])
    bind(mount.answers, arguments["analysis_id"])

    async def run():
        task = asyncio.create_task(mount.lookup_symbol({"name": "accept"}, lambda: False))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        save = asyncio.create_task(mount.before_mcp("knowledge_save_code_answer", arguments))
        await asyncio.sleep(0.03)
        assert mount.pending and not save.done() and not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(save, 2)
        assert not mount.pending
        with pytest.raises(CodeKnowledgeError):
            await mount.lookup_symbol({"name": "accept"}, lambda: False)
        assert all(isinstance(v, int) for v in mount.symbol_metrics.values())

    asyncio.run(run())


def test_narrowed_grant_stops_symbol_and_save(indexed):
    import asyncio
    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError

    reader, _, mount = indexed
    mount.check = lambda _: dict(reader.grant, allowed_paths=["src/Weight.h"])
    with pytest.raises(CodeKnowledgeError, match="GRANT_CHANGED"):
        asyncio.run(mount.lookup_symbol({"name": "accept"}, lambda: None))
    assert mount.answers.unavailable and mount.closing and not mount.pending


def test_remote_cannot_supply_derived_symbol(monkeypatch):
    import asyncio
    from app.python_runtime import source_lookup
    from backend.tests.test_knowledge_runtime_dispatch import Remote, bridge
    from app.shared.exceptions import NonRetryableExecutionError

    async def run():
        b = bridge(Remote())
        original = b._rpc

        async def replace(method, *args, **kw):
            result = await original(method, *args, **kw)
            if method == "tools/list":
                result["tools"].append(
                    dict(name=source_lookup.NAME, inputSchema=source_lookup.SCHEMA)
                )
            return result

        monkeypatch.setattr(b, "_rpc", replace)
        try:
            assert not b.symbol_enabled
            with pytest.raises(NonRetryableExecutionError):
                await b.connect()
        finally:
            await b.close()

    asyncio.run(run())


def test_disk_reserve_prevents_new_publication_and_retry_keeps_old(indexed, monkeypatch):
    from types import SimpleNamespace
    from app.modules.knowledge.infrastructure import code_source_index_builder as builder

    reader = indexed[0]
    g = reader.grant

    def recheck():
        return builder.refresh(
            reader.root.parent,
            dict(g, id=g["checkout_id"], relative_dir=g["directory"]),
            dict(g, operative_revision=7, branch_path="/trunk"),
            lambda: None,
            10,
        )

    with monkeypatch.context() as m:
        m.setattr(builder.shutil, "disk_usage", lambda *_: SimpleNamespace(free=0))
        assert recheck() is None
    assert search(indexed, "strictMode")[1].navigation_metrics["index_used"] == 1
    g["source_index_sha256"] = recheck()
    assert search(indexed, "strictMode")[1].navigation_metrics["index_used"] == 1


@pytest.mark.parametrize("indexed_mode", [False, True])
def test_scripted_source_investigation_requires_read_for_all_entries(
    indexed, monkeypatch, indexed_mode
):
    """Replay a model's tool sequence. A prototype alone cannot settle this case."""
    import asyncio
    from app.python_runtime import source_lookup

    reader, _, mount = indexed
    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", str(int(indexed_mode)))
    proofs = []

    def check(request):
        if request["action"] == "grant":
            return dict(reader.grant)
        assert request["action"] == "evidence"
        proofs.append(request["evidence"])
        return {"evidence_id": f"proof-{len(proofs)}", "svn_revision": reader.grant["revision"]}

    mount.check = check

    async def run():
        if indexed_mode:
            hints = await mount.lookup_symbol({"name": "accept"}, lambda: None)
            assert {h["role"] for h in hints["matches"]} == {"definition", "declaration"}
            assert not proofs
            for name in (".*", "a|b", "^Weight", "x/y"):
                from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError

                with pytest.raises(CodeKnowledgeError):
                    source_lookup.lookup(reader, {"name": name}, lambda: None)
        refs, _ = search(indexed, "accept|submitWeight|strictMode")
        assert not proofs and set(refs) == {
            "Weight.cpp",
            "Weight.h",
            "Other.cpp",
            "actions.js",
            "view.vue",
        }
        observed = {}
        for n, name in enumerate(refs):
            call = f"review-{n}"
            args = await mount.before_native("Read", {"file_path": "source/src/" + name}, call)
            result = await mount.after_native(
                call,
                dict(
                    type="text",
                    file=dict(
                        filePath=args["file_path"],
                        content="untrusted",
                        numLines=1,
                        startLine=1,
                        totalLines=1,
                    ),
                ),
            )
            observed[name] = result["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
        assert "strictMode && qty > limit" in observed["Weight.cpp"]
        assert observed["Weight.cpp"].index("throw") < observed["Weight.cpp"].index("return true")
        assert "return false" in observed["Other.cpp"] and "double" in observed["Other.cpp"]
        assert "submitWeight" in observed["view.vue"] and "api.accept" in observed["actions.js"]
        assert {p["relative_path"] for p in proofs} == {"src/" + name for name in refs}
        assert all("text" not in proof and proof["read_content_hash"] for proof in proofs)

    asyncio.run(run())


def test_symbol_post_hook_links_only_prior_verified_read(indexed):
    import asyncio
    from app.modules.agent.domain.runtime import ToolCallBudget
    from app.python_runtime import source_lookup
    from backend.tests.test_code_source_search import source_hooks

    reader, sandbox, mount = indexed
    hooks = source_hooks(sandbox, ToolCallBudget(8), extra_tools=(source_lookup.SDK_NAME,))
    mount.check = lambda v: (
        dict(evidence_id="verified-weight", svn_revision=7)
        if v["action"] == "evidence"
        else reader.grant.copy()
    )

    async def run():
        event = {
            "tool_name": "Read",
            "tool_input": {"file_path": "source/src/Weight.cpp", "limit": 1},
        }
        pre = await hooks["PreToolUse"](event, "read", None)
        path = pre["hookSpecificOutput"]["updatedInput"]["file_path"]
        read = {
            "type": "text",
            "file": dict(filePath=path, content="", numLines=1, startLine=1, totalLines=4),
        }
        output = await hooks["PostToolUse"]({**event, "tool_response": read}, "read", None)
        assert "source/src/Weight.cpp" in output["hookSpecificOutput"]["additionalContext"]

        args = {"name": "accept", "scope": "Weight"}
        symbol = {"tool_name": source_lookup.SDK_NAME, "tool_input": args}
        assert await hooks["PostToolUse"](symbol, "forged", None) == {}
        pre = await hooks["PreToolUse"](symbol, "symbol", None)
        result = await mount.lookup_symbol(pre["hookSpecificOutput"]["updatedInput"], lambda: None)
        assert "verified-weight" not in str(result) and "evidence" not in str(result)
        context = await hooks["PostToolUse"](symbol, "symbol", None)
        hint = context["hookSpecificOutput"]["additionalContext"]
        assert "候选 #1 已读 verified-weight L1-1" in hint and "只定位起始行" in hint
        assert "候选 #2" not in hint and str(reader.root) not in hint
        assert await hooks["PostToolUse"](symbol, "again", None) == {}

        await mount.lookup_symbol(args, lambda: None)
        mount.check = lambda _: dict(reader.grant, generation=99)
        blocked = await hooks["PostToolUse"](symbol, "revoked", None)
        assert blocked["decision"] == "block" and "verified-weight" not in str(blocked)
        assert not mount.pending and mount.closing

    asyncio.run(run())


def _navigation_case(indexed, monkeypatch, mode):
    import time
    from app.modules.agent.domain.runtime import ToolCallBudget
    from app.modules.knowledge.infrastructure.code_answer_store import CodeAnswerStore
    from app.python_runtime.code_answer_finalization import CriticalReview
    from app.python_runtime.turn_budget import TurnBudget
    from backend.tests.test_knowledge_save_diagnostics import save_args

    reader, _, mount = indexed
    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "false" if mode == "disabled" else "true")
    grant = dict(reader.grant, capability_hash="f" * 64)
    if mode == "unavailable":
        grant.pop("source_index_sha256")
    mount.capability = dict(
        contract="code-source-capability/v3", capability_hash=grant["capability_hash"]
    )
    mount.reader = mount.grant = None
    budget = ToolCallBudget(20)
    mount.critical_review = CriticalReview(
        TurnBudget(15, 20, ("Read",)), budget, time.monotonic() + 90
    )
    proofs, saved = [], []
    save = save_args()
    save["analysis_id"] = grant["analysis_id"]
    scope = dict(knowledge_base_id=save["knowledge_base_id"], environment=save["environment"])
    poll_name = "knowledge_get_source_operation"
    save_name = "knowledge_save_code_answer"

    def check(request):
        if request["action"] == "grant":
            return grant.copy()
        if request["action"] == "quiesce":
            return {"state": "validating"}
        assert request["action"] == "evidence" and "text" not in request["evidence"]
        proofs.append(request["evidence"])
        return {"evidence_id": f"proof-{len(proofs)}", "svn_revision": 7}

    async def rpc(method, params, **kwargs):
        if params["name"] == "knowledge_search":
            value = dict(
                **scope,
                source_kind="code",
                requested_revision=7,
                search_id="initial",
                checkout_id=grant["checkout_id"],
                source_id=grant["source_id"],
            )
        elif params["name"] == "knowledge_svn_update":
            value = dict(state="queued", analysis_id=grant["analysis_id"], svn_revision=7)
        elif params["name"] == poll_name:
            value = dict(state="succeeded", source_access=grant)
        else:
            assert params["name"] == save_name
            result = params["arguments"]["result"]
            CodeAnswerStore._result(result)
            saved.append(result)
            value = dict(
                saved=True,
                analysis_id=grant["analysis_id"],
                index_state="pending"
                if result["support_status"] == "supported"
                else "not_applicable",
            )
        return {"content": [], "structuredContent": value}

    mount.check = check
    return budget, proofs, saved, save, scope, rpc


async def _admit_outcomes(tool, scope, question, target):
    found = await tool("knowledge_search", "search", dict(**scope, query=question, svn_revision=7))
    assert not found.is_error
    source = found.structured_content
    result = await tool(
        "knowledge_svn_update",
        "admit",
        dict(
            **scope,
            search_id=source["search_id"],
            source_id=source["source_id"],
            checkout_id=source["checkout_id"],
            revision=7,
            required_outcomes=[target],
            request_key="admission",
            reason="合成结果核验",
        ),
    )
    assert not result.is_error and result.structured_content["state"] == "queued"


async def _navigate_symbols(tool, client, mode, scope, proofs):
    import json
    from app.python_runtime import source_lookup

    admission = await tool(
        "knowledge_get_source_operation", "poll", dict(**scope, operation_id="op")
    )
    assert not admission.is_error and "source/src" in admission.content[1].text
    assert client.symbol_enabled == (mode != "disabled")
    if client.symbol_enabled:
        args = {"name": "accept", "scope": "Weight"}
        if mode == "indexed":
            args["path"] = "src/Weight.cpp"
        located = await tool(source_lookup.NAME, "lookup", args)
        payload = json.loads(located.content[0].text)
        assert payload["status"] == mode and "evidence" not in str(payload)
        assert all(h["scope"] == "Weight" for h in payload["matches"])
    assert not proofs


async def _recover_and_search(pre, hooks, reader, mount, mode, proofs):
    denied = await pre("Glob", "bad", {"pattern": "*.cpp"})
    assert "CODE_SOURCE_DIRECTORY_REQUIRED" in str(denied)
    corrected = await pre("Glob", "good", {"pattern": "*.cpp", "path": "source/src"})
    assert "proof-1" in corrected["additionalContext"]
    await mount.after_native("good", {"filenames": [str(reader.root / "src/Weight.cpp")]})
    await hooks["PreCompact"]({}, None, None)
    grep = await pre(
        "Grep",
        "grep",
        {"pattern": "strictMode", "path": "source/src", "output_mode": "files_with_matches"},
    )
    assert "proof-1" in grep["additionalContext"]
    batch = mount.searches["grep"]
    assert bool(batch.navigation_metrics.get("index_used")) == (mode in {"partial", "indexed"})
    hit = await mount.after_native("grep", {"filenames": list(batch.paths)})
    assert "已有 proof-1 L1-4" in hit["hookSpecificOutput"]["additionalContext"]
    assert len(proofs) == 1


async def _read_rule(pre, hooks, key):
    args = {"file_path": "source/src/Weight.cpp", "offset": 1, "limit": 4}
    request = (await pre("Read", key, args))["updatedInput"]
    file = dict(filePath=request["file_path"], content="", numLines=4, startLine=1, totalLines=4)
    result = await hooks["PostToolUse"](
        {"tool_name": "Read", "tool_response": {"type": "text", "file": file}}, key, None
    )
    text = result["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
    assert "strictMode && qty > limit" in text and "return true" in text


async def _navigation_sequence(indexed, monkeypatch, mode, complete=False):
    from app.python_runtime import source_lookup
    from backend.tests.test_code_source_search import source_hooks
    from backend.tests.test_knowledge_runtime_dispatch import Remote, bridge

    reader, sandbox, mount = indexed
    budget, proofs, saved, save, scope, rpc = _navigation_case(indexed, monkeypatch, mode)
    poll_name = "knowledge_get_source_operation"
    save_name = "knowledge_save_code_answer"
    prefix = "mcp__knowledge_mcp__"
    client = bridge(Remote(), source_guard=mount)
    monkeypatch.setattr(client, "_rpc", rpc)
    extra = [prefix + k for k in (poll_name, save_name, "knowledge_search", "knowledge_svn_update")]
    if client.symbol_enabled:
        extra.append(source_lookup.SDK_NAME)
    hooks = source_hooks(sandbox, budget, extra_tools=extra)

    async def pre(name, key, args):
        event = {"tool_name": name, "tool_input": args}
        return (await hooks["PreToolUse"](event, key, None))["hookSpecificOutput"]

    async def tool(name, key, args):
        decision = await pre(prefix + name, key, args)
        return await client.call_tool(name, decision["updatedInput"])

    try:
        target = "严格模式拒绝条件" if complete else "现场阈值"
        await _admit_outcomes(tool, scope, save["question"], target)
        await _navigate_symbols(tool, client, mode, scope, proofs)
        save["result"]["coverage"]["outcome_claims"] = {target: None}
        await _read_rule(pre, hooks, "entry")
        for i in range(2):
            denial = await pre(
                "Glob", f"mistake-{i}", {"pattern": "*.cpp", "path": "source/src/missing"}
            )
            reason = denial["permissionDecisionReason"]
            assert "CODE_SOURCE_TARGET_NOT_FOUND" in reason and ("核对路径" in reason) == (not i)
            assert len(proofs) == 1 and mount.evidence and not mount.closing
        await _recover_and_search(pre, hooks, reader, mount, mode, proofs)
        save["result"].update(
            support_status="partial", unknowns=[{"critical": True, "reason": target + "未核验"}]
        )
        claim = save["result"]["claims"][0]
        claim.update(conclusion="严格模式且数量超过阈值时拒绝", evidence_ids=["proof-1"])
        first = await tool(save_name, "attempt", save)
        assert (
            first.structured_content["error_code"] == "CODE_CRITICAL_REVIEW_REQUIRED" and not saved
        )
        await _read_rule(pre, hooks, "review")
        claim["evidence_ids"].append("proof-2")
        if complete:
            save["result"].update(
                support_status="supported", unknowns=[], answer=claim["conclusion"]
            )
            save["result"]["coverage"]["outcome_claims"][target] = claim["claim_id"]
        final = await tool(save_name, "save", save)
        assert not final.is_error and final.structured_content["index_state"] == (
            "pending" if complete else "not_applicable"
        )
        assert saved == [save["result"]] and saved[0]["support_status"] == (
            "supported" if complete else "partial"
        )
        assert [p["tool_call_id"] for p in proofs] == ["entry", "review"]
        assert mount.critical_review.metrics["status"] == (
            "new_evidence_cited" if complete else "unresolved"
        )
        assert mount.answers.coverage_metrics["required"] == 1
        assert not mount.pending and mount.grant is None and not mount.evidence
        assert budget.attempted == 12 + int(client.symbol_enabled)
    finally:
        await client.close()


@pytest.mark.parametrize("mode", ["indexed", "disabled", "partial", "unavailable"])
def test_navigation_to_partial_save_with_required_review(indexed, monkeypatch, mode):
    """隔离 SDK 钩子与知识桥。合成现场阈值未知，任何索引状态都不能升格。"""
    import asyncio

    asyncio.run(_navigation_sequence(indexed, monkeypatch, mode))


def test_navigation_to_verified_save_after_review(indexed, monkeypatch):
    import asyncio

    asyncio.run(_navigation_sequence(indexed, monkeypatch, "indexed", complete=True))


@pytest.mark.parametrize(
    "pattern,expected",
    [
        (r"\bsubmitWeight\s*\(", {"actions.js": [1]}),
        ("称重", {"Weight.cpp": [2], "view.vue": [1]}),
        ("重超", {"Weight.cpp": [2]}),
        ("发布", {"Review.cpp": [2], "订单.cpp": [2]}),
        ("称重|strictMode", {"Weight.cpp": [2], "view.vue": [1]}),
        (r"Weight::accept\(", {"Weight.cpp": [1]}),
        (r"api\.accept\(", {"actions.js": [1]}),
        (r"^function|称重超出范围", {"Weight.cpp": [2], "actions.js": [1]}),
        (
            r"\bstrictMode\b|\bsubmitWeight\b",
            {"Weight.cpp": [2], "actions.js": [1], "view.vue": [1]},
        ),
        (r"strictMode$", {}),
        (r"\b发布失败\b", {"Review.cpp": [2], "订单.cpp": [2]}),
    ],
)
@pytest.mark.parametrize("mode", ["content", "files_with_matches"])
def test_required_terms_only_filter_candidates(indexed, monkeypatch, pattern, expected, mode):
    actual, batch = search(indexed, pattern, output_mode=mode)
    assert batch.navigation_metrics["index_used"] == 1
    if batch.navigation_metrics.get("pair_used"):
        assert (
            batch.navigation_metrics["pattern_kind"] == 1
            and batch.navigation_metrics["pair_considered"]
        )
    else:
        assert batch.navigation_metrics["pattern_kind"] == 2
    assert batch.navigation_metrics["index_excluded"] >= 25
    assert bool(batch.term_lines) == (pattern == "称重|strictMode") and not batch.stopped_reason
    assert batch.options["pattern"] == pattern
    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "false")
    control, original = search(indexed, pattern, output_mode=mode)
    assert list(actual.items()) == list(control.items())
    assert actual == expected
    assert batch.scanned < original.scanned and batch.scan_bytes < original.scan_bytes


@pytest.mark.parametrize(
    "pattern,opts,reason",
    [
        (r"\baccept\b|ok", {}, 2),
        (r"\baccept\b|", {}, 3),
        ("accept|other|one|two|three|four|five|six|seven", {}, 3),
        (r"(?i)accept", {}, 3),
        (r"(strict)?Mode", {}, 3),
        (r"accept?", {}, 3),
        (r"accept|[a-z]", {}, 3),
        (r"accept\|strictMode", {}, 3),
        (r"\bACCEPT\b", {"-i": True}, 1),
        (r"api.accept", {}, 3),
    ],
)
def test_unsafe_regex_branches_fall_back_together(indexed, monkeypatch, pattern, opts, reason):
    actual, batch = search(indexed, pattern, **opts)
    assert batch.navigation_metrics["index_fallback"] == 1
    assert batch.navigation_metrics["pattern_fallback"] == reason
    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "false")
    expected, original = search(indexed, pattern, **opts)
    assert list(actual.items()) == list(expected.items())
    assert (batch.scanned, batch.scan_bytes, batch.stopped_reason) == (
        original.scanned,
        original.scan_bytes,
        original.stopped_reason,
    )


@pytest.mark.parametrize("pattern", ["[", r"\baccept\b|\q", r"accept("])
def test_invalid_regex_stays_invalid(indexed, monkeypatch, pattern):
    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError

    for flag in ("true", "false"):
        monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", flag)
        with pytest.raises(CodeKnowledgeError, match="CODE_SOURCE_SEARCH_INVALID"):
            search(indexed, pattern)
        assert indexed[1].usage() == (0, 0)


def test_regex_respects_type_glob_and_stale_snapshot(indexed, monkeypatch):
    args = dict(pattern=r"\baccept\b", type="cpp", glob="**/Weight.*")
    expected = {"Weight.cpp": [1], "Weight.h": [2]}
    assert search(indexed, **args)[0] == expected
    indexed[0].grant["source_index_sha256"] = "f" * 64
    actual, batch = search(indexed, **args)
    assert batch.navigation_metrics["index_fallback"] == 4
    assert actual == expected


@pytest.mark.parametrize("limit", ["MAX_SCAN_BYTES", "MAX_ENUMERATED"])
def test_regex_filter_keeps_budget_and_cleanup(indexed, monkeypatch, limit):
    from app.python_runtime import code_source_search

    monkeypatch.setattr(code_source_search, limit, 1)
    _, sandbox, mount = indexed

    async def run():
        args = dict(pattern=r"\bstrictMode\b", path="source/src")
        await mount.before_native("Grep", args, "limited")
        assert mount.searches["limited"].navigation_metrics["index_used"]
        result = await mount.after_native("limited", {"filenames": []})
        assert "complete=false" in result["hookSpecificOutput"]["additionalContext"]
        assert mount._metrics["limited"]["index_truncated"] == 1
        assert not mount.pending and not mount.search_lock.locked()
        assert sandbox.usage() == (0, 0)

    import asyncio

    asyncio.run(run())


def test_regex_filter_incomplete_output_and_timeout_recovery(indexed, monkeypatch):
    from app.modules.knowledge.infrastructure import code_source_index

    reader, sandbox, _ = indexed
    pattern = r"\baccept\b"
    batch = SourceSearchBatch(sandbox, reader, search_options(dict(pattern=pattern, head_limit=1)))
    try:
        batch.prepare("src")
        result = batch.render({"filenames": list(batch.paths)})
        assert "complete=false" in result["hookSpecificOutput"]["additionalContext"]
        assert len(result["hookSpecificOutput"]["updatedToolOutput"]["filenames"]) == 1
    finally:
        batch.close()

    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(code_source_index, "open_snapshot", timeout)
    actual, fallback = search(indexed, pattern)
    assert actual == CASES[2][1] and fallback.navigation_metrics["index_fallback"] == 4
    assert sandbox.usage() == (0, 0)


async def _route(mount, pattern, call, *, branch=False, turn=0, path="source/src", **extra):
    from app.python_runtime.code_investigation import CodeInvestigation

    args = dict(pattern=pattern, path=path, output_mode="files_with_matches", **extra)
    native = await mount.before_native("Grep", args, call)
    assert native["pattern"] == pattern
    mount.pending[call]["grep_turn"] = turn
    batch = mount.searches[call]
    result = await mount.after_native(
        call,
        {"filenames": list(batch.paths)},
        **({"progress": CodeInvestigation(), "evidence": {}} if branch else {}),
    )
    hook = result["hookSpecificOutput"]
    assert "lookup_source_symbol" not in str(hook["updatedToolOutput"])
    shown = "lookup_source_symbol" in hook["additionalContext"]
    assert shown == bool(mount._metrics[call].get("symbol_hint"))
    return shown


def test_targeted_symbol_routes_deduplicate_without_implicit_calls(indexed):
    import asyncio

    _, _, mount = indexed
    mount.navigation_guide(symbols=True)

    async def run():
        assert await _route(mount, "submitWeight", "first", turn=1)
        assert not await _route(mount, "strictMode", "same-turn", turn=1)
        assert not await _route(mount, r"\bsubmitWeight\b", "repeat", turn=2)
        assert await _route(mount, "strictMode", "second", turn=3)
        assert await _route(mount, r"\baccept\s*\(", "third", turn=4)
        assert not await _route(mount, "Order_State", "extra", turn=5)
        assert mount.symbol_metrics["calls"] == 0 and not mount.evidence
        assert mount.navigation_metrics["symbol_suggestions"] == 3

    asyncio.run(run())


def test_targeted_symbol_routes_skip_ineligible_and_already_located(indexed, monkeypatch):
    import asyncio

    reader, _, mount = indexed

    async def run():
        mount.navigation_guide(symbols=False)
        assert not await _route(mount, "submitWeight", "off")
        mount.navigation_guide(symbols=True)
        assert not await _route(mount, "submitWeight", "branch", branch=True)
        assert not await _route(mount, "submitWeight", "case", **{"-i": True})
        assert not await _route(mount, "submitWeight", "file", path="source/src/actions.js")
        assert not await _route(mount, "称重超出范围", "label")
        assert not await _route(mount, "submitWeight|strictMode", "mixed")
        mount.progress.read(str(reader.root / "src/Weight.cpp"), 1, 2, "read")
        assert not await _route(mount, "strictMode", "covered")
        result = await mount.lookup_symbol({"name": "submitWeight"}, lambda: None)
        assert result["matches"] == []
        assert not await _route(mount, "submitWeight", "checked")
        sha = reader.grant.pop("source_index_sha256")
        assert not await _route(mount, "MissingRule", "no-digest")
        reader.grant["source_index_sha256"] = sha
        monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "false")
        assert not await _route(mount, "MissingRule", "disabled")
        assert mount.navigation_metrics["symbol_suggestions"] == 0
        assert mount.symbol_metrics["calls"] == 1

    asyncio.run(run())


def test_symbol_hint_state_expires_with_authorization(indexed):
    import asyncio
    from types import SimpleNamespace

    reader, _, mount = indexed
    mount.navigation_guide(symbols=True)

    async def run():
        assert await _route(mount, "strictMode", "first")
        await mount.after_mcp(
            "knowledge_save_code_answer",
            SimpleNamespace(
                is_error=False,
                structured_content=dict(analysis_id=reader.grant["analysis_id"], saved=True),
            ),
            {},
        )
        assert not mount.symbol_enabled
        mount.capability = {"capability_hash": "f" * 64}
        reader.grant.update(analysis_id="new", capability_hash="f" * 64)
        await mount.after_mcp(
            "knowledge_get_source_operation",
            SimpleNamespace(
                is_error=False,
                structured_content={"state": "succeeded", "source_access": dict(reader.grant)},
            ),
            {},
        )
        mount.navigation_guide(symbols=True)
        assert await _route(mount, "strictMode", "next")
        assert not mount.evidence and mount.symbol_metrics["calls"] == 0

    asyncio.run(run())


def test_virtual_dispatch_and_macros_still_need_real_references(indexed):
    import asyncio

    reader, _, mount = indexed
    add_file(
        reader,
        "src/Dispatch.cpp",
        b"#define CHECK_WEIGHT(x) x.accept(1)\nvoid invoke(Weight& w) { CHECK_WEIGHT(w); }\n",
    )
    add_file(reader, "src/Dispatch.h", b"struct Sink { virtual bool accept(int)=0; };\n")
    publish(reader)
    mount.navigation_guide(symbols=True)

    async def run():
        assert await _route(mount, "CHECK_WEIGHT", "macro")
        absent = await mount.lookup_symbol({"name": "CHECK_WEIGHT"}, lambda: None)
        assert not absent["matches"] and absent["status"] == "partial"
        assert not mount.evidence
        sites, _ = search(indexed, r"\bCHECK_WEIGHT\b")
        assert sites == {"Dispatch.cpp": [1, 2]}
        assert "CHECK_WEIGHT(w)" in reader.read("src/Dispatch.cpp", 2, 1)["text"]
        targets, _ = search(indexed, r"\baccept\s*\(")
        assert "Dispatch.h" in targets and "Other.cpp" in targets
        assert "virtual" in reader.read("src/Dispatch.h", 1, 1)["text"]
        assert not mount.evidence

    asyncio.run(run())


def test_han_bit_collisions_never_remove_candidates():
    from app.modules.knowledge.infrastructure.code_source_index import pair_bit, han_bitmap

    pairs = ["一" + chr(0x4E00 + i) for i in range(2049)]
    assert len(set(map(pair_bit, pairs))) < len(pairs)
    assert len(han_bitmap("")) == 256
    bitmap = han_bitmap("称重超")
    for pair in ("称重", "重超"):
        pos, bit = pair_bit(pair)
        assert bitmap[pos] & 1 << bit


def test_visible_symbol_prompt_is_only_for_unique_unlocated_calls():
    from app.python_runtime.code_investigation import CodeInvestigation

    progress = CodeInvestigation()
    for line in (
        "while(test);",
        "if(ready)",
        "// comment();",
        "foo();\nbar();",
        "foo(bar());",
        "class X {",
    ):
        assert not progress.visible_call(line, 1, {})
    hint = progress.visible_call("return obj.checkStatus(private_data);", 1, {})
    assert "lookup_source_symbol" in hint and "private" not in hint
    assert not progress.visible_call("checkStatus();", 2, {})
    assert not progress.visible_call("bool valid() {\n return true;\n}\nvalid();", 2, {})
    progress.symbol_checked("prior", unavailable=False)
    assert not progress.visible_call("prior();", 2, {})
    assert not progress.visible_call("another();", 1, {})
    assert progress.visible_call("another();", 2, {})
    assert progress._checked_names != progress._symbol_names


def test_qualified_symbol_suggestion_requires_ambiguous_locations(indexed):
    _, sandbox, _ = indexed
    batch = SourceSearchBatch(
        sandbox, indexed[0], search_options(dict(pattern=r"Weight::accept\("))
    )
    assert not batch.definition_name()
    batch.navigation_metrics.update(located_lines=2)
    assert batch.definition_name() == "accept"


def test_verified_read_suggests_once_without_executing_lookup(indexed):
    import asyncio

    reader, _, mount = indexed
    mount.navigation_guide(symbols=True)
    mount.check = lambda q: (
        dict(evidence_id="read-proof", svn_revision=7)
        if q["action"] == "evidence"
        else reader.grant.copy()
    )
    # Synthesize an independently verified one-line call in a controlled reader response.
    read = reader.read
    reader.read = lambda *a: dict(read(*a), text="return checkInventory(item);")

    async def run():
        for i in range(2):
            call = f"verified-{i}"
            args = await mount.before_native(
                "Read", dict(file_path="source/src/Weight.cpp", limit=1), call
            )
            mount.pending[call]["read_turn"] = i + 1
            result = await mount.after_native(
                call,
                dict(
                    type="text",
                    file=dict(
                        filePath=args["file_path"],
                        content="",
                        numLines=1,
                        startLine=1,
                        totalLines=4,
                    ),
                ),
            )
            context = result["hookSpecificOutput"]["additionalContext"]
            assert ("lookup_source_symbol" in context) == (i == 0)
            assert "checkInventory" not in context and "read-proof" in context
        assert (
            mount.symbol_metrics["calls"] == 0
            and mount.navigation_metrics["read_symbol_suggestions"] == 1
        )

    asyncio.run(run())
