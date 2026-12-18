"""Short-transaction coordination tests; PostgreSQL concurrency is verified separately."""

from dataclasses import replace

import pytest

from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from backend.tests.support.runtime import container
from backend.tests.support.code_answers import analysis_context, code_configuration, confirm


@pytest.fixture
def workspace(tmp_path):
    runtime = container()
    try:
        yield runtime, *code_configuration(runtime, tmp_path)
    finally:
        runtime.database.close()


def test_same_revision_readers_share_and_block_any_update(workspace):
    runtime, store, source, checkout, _ = workspace
    a = analysis_context(runtime, source, checkout, key="a")
    b = analysis_context(runtime, source, checkout, key="b")
    first = confirm(store, a, store.begin(a, "a"))
    second = confirm(store, b, store.begin(b, "b"))
    assert first["generation"] == second["generation"] == 0
    assert store.require_reader(a, first["id"])["state"] == "reading"
    assert store.require_reader(b, second["id"])["state"] == "reading"
    writer = analysis_context(runtime, source, checkout, key="writer", revision=101)
    with pytest.raises(CodeKnowledgeError, match="WORKSPACE_BUSY"):
        store.begin(writer, "writer")
    assert store.row("code_checkout", checkout["id"])["verified_revision"] == 100


def test_expired_reader_is_not_released_and_cancelling_one_keeps_other(workspace):
    runtime, store, source, checkout, _ = workspace
    a = analysis_context(runtime, source, checkout, key="a")
    b = analysis_context(runtime, source, checkout, key="b")
    first = confirm(store, a, store.begin(a, "a"))
    second = confirm(store, b, store.begin(b, "b"))
    store.db.execute(
        f"UPDATE {store.t('code_analysis')} SET lease_until='2000-01-01T00:00:00+00:00' WHERE id=?",
        (first["id"],),
    )
    with pytest.raises(CodeKnowledgeError, match="CODE_READ_GRANT_EXPIRED"):
        store.require_reader(a, first["id"])
    with pytest.raises(CodeKnowledgeError, match="CODE_EXECUTION_NOT_QUIESCED"):
        store.release_stopped(a, first["id"])
    store.db.execute(
        "UPDATE agent_runtime_invocation SET execution_quiesced_at=? WHERE invocation_id=?",
        ("2026-11-09T00:00:00+00:00", a.invocation_id),
    )
    store.release_stopped(a, first["id"])
    assert store.require_reader(b, second["id"])["read_released_at"] is None
    writer = analysis_context(runtime, source, checkout, key="writer", revision=101)
    with pytest.raises(CodeKnowledgeError, match="WORKSPACE_BUSY"):
        store.begin(writer, "writer")


def test_writer_blocks_new_readers_then_atomically_becomes_reader(workspace):
    runtime, store, source, checkout, _ = workspace
    a = analysis_context(runtime, source, checkout, key="a", revision=101)
    first = store.begin(a, "a")
    assert first["read_acquired_at"] is None
    assert store.row("code_checkout", checkout["id"])["writer_operation_id"] is not None
    b = analysis_context(runtime, source, checkout, key="b", revision=101)
    with pytest.raises(CodeKnowledgeError, match="WORKSPACE_BUSY"):
        store.begin(b, "b")
    first = confirm(store, a, first)
    assert first["generation"] == 1
    assert store.row("code_checkout", checkout["id"])["writer_operation_id"] is None
    second = confirm(store, b, store.begin(b, "b"))
    assert second["generation"] == 1
    assert store.require_reader(a, first["id"])["requested_revision"] == 101


def test_replay_single_active_analysis_and_context_identity(workspace):
    runtime, store, source, checkout, _ = workspace
    a = analysis_context(runtime, source, checkout)
    first = store.begin(a, "request")
    assert store.begin(a, "request")["id"] == first["id"]
    with pytest.raises(CodeKnowledgeError, match="CODE_IDEMPOTENCY_CONFLICT"):
        store.begin(replace(a, revision=101), "request")
    with pytest.raises(CodeKnowledgeError, match="CODE_ANALYSIS_ALREADY_ACTIVE"):
        store.begin(replace(a, revision=101), "different")
    with pytest.raises(CodeKnowledgeError, match="CODE_EXECUTION_MISMATCH"):
        store.begin(replace(a, owner_instance_id="other-owner"), "request")


def test_registration_rejects_nested_and_symlink_aliases(workspace):
    _, store, source, _, root = workspace
    (root / "mes" / "nested").mkdir()
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_OVERLAP"):
        store.register_checkout(
            source_id=source,
            root_key="code-svn-checkout",
            root=root,
            relative_dir="mes/nested",
            selected_paths=[""],
        )
    (root / "alias").symlink_to(root / "mes", target_is_directory=True)
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_PATH_INVALID"):
        store.register_checkout(
            source_id=source,
            root_key="code-svn-checkout",
            root=root,
            relative_dir="alias",
            selected_paths=[""],
        )


def test_idle_maintenance_only_verifies_registered_scope(workspace, monkeypatch):
    from types import SimpleNamespace
    from contextlib import nullcontext
    from app.cli import rebuild_source_index as maintenance

    runtime, store, source, checkout, root = workspace
    access = SimpleNamespace(
        checkout_connection=lambda *_: {"id": "original"},
        entry=lambda ref, _: ref,
        client=lambda *_: nullcontext(SimpleNamespace(source=None)),
    )
    checks = []

    def pinned(_, path, paths, physical_key):
        assert path == root / "mes" and paths == [""] and physical_key == checkout["physical_key"]

        def inspect(revision):
            checks.append(revision)
            return dict(operative_revision=revision, selected_paths=paths)

        return SimpleNamespace(inspect=inspect)

    monkeypatch.setenv("CODE_SOURCE_INDEX_ENABLED", "true")
    monkeypatch.setattr(maintenance, "SvnWorkingCopy", pinned)
    outcomes = iter([None, "c" * 64])
    monkeypatch.setattr(maintenance, "refresh", lambda *_: next(outcomes))

    def rebuild():
        maintenance.rebuild(store, checkout["id"], "code-resource", root, access, root)

    with pytest.raises(CodeKnowledgeError, match="INDEX_UNAVAILABLE"):
        rebuild()
    assert store.row("code_checkout", checkout["id"])["source_index_sha256"] is None
    rebuild()
    current = store.row("code_checkout", checkout["id"])
    assert current["source_index_sha256"] == "c" * 64 and current["generation"] == 0
    ctx = analysis_context(runtime, source, checkout)
    analysis = confirm(store, ctx, store.begin(ctx, "read"))
    with pytest.raises(CodeKnowledgeError, match="WORKSPACE_BUSY"):
        rebuild()
    assert checks == [100, 100] and store.require_reader(ctx, analysis["id"])["state"] == "reading"


def test_rolled_back_or_late_update_cannot_authorize_an_orphan(workspace):
    from datetime import timedelta
    from app.modules.agent.infrastructure.runtime_pool_store import database_now, timestamp

    runtime, store, source, checkout, _ = workspace
    ctx = analysis_context(runtime, source, checkout, revision=101)
    analysis = store.begin(ctx, "write")
    op = store.row("code_checkout", checkout["id"])["writer_operation_id"]
    store.db.execute(
        f"UPDATE {store.t('code_svn_operation')} SET state='running',owner_instance_id='writer',claim_version=1,lease_until=?,started_at=? WHERE id=?",
        (
            timestamp(database_now(store.db) + timedelta(seconds=30)),
            timestamp(database_now(store.db)),
            op,
        ),
    )

    def publish(claim):
        store.confirm_reading(ctx, op, owner="writer", claim=claim, source_index_sha256="b" * 64)

    with pytest.raises(CodeKnowledgeError, match="LEASE_LOST"):
        publish(0)
    with pytest.raises(RuntimeError, match="synthetic abort"):
        with store.db.unit_of_work():
            publish(1)
            raise RuntimeError("synthetic abort")
    row = store.row("code_checkout", checkout["id"])
    assert row["source_index_sha256"] is None and row["writer_operation_id"] == op
    assert store.row("code_analysis", analysis["id"])["read_acquired_at"] is None


@pytest.mark.parametrize("revision", [100, 101])
def test_required_outcomes_survive_admission_and_are_isolated(workspace, revision):
    from app.modules.knowledge.infrastructure.code_checkout_store import json_value

    runtime, store, source, checkout, _ = workspace
    ctx = analysis_context(runtime, source, checkout, key="a", revision=revision)
    row = store.begin(ctx, "start", outcomes=("A", "B"))
    for changed in [(), ("A",), ("A", "C"), ("A", "B", "C")]:
        with pytest.raises(CodeKnowledgeError, match="CODE_IDEMPOTENCY_CONFLICT"):
            store.begin(ctx, "start", outcomes=changed)
    first = confirm(store, ctx, row)
    other = analysis_context(runtime, source, checkout, key="b", revision=revision)
    second = store.begin(other, "start", outcomes=("C",))
    assert json_value(first["report_json"])["required_outcomes"] == ["A", "B"]
    assert json_value(second["report_json"])["required_outcomes"] == ["C"]
