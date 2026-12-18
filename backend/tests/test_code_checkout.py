"""Managed resource-scoped checkout uses the same operation and writer ledger."""

import json
from types import SimpleNamespace

import pytest

from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure.code_checkout_client import (
    checkout_directory,
    registered_url,
    selection,
)
from app.modules.knowledge.infrastructure.code_checkout_jobs import CodeCheckoutJobs
from app.modules.knowledge.infrastructure.code_management_executor import CodeManagementExecutor
from app.modules.knowledge.infrastructure.code_result_buffer import CodeResultBuffer
from backend.tests.test_code_resources import setup as setup_fixture, create

setup = setup_fixture


@pytest.mark.parametrize("kind", ["empty", "directory", "file", "symlink", "dangling"])
def test_checkout_reservation_never_reuses_existing_target(tmp_path, kind):
    target = tmp_path / "checkout"
    if kind in {"empty", "directory"}:
        target.mkdir()
        if kind == "directory":
            (target / "keep").write_text("untouched")
    elif kind == "file":
        target.write_text("untouched")
    else:
        original = tmp_path / "original"
        if kind == "symlink":
            original.mkdir()
            (original / "keep").write_text("untouched")
        target.symlink_to(original, target_is_directory=True)
    identity = target.lstat()
    with pytest.raises(CodeKnowledgeError, match="^code_checkout_destination_exists$"):
        with checkout_directory(target):
            pytest.fail("must reject before writing")
    assert target.lstat() == identity
    if kind in {"directory", "symlink"}:
        assert (target / "keep").read_text() == "untouched"


def test_concurrent_checkout_reservations_have_only_one_owner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    target = tmp_path / "checkout"
    start, rejected = Barrier(2), Event()

    def attempt():
        start.wait(timeout=5)
        try:
            with checkout_directory(target):
                (target / "owned").write_text("complete")
                assert rejected.wait(timeout=5)
            return "success"
        except CodeKnowledgeError as exc:
            rejected.set()
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(outcomes) == ["code_checkout_destination_exists", "success"]
    assert (target / "owned").read_text() == "complete"


def test_failed_checkout_retains_own_directory_and_preserves_failure(tmp_path):
    target, kept = tmp_path / "checkout", tmp_path / "keep"
    kept.mkdir()
    (kept / "file").write_text("untouched")
    with pytest.raises(CodeKnowledgeError, match="^CODE_SVN_UPDATE_TIMEOUT$"):
        with checkout_directory(target):
            (target / "partial").write_text("unfinished")
            (target / "external").symlink_to(kept, target_is_directory=True)
            raise CodeKnowledgeError("CODE_SVN_UPDATE_TIMEOUT")
    assert (target / "partial").read_text() == "unfinished"
    assert (kept / "file").read_text() == "untouched"


@pytest.mark.parametrize("fail", [True, False])
def test_replaced_checkout_is_never_cleaned_or_reported_complete(tmp_path, fail):
    target, original = tmp_path / "checkout", tmp_path / "original"
    expected = "CODE_SVN_UPDATE_TIMEOUT" if fail else "CODE_CHECKOUT_IDENTITY_CHANGED"
    with pytest.raises(CodeKnowledgeError, match=f"^{expected}$"):
        with checkout_directory(target):
            (target / "partial").write_text("unfinished")
            target.rename(original)
            target.mkdir()
            (target / "keep").write_text("untouched")
            if fail:
                raise CodeKnowledgeError(expected)
    assert (target / "keep").read_text() == "untouched"
    assert (original / "partial").read_text() == "unfinished"


def test_cleanup_failure_does_not_hide_checkout_failure(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError("synthetic cleanup denied")

    monkeypatch.setattr("shutil.rmtree", denied)
    with pytest.raises(CodeKnowledgeError, match="^CODE_SVN_UPDATE_TIMEOUT$"):
        with checkout_directory(tmp_path / "checkout"):
            raise CodeKnowledgeError("CODE_SVN_UPDATE_TIMEOUT")
    assert (tmp_path / "checkout").is_dir()


def test_checkout_directory_is_group_readable_without_changing_private_umask(tmp_path):
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, stat, sys
from pathlib import Path
from app.modules.knowledge.infrastructure.code_checkout_client import checkout_directory
os.umask(0o077)
path = Path(sys.argv[1])
with checkout_directory(path):
    assert stat.S_IMODE(path.stat().st_mode) == 0o750
    private = path.parent / 'private-config'
    private.write_text('synthetic')
    assert stat.S_IMODE(private.stat().st_mode) == 0o600
""",
            str(tmp_path / "checkout"),
        ],
        check=True,
    )


@pytest.fixture
def management(setup, monkeypatch):
    runtime, source, _, root, service, registry = setup
    resource = create(service)
    jobs = CodeCheckoutJobs(runtime.database, runtime.knowledge_services.sources(), registry)
    buffer = CodeResultBuffer()
    state = {"revision": 2, "fail": False, "calls": 0, "browse_calls": []}
    info = {
        "repository_uuid": "00000000-0000-0000-0000-000000000001",
        "branch_path": "/trunk",
        "repository_root_url": "https://svn.invalid/repository",
    }

    class Client:
        def __init__(self, entry, auth, cancelled):
            self.cancelled = cancelled
            self.source = SimpleNamespace(preflight=lambda revision: info)

        def browse(self, revision, *, path=""):
            state["calls"] += 1
            state["browse_calls"].append((revision, path))
            return {
                "revision": revision if revision is not None else state["revision"],
                "repository_uuid": info["repository_uuid"],
                "registration_hash": "a" * 64,
                "directories": ["set_server"],
                "files": ["README.md", "set_server/Order.cpp"],
            }

        def checkout(self, *, root, folder, job_id, revision, paths, on_prepared=lambda: None):
            state["calls"] += 1
            if state["fail"]:
                raise CodeKnowledgeError("CODE_SYNTHETIC_FAILURE")
            directory = root / folder
            directory.mkdir()
            (directory / ".svn").mkdir()
            self.directory_created = True
            on_prepared()
            (directory / "README.md").write_text("synthetic complete file")

    class Copy:
        def __init__(self, source, path, paths, physical_key, stage=lambda value: None):
            self.paths = paths

        def inspect(self, revision):
            return {
                "repository_uuid": info["repository_uuid"],
                "branch_path": "trunk",
                "operative_revision": revision,
                "selected_paths": self.paths,
                "file_count": 1,
                "bytes": 23,
                "mixed": False,
                "modified": False,
                "switched": False,
            }

    monkeypatch.setattr(
        "app.modules.knowledge.infrastructure.code_management_executor.WorkingCopyClient", Client
    )
    monkeypatch.setattr(
        "app.modules.knowledge.infrastructure.code_management_executor.SvnWorkingCopy", Copy
    )
    executor = CodeManagementExecutor(
        jobs,
        buffer,
        owner="synthetic-worker",
        auth_root=root,
        checkout_root=root,
        stopped=lambda: False,
    )
    return jobs, resource, executor, buffer, state, root


def browse(f, key="browse"):
    jobs, resource, executor, _, _, _ = f
    operation = jobs.submit_browse(
        actor_id="user_local_admin",
        resource_id=resource["id"],
        url="https://svn.invalid/repository/trunk",
        revision=None,
        request_key=key,
    )
    executor.execute(operation["id"])
    return jobs.get(operation["id"])


def submit(f, operation, folder="selected"):
    return f[0].submit_checkout(
        actor_id="user_local_admin",
        resource_id=f[1]["id"],
        browse_job_id=operation["id"],
        paths=["README.md", "set_server"],
        folder=folder,
        request_key="checkout-" + folder,
    )


def test_browse_has_files_and_directories_but_persists_only_bounded_metadata(management):
    jobs, _, _, buffer, _, _ = management
    operation = browse(management)
    assert operation["state"] == "succeeded"
    assert operation["result"]["file_count"] == 2
    # Raw file tree goes through the transient internal result endpoint only.
    stored = jobs.db.execute_one(
        f"SELECT result_json FROM {jobs.t('code_svn_operation')} WHERE id=?", (operation["id"],)
    )
    assert "Order.cpp" not in json.dumps(stored)
    assert buffer.get(
        operation["id"], operation["claim_version"], expected_hash=operation["result_hash"]
    )["files"] == ["README.md", "set_server/Order.cpp"]


def test_child_browse_inherits_root_identity_and_revision(management):
    jobs, resource, executor, _, state, _ = management
    root = browse(management)
    state["revision"] = 3
    args = dict(
        actor_id="user_local_admin",
        resource_id=resource["id"],
        browse_job_id=root["id"],
        path="set_server",
        request_key="child",
    )
    child = jobs.submit_browse_children(**args)
    assert jobs.submit_browse_children(**args)["id"] == child["id"]
    assert child["request"]["revision"] == 2
    assert child["source_id"] == root["source_id"]
    assert child["request"]["registration_hash"] == root["request"]["registration_hash"]
    executor.execute(child["id"])
    assert state["browse_calls"][-1] == (2, "set_server")
    child = jobs.get(child["id"])
    assert child["state"] == "succeeded"
    assert child["result"]["directory_path"] == "set_server"
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_BROWSE_REQUIRED"):
        jobs.submit_browse_children(
            **{**args, "browse_job_id": child["id"], "request_key": "nested"}
        )


@pytest.mark.parametrize("path", ["", "../outside", "/root", ".svn", "a/../b", "a\\b"])
def test_child_browse_rejects_invalid_path_without_enqueue(management, path):
    jobs, resource, _, _, state, _ = management
    root = browse(management)
    with pytest.raises(CodeKnowledgeError, match="CODE_PATH_INVALID"):
        jobs.submit_browse_children(
            actor_id="user_local_admin",
            resource_id=resource["id"],
            browse_job_id=root["id"],
            path=path,
            request_key="child",
        )
    assert state["calls"] == 1


@pytest.mark.parametrize("mismatch", ["actor", "resource", "failed", "draft_race"])
def test_child_browse_rejects_unrelated_root_or_changed_draft(management, monkeypatch, mismatch):
    jobs, resource, _, _, state, _ = management
    root = browse(management)
    if mismatch == "actor":
        original_get = jobs.get
        monkeypatch.setattr(
            jobs, "get", lambda identifier: {**original_get(identifier), "actor_id": "other"}
        )
    if mismatch == "failed":
        jobs.db.execute(
            f"UPDATE {jobs.t('code_svn_operation')} SET state='failed' WHERE id=?", (root["id"],)
        )
    original = jobs.draft

    def draft(resource_id, *, lock=False):
        result = original(resource_id, lock=lock)
        if mismatch == "resource" or (mismatch == "draft_race" and lock):
            return {**result, "revision_id": "another-revision"}
        return result

    monkeypatch.setattr(jobs, "draft", draft)
    with pytest.raises(
        CodeKnowledgeError, match="CODE_CHECKOUT_BROWSE_REQUIRED|CODE_CONFIGURATION_CHANGED"
    ):
        jobs.submit_browse_children(
            actor_id="user_local_admin",
            resource_id=resource["id"],
            browse_job_id=root["id"],
            path="set_server",
            request_key="child",
        )
    assert state["calls"] == 1


def test_large_recursive_inventory_is_not_loaded_for_directory_preview(tmp_path, monkeypatch):
    from app.modules.knowledge.infrastructure.code_checkout_client import WorkingCopyClient
    from app.modules.knowledge.infrastructure.code_svn import MAX_XML_BYTES, SvnCodeSource

    client = WorkingCopyClient.__new__(WorkingCopyClient)
    client.entry = {"repository_uuid": "synthetic-uuid"}
    client.source = SvnCodeSource(
        branch_url="https://svn.invalid/trunk",
        expected_uuid="synthetic-uuid",
        branch_path="/trunk",
        config_directory=tmp_path,
    )
    calls = []
    # The old recursive preview would exceed the exact existing XML cap.
    large = (
        b"<lists><list>"
        + b'<entry kind="file"><name>module/long-name.cpp</name></entry>' * 160000
        + b"</list></lists>"
    )
    assert len(large) > MAX_XML_BYTES

    def run(operation, args, *, timeout=60):
        calls.append((operation, args))
        if operation == "info":
            return b'<info><entry kind="dir" revision="2"><relative-url>^/trunk</relative-url><repository><uuid>synthetic-uuid</uuid></repository></entry></info>'
        if "--recursive" in args:
            return large
        if args[-1].endswith("/module@2"):
            return b'<lists><list><entry kind="file"><name>rule.cpp</name><size>12</size></entry></list></lists>'
        return b'<lists><list><entry kind="dir"><name>module</name></entry><entry kind="file"><name>README.md</name><size>10</size></entry></list></lists>'

    monkeypatch.setattr(client.source, "_run", run)
    assert client.browse(2)["directories"] == ["module"]
    assert client.browse(2, path="module")["files"] == ["module/rule.cpp"]
    assert all("--recursive" not in args for _, args in calls)
    assert all(
        args[args.index("--depth") + 1] == "immediates" for op, args in calls if op == "list"
    )


def test_directory_preview_rejects_nested_response_and_files(tmp_path, monkeypatch):
    from app.modules.knowledge.infrastructure.code_svn import SvnCodeSource

    source = SvnCodeSource(
        branch_url="https://svn.invalid/trunk",
        expected_uuid="uuid",
        branch_path="/trunk",
        config_directory=tmp_path,
    )
    monkeypatch.setattr(source, "_run", lambda op, args: b'<info><entry kind="file" /></info>')
    with pytest.raises(CodeKnowledgeError, match="CODE_BROWSE_DIRECTORY_REQUIRED"):
        source.directory_entries("file.cpp", 2)

    def run(op, args, *, timeout=60):
        return (
            b'<info><entry kind="dir" /></info>'
            if op == "info"
            else b'<lists><list><entry kind="file"><name>unrequested/deep.cpp</name></entry></list></lists>'
        )

    monkeypatch.setattr(source, "_run", run)
    with pytest.raises(CodeKnowledgeError, match="code_svn_response_invalid"):
        source.directory_entries("module", 2)


def test_checkout_selection_is_pinned_and_atomic_writer_is_released_after_verification(management):
    jobs, _, executor, _, state, root = management
    browsed = browse(management)
    state["revision"] = 3
    operation = submit(management, browsed)
    checkout = jobs.row("code_checkout", operation["checkout_id"])
    assert checkout["state"] == "preparing" and checkout["writer_operation_id"] == operation["id"]
    assert submit(management, browsed)["id"] == operation["id"]
    executor.execute(operation["id"])
    checkout = jobs.row("code_checkout", operation["checkout_id"])
    assert checkout["state"] == "ready" and checkout["verified_revision"] == 2
    assert checkout["writer_operation_id"] is None and checkout["physical_key"]
    assert (root / "selected/README.md").read_text() == "synthetic complete file"
    assert jobs.get(operation["id"])["quiesced_at"]
    assert state["calls"] == 2
    with pytest.raises(CodeKnowledgeError):
        executor.execute(operation["id"])
    assert state["calls"] == 2


def test_failed_checkout_marks_invalid_without_replaying_or_stealing_writer(management):
    jobs, _, executor, _, state, _ = management
    operation = submit(management, browse(management))
    state["fail"] = True
    executor.execute(operation["id"])
    row = jobs.get(operation["id"])
    assert row["state"] == "failed" and row["quiesced_at"]
    checkout = jobs.row("code_checkout", operation["checkout_id"])
    assert checkout["state"] == "invalid" and checkout["writer_operation_id"] is None


@pytest.mark.parametrize(
    ("cause", "expected"),
    [
        ("deadline", "CODE_OPERATION_EXPIRED"),
        ("lease", "CODE_OPERATION_LEASE_LOST"),
        ("configuration", "CODE_CONFIGURATION_CHANGED"),
        ("permission", "code_checkout_access_denied"),
        ("heartbeat", "CODE_OPERATION_HEARTBEAT_FAILED"),
        ("stopping", "CODE_EXECUTOR_STOPPING"),
    ],
)
def test_interruption_preserves_cause_and_waits_for_child_before_releasing_writer(
    management, monkeypatch, cause, expected
):
    import subprocess
    import sys

    from app.modules.knowledge.infrastructure import code_management_executor as execution
    from app.modules.knowledge.infrastructure import code_operation_heartbeat as monitoring
    from app.modules.knowledge.infrastructure.code_svn import SvnCodeSource
    from app.shared.exceptions import PermissionDenied

    jobs, resource, executor, _, _, root = management
    operation = submit(management, browse(management))
    executable = root / "synthetic-svn"
    executable.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    executable.chmod(0o700)
    real_popen, real_heartbeat, real_fail = (
        subprocess.Popen,
        jobs.heartbeat_management,
        jobs.fail_management,
    )
    launched = []
    monkeypatch.setattr(monitoring, "HEARTBEAT_INTERVAL", 0.02)

    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        launched.append(process)
        return process

    def heartbeat(*args, **kwargs):
        if launched:
            if cause in {"deadline", "lease"}:
                field = "deadline_at" if cause == "deadline" else "lease_until"
                jobs.db.execute(
                    f"UPDATE {jobs.t('code_svn_operation')} SET {field}=? WHERE id=?",
                    ("2000-01-01T00:00:00+00:00", operation["id"]),
                )
            elif cause == "configuration":
                raise CodeKnowledgeError("CODE_CONFIGURATION_CHANGED")
            elif cause == "permission":
                raise PermissionDenied("synthetic private authorization detail")
            elif cause == "heartbeat":
                raise RuntimeError("synthetic private database detail")
        return real_heartbeat(*args, **kwargs)

    def download(client, **kwargs):
        source = SvnCodeSource(
            branch_url="https://svn.invalid/trunk",
            expected_uuid="synthetic",
            branch_path="/trunk",
            config_directory=root,
            executable=str(executable),
            cancelled=client.cancelled,
        )
        source.execute("update", [], timeout=10, limit=1024)

    def fail(*args, **kwargs):
        assert len(launched) == 1 and launched[0].poll() is not None
        assert (
            jobs.row("code_checkout", operation["checkout_id"])["writer_operation_id"]
            == operation["id"]
        )
        return real_fail(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(jobs, "heartbeat_management", heartbeat)
    monkeypatch.setattr(jobs, "fail_management", fail)
    monkeypatch.setattr(execution.WorkingCopyClient, "checkout", download)
    executor.stopping = lambda: cause == "stopping" and bool(launched)
    executor.execute(operation["id"])
    row = jobs.get(operation["id"])
    assert row["state"] == "failed" and row["error_code"] == expected
    assert row["quiesced_at"]
    reloaded = next(job for job in jobs.snapshot(resource["id"])["jobs"] if job["id"] == row["id"])
    assert reloaded["error_code"] == expected
    assert "private" not in json.dumps(reloaded)
    checkout = jobs.row("code_checkout", operation["checkout_id"])
    assert checkout["state"] == "invalid" and checkout["writer_operation_id"] is None


def test_stopping_executor_does_not_start_checkout(management):
    jobs, _, executor, _, state, _ = management
    operation = submit(management, browse(management))
    executor.stopping = lambda: True
    executor.execute(operation["id"])
    assert jobs.get(operation["id"])["error_code"] == "CODE_EXECUTOR_STOPPING"
    assert state["calls"] == 1  # Only the earlier browse, no checkout or retry.


def test_heartbeat_failure_kills_child_while_disk_check_blocks_but_keeps_writer(
    management, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import subprocess
    import sys

    from app.modules.knowledge.infrastructure import code_management_executor as execution
    from app.modules.knowledge.infrastructure import code_operation_heartbeat as monitoring
    from app.modules.knowledge.infrastructure.code_svn import SvnCodeSource

    jobs, _, executor, _, _, root = management
    operation = submit(management, browse(management))
    executable = root / "synthetic-svn"
    executable.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    executable.chmod(0o700)
    blocked, release = Event(), Event()
    real_popen, real_heartbeat = subprocess.Popen, jobs.heartbeat_management
    launched = []
    monkeypatch.setattr(monitoring, "HEARTBEAT_INTERVAL", 0.02)

    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        launched.append(process)
        return process

    def heartbeat(*args, **kwargs):
        if blocked.is_set():
            raise CodeKnowledgeError("CODE_CONFIGURATION_CHANGED")
        return real_heartbeat(*args, **kwargs)

    def download(client, **kwargs):
        def blocked_disk_check():
            blocked.set()
            assert release.wait(timeout=5)
            return client.cancelled()

        source = SvnCodeSource(
            branch_url="https://svn.invalid/trunk",
            expected_uuid="synthetic",
            branch_path="/trunk",
            config_directory=root,
            executable=str(executable),
        )
        source.execute("update", [], timeout=10, limit=1024, cancelled=blocked_disk_check)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(jobs, "heartbeat_management", heartbeat)
    monkeypatch.setattr(execution.WorkingCopyClient, "checkout", download)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(executor.execute, operation["id"])
        try:
            assert blocked.wait(timeout=3)
            assert len(launched) == 1 and launched[0].wait(timeout=3) != 0
            assert jobs.get(operation["id"])["state"] == "running"
            assert (
                jobs.row("code_checkout", operation["checkout_id"])["writer_operation_id"]
                == operation["id"]
            )
            assert not future.done()  # Cancellation cannot release outstanding filesystem work.
        finally:
            release.set()
        future.result(timeout=3)
    row = jobs.get(operation["id"])
    assert row["state"] == "failed" and row["error_code"] == "CODE_CONFIGURATION_CHANGED"
    assert row["quiesced_at"]
    assert jobs.row("code_checkout", operation["checkout_id"])["writer_operation_id"] is None


@pytest.mark.parametrize(
    ("classification", "native_codes"),
    [
        ("code_svn_request_failed", ["E000022", "E200030"]),
        ("CODE_SVN_WC_CLEANUP_REQUIRED", ["E155037"]),
        ("CODE_SVN_WC_LOCKED", ["E155004"]),
        ("CODE_SVN_WC_DB_FAILED", ["E155032"]),
    ],
)
def test_svn_failure_diagnostic_survives_worker_and_management_reload(
    management, monkeypatch, classification, native_codes
):
    from app.modules.knowledge.infrastructure import code_management_executor as execution
    from app.modules.knowledge.infrastructure.code_svn import SvnCommandFailure

    jobs, resource, executor, _, _, _ = management
    operation = submit(management, browse(management))

    def fail(*args, **kwargs):
        raise SvnCommandFailure(
            classification,
            operation="update",
            returncode=1,
            error_codes={code.encode() for code in native_codes} | {b"synthetic private detail"},
        )

    monkeypatch.setattr(execution.WorkingCopyClient, "checkout", fail)
    executor.execute(operation["id"])
    expected = {
        "stage": "connection",
        "operation": "update",
        "exit_code": 1,
        "svn_error_codes": native_codes,
    }
    row = jobs.get(operation["id"])
    assert row["state"] == "failed" and row["error_code"] == classification
    assert row["result"]["diagnostic"] == expected
    reloaded = next(job for job in jobs.snapshot(resource["id"])["jobs"] if job["id"] == row["id"])
    assert reloaded["result"]["diagnostic"] == expected
    assert "private" not in json.dumps(reloaded)
    checkout = jobs.row("code_checkout", operation["checkout_id"])
    assert checkout["state"] == "invalid" and checkout["writer_operation_id"] is None


@pytest.mark.parametrize("fail", [True, False])
def test_visible_checkout_remains_preparing_until_final_verification(management, monkeypatch, fail):
    from app.modules.knowledge.infrastructure import code_management_executor as execution

    jobs, _, executor, _, _, root = management
    operation = submit(management, browse(management))
    inspect = execution.SvnWorkingCopy.inspect

    def verify(copy, revision):
        assert (root / "selected/README.md").is_file()
        checkout = jobs.row("code_checkout", operation["checkout_id"])
        assert checkout["state"] == "preparing"
        assert checkout["writer_operation_id"] == operation["id"]
        if fail:
            raise CodeKnowledgeError("code_checkout_verification_failed")
        return inspect(copy, revision)

    monkeypatch.setattr(execution.SvnWorkingCopy, "inspect", verify)
    executor.execute(operation["id"])
    checkout = jobs.row("code_checkout", operation["checkout_id"])
    assert checkout["state"] == ("invalid" if fail else "ready")
    assert jobs.get(operation["id"])["state"] == ("failed" if fail else "succeeded")
    assert checkout["writer_operation_id"] is None


def test_expired_running_management_is_never_reclaimed_as_stopped(management):
    jobs, _, _, _, _, _ = management
    operation = submit(management, browse(management))
    row = jobs.claim_management(operation["id"], owner="original")
    jobs.db.execute(
        f"UPDATE {jobs.t('code_svn_operation')} SET lease_until='2000-01-01T00:00:00+00:00' WHERE id=?",
        (row["id"],),
    )
    with pytest.raises(CodeKnowledgeError):
        jobs.claim_management(row["id"], owner="another")
    assert jobs.row("code_checkout", operation["checkout_id"])["writer_operation_id"] == row["id"]


def test_registration_and_selection_reject_arbitrary_targets(setup):
    registry = setup[-1]
    with pytest.raises(CodeKnowledgeError):
        registered_url(registry, "https://arbitrary.invalid/trunk")
    with pytest.raises(CodeKnowledgeError):
        registered_url(registry, "https://user:synthetic@svn.invalid/repository/trunk")
    for paths in (["../other"], ["set_server", "set_server/Order.cpp"]):
        with pytest.raises(CodeKnowledgeError):
            selection(paths, ["set_server", "set_server/Order.cpp"])


def test_worker_recovery_requires_matching_actual_stop_proof(management):
    from app.cli.code_source_worker import _recover_stopped_operations
    from app.modules.knowledge.infrastructure.code_executor_lock import execution_lock

    jobs, _, _, _, state, root = management
    operation = submit(management, browse(management))
    row = jobs.claim_management(operation["id"], owner="original")
    jobs.db.execute(
        f"UPDATE {jobs.t('code_svn_operation')} SET lease_until='2000-01-01T00:00:00+00:00' WHERE id=?",
        (row["id"],),
    )
    _recover_stopped_operations(jobs, jobs, root)
    assert jobs.get(row["id"])["state"] == "running"
    with execution_lock(root, "svn", row["id"]) as proof:
        proof.bind(row)
        _recover_stopped_operations(jobs, jobs, root)
        assert jobs.get(row["id"])["state"] == "running"
    _recover_stopped_operations(jobs, jobs, root)
    assert jobs.get(row["id"])["error_code"] == "CODE_EXECUTOR_STOPPED"
    checkout = jobs.row("code_checkout", row["checkout_id"])
    assert checkout["state"] == "invalid" and checkout["writer_operation_id"] is None
    assert state["calls"] == 1  # Only browse, never automatic checkout/update replay.


@pytest.mark.parametrize("stale_registration", [False, True])
def test_existing_checkout_registration_is_read_only_and_refuses_active_readers(
    setup, monkeypatch, stale_registration
):
    from app.cli.register_code_checkout import register_existing
    from backend.tests.support.code_answers import analysis_context, confirm
    from app.modules.knowledge.infrastructure.code_analysis_store import CodeAnalysisStore

    runtime, source, checkout, root, _, registry_file = setup
    prior_operations = runtime.database.execute('SELECT id FROM "knowledge.code_svn_operation"')
    entry = json.loads(registry_file.read_text())["synthetic"]
    inspected = []

    class ExistingClient:
        def __init__(self, entry, auth):
            self.source = SimpleNamespace(
                head=lambda: 100,
                preflight=lambda version: {"repository_root_url": "https://svn.invalid/repository"},
            )

    class ExistingCopy:
        def __init__(self, source, directory, paths, physical_key):
            inspected.append((directory, paths, physical_key))

        def inspect(self, revision=None):
            return {"operative_revision": 100}

    monkeypatch.setattr("app.cli.register_code_checkout.WorkingCopyClient", ExistingClient)
    monkeypatch.setattr("app.cli.register_code_checkout.SvnWorkingCopy", ExistingCopy)
    args = dict(entry=entry, root=root, auth_root=root, directory="mes", paths=[""])
    (root / "mes" / ".svn").mkdir()
    if stale_registration:
        runtime.database.execute(
            'UPDATE "knowledge.code_checkout" SET physical_key=? WHERE id=?',
            ("f" * 64, checkout["id"]),
        )
        args["repair_identity"] = True
        from app.modules.knowledge.infrastructure.code_checkout_identity import persistent_identity

        def interrupted(directory, *, create):
            persistent_identity(directory, create=create)
            raise CodeKnowledgeError("CODE_SYNTHETIC_INTERRUPTION")

        with monkeypatch.context() as patch:
            patch.setattr("app.cli.register_code_checkout.persistent_identity", interrupted)
            with pytest.raises(CodeKnowledgeError, match="CODE_SYNTHETIC_INTERRUPTION"):
                register_existing(runtime.database, **args)
        inspected.clear()
    result = register_existing(runtime.database, **args)
    assert result["checkout_id"] == checkout["id"] and result["source_id"] == source
    assert len(inspected) == 1
    from app.modules.knowledge.infrastructure.code_checkout_identity import persistent_identity

    saved = runtime.database.execute_one(
        'SELECT physical_key FROM "knowledge.code_checkout" WHERE id=?', (checkout["id"],)
    )
    assert saved["physical_key"] == persistent_identity(root / "mes")
    # Idempotent restart after an identity marker has already been persisted.
    register_existing(runtime.database, **args)
    assert len(inspected) == 2
    assert (
        runtime.database.execute('SELECT id FROM "knowledge.code_svn_operation"')
        == prior_operations
    )
    store = CodeAnalysisStore(runtime.database, authorize=lambda context: None)
    ctx = analysis_context(runtime, source, checkout)
    pending = store.begin(ctx, "active")
    with pytest.raises(CodeKnowledgeError, match="WORKSPACE_BUSY"):
        register_existing(runtime.database, **args)
    confirm(store, ctx, pending)
    with pytest.raises(CodeKnowledgeError, match="WORKSPACE_BUSY"):
        register_existing(runtime.database, **args)
    assert len(inspected) == 2


def test_checkout_space_is_bounded_before_subprocess(tmp_path, monkeypatch):
    from app.modules.knowledge.infrastructure.code_working_copy import preflight_checkout_space

    source = SimpleNamespace(
        walk_inventory=lambda path, revision, consume: consume({"kind": "file", "size_bytes": 1024})
    )
    monkeypatch.setattr(
        "app.modules.knowledge.infrastructure.code_working_copy.shutil.disk_usage",
        lambda root: SimpleNamespace(free=1),
    )
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_DISK_LIMIT"):
        preflight_checkout_space(source, tmp_path, ["set_server"], 100)
    source.walk_inventory = lambda path, revision, consume: consume(
        {"kind": "file", "size_bytes": 21 * 1024**3}
    )
    monkeypatch.setattr(
        "app.modules.knowledge.infrastructure.code_working_copy.shutil.disk_usage",
        lambda root: SimpleNamespace(free=100 * 1024**3),
    )
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_DISK_LIMIT"):
        preflight_checkout_space(source, tmp_path, ["set_server"], 100)


def failed_verification(management, monkeypatch):
    from app.modules.knowledge.infrastructure import code_management_executor as execution

    jobs, _, executor, _, _, _ = management
    operation = submit(management, browse(management))
    original = execution.SvnWorkingCopy.inspect

    def fail(copy, revision):
        raise CodeKnowledgeError("CODE_SVN_METADATA_LIMIT")

    monkeypatch.setattr(execution.SvnWorkingCopy, "inspect", fail)
    executor.execute(operation["id"])
    monkeypatch.setattr(execution.SvnWorkingCopy, "inspect", original)
    return jobs.get(operation["id"])


def revalidate(management, operation, key="verify-existing"):
    return management[0].submit_revalidation(
        actor_id="user_local_admin",
        resource_id=management[1]["id"],
        operation_id=operation["id"],
        request_key=key,
    )


def test_revalidation_retains_directory_and_never_downloads_again(management, monkeypatch):
    from app.modules.knowledge.infrastructure import code_management_executor as execution

    jobs, resource, executor, _, _, root = management
    original = failed_verification(management, monkeypatch)
    assert original["result"]["directory_retained"] is True
    assert original["result"]["diagnostic"]["stage"] == "verify_status"
    assert (root / "selected/README.md").is_file()
    assert next(j for j in jobs.snapshot(resource["id"])["jobs"] if j["id"] == original["id"])[
        "can_revalidate"
    ]
    operation = revalidate(management, original)
    assert revalidate(management, original)["id"] == operation["id"]
    assert operation["checkout_generation"] == original["checkout_generation"] + 1
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_REVALIDATION_UNAVAILABLE"):
        revalidate(management, original, key="second-click")

    def no_download(*args, **kwargs):
        pytest.fail("revalidation must never download or update")

    monkeypatch.setattr(execution.WorkingCopyClient, "checkout", no_download)
    executor.execute(operation["id"])
    assert jobs.get(operation["id"])["state"] == "succeeded"
    checkout = jobs.row("code_checkout", original["checkout_id"])
    assert checkout["state"] == "ready" and checkout["verified_revision"] == 2
    assert checkout["writer_operation_id"] is None
    connection = next(
        c for c in jobs.snapshot(resource["id"])["checkouts"] if c["id"] == checkout["id"]
    )["connection"]
    assert connection
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_REVALIDATION_UNAVAILABLE"):
        revalidate(management, operation, key="succeeded")


@pytest.mark.parametrize(
    "change",
    ["identity", "missing", "scope", "unquiesced", "writer", "other_resource", "connection"],
)
def test_revalidation_rejects_changed_identity_or_ownership(management, monkeypatch, change):
    from app.modules.knowledge.infrastructure.code_checkout_identity import MARKER

    jobs, resource, executor, _, _, root = management
    original = failed_verification(management, monkeypatch)
    if change == "identity":
        (root / "selected/.svn" / MARKER).write_text("checkout-v1:" + "f" * 32 + "\n")
    elif change == "missing":
        (root / "selected").rename(root / "original-directory")
    elif change == "scope":
        jobs.db.execute(
            f"UPDATE {jobs.t('code_checkout')} SET selected_paths_json='[\"elsewhere\"]' WHERE id=?",
            (original["checkout_id"],),
        )
    elif change == "unquiesced":
        jobs.db.execute(
            f"UPDATE {jobs.t('code_svn_operation')} SET quiesced_at=NULL WHERE id=?",
            (original["id"],),
        )
    elif change == "writer":
        jobs.db.execute(
            f"UPDATE {jobs.t('code_checkout')} SET writer_operation_id=? WHERE id=?",
            (original["id"], original["checkout_id"]),
        )
    elif change == "other_resource":
        jobs.db.execute(
            f"UPDATE {jobs.t('code_svn_operation')} SET config_revision_id='code-config' WHERE id=?",
            (original["id"],),
        )
    elif change == "connection":
        registry = json.loads(jobs.registry_file.read_text())
        registry["synthetic"]["branch_url"] = "https://different.invalid/trunk"
        jobs.registry_file.write_text(json.dumps(registry))
    if change in {"identity", "missing"}:
        operation = revalidate(management, original)
        executor.execute(operation["id"])
        assert jobs.get(operation["id"])["error_code"] == "CODE_CHECKOUT_IDENTITY_CHANGED"
        assert jobs.row("code_checkout", original["checkout_id"])["state"] == "invalid"
    else:
        with pytest.raises(CodeKnowledgeError):
            revalidate(management, original)


def test_legacy_failure_requires_full_revalidation_before_identity_binding(management, monkeypatch):
    from app.modules.knowledge.infrastructure.code_checkout_identity import MARKER

    jobs, _, executor, _, _, root = management
    original = failed_verification(management, monkeypatch)
    jobs.db.execute(
        f"UPDATE {jobs.t('code_checkout')} SET physical_key=NULL WHERE id=?",
        (original["checkout_id"],),
    )
    (root / "selected/.svn" / MARKER).unlink()
    operation = revalidate(management, original)
    executor.execute(operation["id"])
    assert jobs.get(operation["id"])["state"] == "succeeded"
    assert jobs.row("code_checkout", original["checkout_id"])["physical_key"].startswith(
        "checkout-v1:"
    )


def test_failure_projection_keeps_safe_output_limits_only():
    from app.modules.knowledge.infrastructure.code_management_executor import _diagnostic

    error = CodeKnowledgeError("CODE_SVN_METADATA_LIMIT")
    error.diagnostic = dict(
        operation="info",
        exit_code=None,
        svn_error_codes=["E200030", "private"],
        output_stream="stdout",
        observed_bytes=8388610,
        limit_bytes=8388608,
        stderr="private",
        command="private",
    )
    assert _diagnostic(error, "verify_info", "unknown") == dict(
        stage="verify_info",
        operation="info",
        exit_code=None,
        svn_error_codes=["E200030"],
        stream="stdout",
        observed_bytes=8388610,
        limit_bytes=8388608,
    )


def removal_args(management, checkout_id, key="remove"):
    jobs, resource, *_ = management
    return dict(
        actor_id="user_local_admin",
        resource_id=resource["id"],
        checkout_id=checkout_id,
        generation=jobs.row("code_checkout", checkout_id)["generation"],
        request_key=key,
    )


def test_admin_removes_unbound_checkout_and_reuses_name_without_reusing_identity(management, setup):
    from app.shared.exceptions import PermissionDenied
    from backend.tests.test_code_resources import bind

    jobs, resource, executor, _, _, root = management
    preview = browse(management)
    operation = submit(management, preview)
    executor.execute(operation["id"])
    from app.modules.knowledge.infrastructure.code_source_index import directory

    checkout_id = operation["checkout_id"]
    folder = directory(root, checkout_id, create=True)
    (folder / ("a" * 64 + ".db")).write_bytes(b"fixture")
    args = removal_args(management, checkout_id)
    with pytest.raises(PermissionDenied):
        jobs.submit_removal(**{**args, "actor_id": ""})
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_CHANGED"):
        jobs.submit_removal(**{**args, "generation": args["generation"] + 1})
    # A published resource with no draft can initiate removal of an idle checkout.
    args["resource_id"] = "code-resource"
    retire = jobs.submit_removal(**args)
    assert jobs.submit_removal(**args)["id"] == retire["id"]
    with pytest.raises(CodeKnowledgeError, match="WORKSPACE_BUSY"):
        jobs.submit_removal(**{**args, "request_key": "other-admin-request"})
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_BINDING_INVALID"):
        bind(setup[4], resource, {"id": checkout_id})
    protected = root / "mes" / "keep"
    protected.write_text("keep")
    (root / "selected" / "link").symlink_to(protected.parent, target_is_directory=True)
    executor.execute(retire["id"])
    assert not folder.exists()
    assert jobs.get(retire["id"])["state"] == "succeeded"
    assert jobs.submit_removal(**args)["id"] == retire["id"]
    assert not (root / "selected").exists()
    assert protected.read_text() == "keep"
    assert checkout_id not in [item["id"] for item in jobs.snapshot(resource["id"])["checkouts"]]
    new = jobs.submit_checkout(
        actor_id=args["actor_id"],
        resource_id=resource["id"],
        browse_job_id=preview["id"],
        paths=["set_server"],
        folder="selected",
        request_key="checkout-again",
    )
    executor.execute(new["id"])
    assert new["checkout_id"] != checkout_id
    assert jobs.get(new["id"])["state"] == "succeeded"


def test_current_bindings_and_unreleased_analysis_prevent_deletion(management, setup):
    from app.modules.knowledge.infrastructure.code_analysis_store import CodeAnalysisStore
    from backend.tests.support.code_answers import analysis_context, confirm

    runtime, source, checkout, _, _, _ = setup
    jobs, resource, *_ = management
    args = removal_args(management, checkout["id"])
    reader = CodeAnalysisStore(runtime.database, authorize=lambda _: None)
    context = analysis_context(runtime, source, checkout)
    confirm(reader, context, reader.begin(context, "reader"))
    for draft, published in [(None, "code-config"), ("code-config", None), (None, None)]:
        jobs.db.execute(
            f"UPDATE {jobs.t('retrieval_resource')} SET published_revision_id=?,draft_revision_id=?,status='disabled' WHERE id='code-resource'",
            (published, draft),
        )
        expected = "CODE_CHECKOUT_BOUND" if draft or published else "WORKSPACE_BUSY"
        items = jobs.snapshot(resource["id"])["checkouts"]
        assert (
            next(item for item in items if item["id"] == checkout["id"])["removal_blocker"]
            == expected
        )
        with pytest.raises(CodeKnowledgeError, match=expected):
            jobs.submit_removal(**args)

    # Archiving releases the binding, but never releases a Job's outstanding reader.
    jobs.db.execute(
        f"UPDATE {jobs.t('retrieval_resource')} SET published_revision_id='code-config',status='archived' WHERE id='code-resource'"
    )
    with pytest.raises(CodeKnowledgeError, match="WORKSPACE_BUSY"):
        jobs.submit_removal(**args)


def test_archiving_releases_only_its_binding_and_keeps_history_after_directory_removal(
    management, setup
):
    from backend.tests.test_code_resources import bind

    _, _, checkout, root, service, _ = setup
    jobs, resource, executor, *_ = management
    shared = bind(service, resource, checkout)
    args = removal_args(management, checkout["id"])
    admin = dict(actor_id="user_local_admin")
    shared = service.set_status(
        **admin, resource_id=shared["id"], expected_revision=shared["revision"], status="disabled"
    )
    original = service.view("code-resource")
    original = service.set_status(
        actor_id="user_local_admin",
        resource_id=original["id"],
        expected_revision=original["revision"],
        status="disabled",
    )
    service.set_status(
        **admin,
        resource_id=original["id"],
        expected_revision=original["revision"],
        status="archived",
    )
    with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_BOUND"):
        jobs.submit_removal(**args)

    archived = service.set_status(
        **admin, resource_id=shared["id"], expected_revision=shared["revision"], status="archived"
    )
    assert archived["draft"] == shared["draft"]
    folder = root / checkout["relative_dir"]
    assert folder.is_dir()
    op = jobs.submit_removal(**args)
    executor.execute(op["id"])
    assert jobs.get(op["id"])["state"] == "succeeded"
    assert not folder.exists()
    assert service.view(original["id"])["published"] == original["published"]
    assert service.view(shared["id"])["draft"] == shared["draft"]


def test_removal_checks_physical_identity_and_supports_partial_cleanup_retry(
    management, monkeypatch
):
    import shutil

    jobs, _, executor, _, _, root = management
    op = submit(management, browse(management))
    executor.execute(op["id"])
    checkout_id = op["checkout_id"]

    def remove(key):
        op = jobs.submit_removal(**removal_args(management, checkout_id, key))
        executor.execute(op["id"])
        return jobs.get(op["id"])

    target = root / "selected"
    original = root / "original"
    target.rename(original)
    target.mkdir()
    assert remove("wrong-directory")["error_code"] == "CODE_CHECKOUT_IDENTITY_CHANGED"
    assert target.is_dir() and original.is_dir()
    target.rmdir()
    original.rename(target)
    real = shutil.rmtree

    def partial(directory):
        real(directory / ".svn")
        raise OSError("synthetic interrupted cleanup")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", partial)
        assert remove("partial-removal")["error_code"] == "CODE_CHECKOUT_REMOVE_FAILED"
    # A later occupant of the old name is outside the already detached working copy.
    target.mkdir()
    (target / "keep").touch()
    assert remove("resume-removal")["state"] == "succeeded"
    assert (target / "keep").is_file()
    assert not list((root / ".executor-locks").glob("retire-*"))


@pytest.mark.parametrize(
    ("missing_only", "unverified"), [(False, False), (True, False), (True, True)]
)
def test_missing_checkout_retires_registration_without_removing_files(
    management, missing_only, unverified, monkeypatch
):
    jobs, _, executor, _, _, root = management
    operation = submit(management, browse(management))
    executor.execute(operation["id"])
    from app.modules.knowledge.infrastructure.code_source_index import directory

    checkout_id = operation["checkout_id"]
    folder = directory(root, checkout_id, create=True)
    (folder / ("a" * 64 + ".db")).write_bytes(b"fixture")
    (root / "selected").rename(root / "moved-outside-registration")
    if unverified:
        jobs.db.execute(
            f"UPDATE {jobs.t('code_checkout')} SET state='invalid',physical_key=NULL WHERE id=?",
            (checkout_id,),
        )
        with pytest.raises(CodeKnowledgeError, match="CODE_CHECKOUT_IDENTITY_CHANGED"):
            jobs.submit_removal(**removal_args(management, checkout_id))

    def forbid(*args):
        pytest.fail("registration-only completion attempted filesystem cleanup")

    monkeypatch.setattr("shutil.rmtree", forbid)
    removal = jobs.submit_removal(
        **removal_args(management, checkout_id), missing_only=missing_only
    )
    executor.execute(removal["id"])
    assert not folder.exists()
    result = jobs.get(removal["id"])
    assert result["state"] == "succeeded"
    assert result["result"] == {"directory_already_absent": True, "relative_dir": "selected"}
    assert jobs.row("code_checkout", checkout_id)["state"] == "retired"
    assert (root / "moved-outside-registration" / "README.md").is_file()


@pytest.mark.parametrize("entry", ["directory", "dangling_link", "staging", "denied"])
def test_missing_only_refuses_existing_or_unreadable_entries(management, entry, monkeypatch):
    from pathlib import Path
    from app.modules.knowledge.domain.normalization import digest

    jobs, _, executor, _, _, root = management
    op = submit(management, browse(management))
    executor.execute(op["id"])
    checkout_id = op["checkout_id"]
    path = root / "selected"
    if entry == "dangling_link":
        path.rename(root / "original")
        path.symlink_to(root / "missing")
    elif entry == "staging":
        path = path.rename(root / ".executor-locks" / ("retire-" + digest(checkout_id)))
    elif entry == "denied":
        saved = Path.lstat

        def unavailable(self):
            if self == path:
                raise PermissionError
            return saved(self)

        monkeypatch.setattr(Path, "lstat", unavailable)
    removal = jobs.submit_removal(**removal_args(management, checkout_id), missing_only=True)
    executor.execute(removal["id"])
    result = jobs.get(removal["id"])
    assert result["error_code"] == (
        "CODE_CHECKOUT_REMOVE_FAILED" if entry == "denied" else "CODE_CHECKOUT_DIRECTORY_PRESENT"
    )
    assert jobs.row("code_checkout", checkout_id)["state"] == "ready"
    assert path.is_symlink() if entry == "dangling_link" else (path / "README.md").is_file()


def test_registration_only_rechecks_absence_at_completion(management, monkeypatch):
    from app.modules.knowledge.infrastructure.code_operation_heartbeat import CodeOperationHeartbeat

    jobs, _, executor, _, _, root = management
    operation = submit(management, browse(management))
    executor.execute(operation["id"])
    checkout_id = operation["checkout_id"]
    path = root / "selected"
    path.rename(root / "old-working-copy")
    finish = CodeOperationHeartbeat.finish

    def replace_path(heartbeat):
        finish(heartbeat)
        path.mkdir()
        (path / "keep").touch()

    monkeypatch.setattr(CodeOperationHeartbeat, "finish", replace_path)
    task = jobs.submit_removal(**removal_args(management, checkout_id), missing_only=True)
    executor.execute(task["id"])
    assert jobs.get(task["id"])["error_code"] == "CODE_CHECKOUT_DIRECTORY_PRESENT"
    assert jobs.row("code_checkout", checkout_id)["root_key"] == "code-svn-checkout"
    assert (path / "keep").is_file()
