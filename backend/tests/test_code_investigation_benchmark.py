"""合成对照样例。使用 pytest -s 输出不含业务内容的 SQL 次数和本机耗时。"""

from statistics import median
from time import perf_counter

import pytest

from backend.tests.test_code_answer_search import (
    indexing as indexing_fixture,
    workspace as workspace_fixture,
    publish,
    search,
)
from backend.tests.test_knowledge_directory import (
    directory_fixture as directory_setup,
    bridge_fixture as bridge_setup,
    readable_fixture as readable_setup,
    knowledge_contract as contract_setup,
    listing,
)

workspace, indexing = workspace_fixture, indexing_fixture
directory_fixture, bridge_fixture = directory_setup, bridge_setup
readable_fixture, knowledge_contract = readable_setup, contract_setup


def measure(db, monkeypatch, name, operation):
    calls = 0
    execute = db.execute

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return execute(*args, **kwargs)

    monkeypatch.setattr(db, "execute", counted)
    first = operation()
    durations, counts = [], []
    for _ in range(7):
        calls = 0
        start = perf_counter()
        result = operation()
        durations.append(round((perf_counter() - start) * 1000, 3))
        counts.append(calls)
        assert result == first
    print(name, "SQL", median(counts), "ms", min(durations), median(durations), max(durations))
    return first, median(counts)


@pytest.mark.parametrize("readable_fixture", [12], indirect=True)
def test_catalog_queries(directory_fixture, monkeypatch):
    result, count = measure(
        directory_fixture["runtime"].database,
        monkeypatch,
        "catalog",
        lambda: listing(directory_fixture),
    )
    assert result["items"] and 0 < count < 300  # 原版同一合成目录为 575 次


@pytest.mark.parametrize(
    "version, mode, hit",
    [(100, "exact", True), (99, "exact", False), (99, "next_higher_hint", True)],
)
def test_answer_queries(indexing, monkeypatch, version, mode, hit):
    publish(indexing, 100)
    result, count = measure(
        indexing[1].db, monkeypatch, mode, lambda: search(indexing, revision=version, mode=mode)
    )
    assert bool(result["documents"]) == hit and count > 0
    assert result["requested_revision"] == version
    assert result["requires_verification"] == (mode != "exact")
    if hit:
        assert result["documents"][0]["evidence"]
        assert result["matched_revision"] == 100


@pytest.mark.parametrize(
    "case, status, missing",
    [
        ("independent", "supported", None),
        ("ordered", "supported", None),
        ("same_revision_gap", "partial", "缺少复核条件"),
        ("failed_dependency", "partial", "依赖服务返回值未核验"),
        ("conflicting", "conflicted", "两个发布分支的条件冲突"),
        ("attachment", "partial", "附件内容不能作为共享源码证据"),
    ],
)
def test_serial_evidence_and_save_baseline(workspace, case, status, missing):
    """固定合成 r100、同一环境和问题，逐例从空知识库串行核对存储行为。"""
    import json

    from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
    from backend.tests.test_code_answer_store import prepared, save

    _, store, _, _ = workspace
    assert store.db.execute(f"SELECT 1 FROM {store.t('code_answer')}") == []
    ctx, analysis, result = prepared(workspace, key=case)
    assert ctx.revision == 100 and result["conditions"] == {"operation": "release"}
    claim = result["claims"][0]
    assert claim["evidence_ids"] == ["evidence-" + case]
    if case in {"ordered", "independent"}:
        condition = "A 非空后检查审核状态" if case == "ordered" else "未审核的工单不能发布"
        result["answer"] += condition + "。"
        result["claims"].append(dict(claim, claim_id="review", conclusion=condition))
    if missing:
        result.update(unknowns=[{"critical": True, "reason": missing}])
        with pytest.raises(CodeKnowledgeError, match="CODE_CRITICAL_DEPENDENCY_UNKNOWN"):
            save(store, ctx, analysis, result)
    result["support_status"] = status
    saved = save(store, ctx, analysis, result)
    assert save(store, ctx, analysis, result) == saved
    row = store.row("code_analysis", analysis["id"])
    report = json.loads(row["report_json"])
    assert report["unknowns"] == result["unknowns"] and report["answer"] == result["answer"]
    assert row["state"] == ("completed" if not missing else status)
    assert bool(saved["revision_id"]) == (missing is None)
    assert len(store.db.execute(f"SELECT id FROM {store.t('code_index_task')}")) == int(not missing)
