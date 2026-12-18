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
        ("称重|strictMode", {}),
        ("a.c.pt", {}),
        ("ACCEPT", {"-i": True}),
        ("common", {}),
        ("发布", {}),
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
def test_negative_hit_still_checks_source(indexed, issue):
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
        search(indexed, "newState")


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
    assert not lookup(reader, {"name": "absent"}, lambda: False)["matches"]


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

    reader, _, mount = indexed
    started = Event()
    release = Event()
    original = source_lookup.lookup

    def blocked(*args):
        started.set()
        assert release.wait(4)
        return original(*args)

    monkeypatch.setattr(source_lookup, "lookup", blocked)
    monkeypatch.setattr(type(mount.answers), "prepare", lambda *_: None)

    async def run():
        task = asyncio.create_task(mount.lookup_symbol({"name": "accept"}, lambda: False))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        save = asyncio.create_task(
            mount.before_mcp(
                "knowledge_save_code_answer", {"analysis_id": reader.grant["analysis_id"]}
            )
        )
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
