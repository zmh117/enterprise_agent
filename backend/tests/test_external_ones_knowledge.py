"""独立 ONES 快照入口的合成数据验证。"""

import pytest

from app.modules.knowledge.application.external_ones import ExternalOnesKnowledge
from app.modules.knowledge.domain.governance import KnowledgeGovernanceError
from app.modules.knowledge.domain.vector_contract import VectorError
from backend.tests.support.knowledge_reranker import SyntheticReranker
from backend.tests.test_knowledge_readability import (
    knowledge_contract as knowledge_contract_fixture,
    readable_fixture as readable_fixture_impl,
)

knowledge_contract = knowledge_contract_fixture
readable_fixture = readable_fixture_impl


@pytest.fixture
def snapshots(readable_fixture):
    f = readable_fixture
    f["runtime"].database.execute("update agent_job set status='SUCCEEDED'")
    f["runtime"].database.execute("delete from rbac_role_application_knowledge_base")
    return ExternalOnesKnowledge(
        f["endpoint"].resources, f["vector"].embedding, f["vector"].qdrant, SyntheticReranker()
    )


QUERY = {"resource_code": "synthetic", "query": "合成查询"}


@pytest.mark.parametrize("readable_fixture", [{"documents": 3}], indirect=True)
def test_external_reranks_before_top_k_without_platform_job(
    snapshots, readable_fixture, monkeypatch
):
    service = snapshots
    original = service.qdrant.search

    def recall(*args):
        points = original(*args)
        for point in points:
            point["score"] = 1.0 if point["payload"]["document_id"] == first else 0.1
        return points

    first = min(p["payload"]["document_id"] for p in service.qdrant.points.values())
    monkeypatch.setattr(service.qdrant, "search", recall)
    service.reranker.scores = [0.0, 1.0, -1.0]
    result = service.search({**QUERY, "top_k": 1})
    assert service.reranker.calls == 1 and service.qdrant.search_limits == [200]
    assert result["ranking_method"] == "cross_encoder"
    assert result["ranking_profile_hash"] == service.reranker.profile_hash
    assert result["access_mode"] == "offline"
    assert result["content_mode"] == "ingested_snapshot"
    assert result["content_scope"] == "matched_chunks"
    (doc,) = result["documents"]
    assert doc["document_id"] != first and doc["retrieval_score"] == 0.1
    assert doc["rank"] == 1 and doc["evidence"][0]["text"]
    page = service.list_bases({})
    (item,) = page["items"]
    assert item["code"] == "synthetic" and item["source_kind"] == "ones"
    assert (
        service.search({"knowledge_base_id": item["knowledge_base_id"], "query": "测试"})[
            "documents"
        ][0]
        == doc
    )
    assert not readable_fixture["calls"]


@pytest.mark.parametrize(
    "sql",
    [
        """update "knowledge.knowledge_base" set kind='code'""",
        """update "knowledge.retrieval_resource" set status='disabled'""",
        """update "knowledge.retrieval_resource" set published_revision_id=NULL""",
    ],
)
def test_external_excludes_ineligible_bases(snapshots, readable_fixture, sql):
    readable_fixture["runtime"].database.execute(sql)
    assert snapshots.list_bases({}) == {"items": [], "has_more": False, "next_cursor": None}
    for selector in (
        {"resource_code": "synthetic"},
        {"resource_code": "unknown"},
        {"knowledge_base_id": readable_fixture["body"]["knowledge_base_id"]},
    ):
        with pytest.raises(KnowledgeGovernanceError, match="knowledge_resource_unavailable"):
            snapshots.search({**selector, "query": "合成"})
    assert not snapshots.qdrant.search_limits


def test_external_rejects_non_ones_source(snapshots, monkeypatch):
    original = snapshots.resources.verify_binding

    def code_source(*args):
        return original(*args)[0], "svn"

    monkeypatch.setattr(snapshots.resources, "verify_binding", code_source)
    assert snapshots.list_bases({})["items"] == []
    with pytest.raises(KnowledgeGovernanceError, match="knowledge_resource_unavailable"):
        snapshots.search(QUERY)
    assert not snapshots.qdrant.search_limits


@pytest.mark.parametrize("readable_fixture", [{"bases": 3}], indirect=True)
def test_external_catalog_paginates(snapshots, monkeypatch):
    monkeypatch.setattr("app.modules.knowledge.application.external_ones.PAGE_SIZE", 2)
    first = snapshots.list_bases({})
    assert len(first["items"]) == 2 and first["has_more"]
    last = snapshots.list_bases({"cursor": first["next_cursor"]})
    assert len(last["items"]) == 1 and not last["has_more"] and last["next_cursor"] is None
    assert len({item["code"] for item in first["items"] + last["items"]}) == 3


@pytest.mark.parametrize(
    "sql",
    [
        """update "knowledge.retrieval_resource" set status='disabled'""",
        """update "knowledge.document" set current_revision_id=NULL""",
        """update "knowledge.knowledge_base" set kind='code'""",
    ],
)
def test_external_discards_invalidated_hits(snapshots, readable_fixture, monkeypatch, sql):
    original = snapshots.reranker.rank

    def mutate(*args):
        scores = original(*args)
        readable_fixture["runtime"].database.execute(sql)
        return scores

    monkeypatch.setattr(snapshots.reranker, "rank", mutate)
    with pytest.raises(KnowledgeGovernanceError):
        snapshots.search(QUERY)


def test_external_distinguishes_rerank_failure_from_empty(snapshots, monkeypatch):
    def fail(*args):
        raise VectorError("knowledge_rerank_busy")

    monkeypatch.setattr(snapshots.reranker, "rank", fail)
    with pytest.raises(KnowledgeGovernanceError, match="knowledge_rerank_busy"):
        snapshots.search(QUERY)
    monkeypatch.setattr(snapshots.qdrant, "search", lambda *args: [])
    assert snapshots.search(QUERY)["documents"] == []


@pytest.mark.parametrize("bind", [None, "", "127.0.0.1", "10.1.2.3", "172.31.1.2", "192.168.1.50"])
def test_official_sdk_url_only(snapshots, monkeypatch, bind):
    import asyncio
    import json

    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from services.knowledge_mcp_server.external import create_app

    if bind is None:
        monkeypatch.delenv("ONES_KNOWLEDGE_MCP_BIND", raising=False)
    else:
        monkeypatch.setenv("ONES_KNOWLEDGE_MCP_BIND", bind)
    url = f"http://{bind or '127.0.0.1'}:19108/mcp"

    async def run():
        app = create_app(snapshots, ready=lambda: None)
        async with (
            app.app.router.lifespan_context(app.app),
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), trust_env=False) as client,
            streamable_http_client(url, http_client=client) as streams,
            ClientSession(*streams, read_timeout_seconds=5) as session,
        ):
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert {t.name for t in tools} == {"knowledge_list_bases", "knowledge_search"}
            assert all(t.annotations.read_only_hint for t in tools)
            for t in tools:
                assert "svn" not in json.dumps(t.model_dump()).lower()
            await session.send_ping()
            page = await session.call_tool("knowledge_list_bases", {})
            assert page.structured_content["items"][0]["code"] == "synthetic"
            result = await session.call_tool("knowledge_search", QUERY)
            assert not result.is_error
            assert result.structured_content["ranking_method"] == "cross_encoder"
            assert result.structured_content["documents"][0]["rank"] == 1
            assert result.structured_content == json.loads(result.content[0].text)

    asyncio.run(run())


@pytest.mark.parametrize(
    "bind",
    ["0.0.0.0", "::", "8.8.8.8", "172.32.1.1", "169.254.1.1", "vm.local", "10.1.2.3:19108"],
)
def test_invalid_bind_prevents_startup(monkeypatch, bind):
    from services.knowledge_mcp_server.external import create_app

    monkeypatch.setenv("ONES_KNOWLEDGE_MCP_BIND", bind)
    with pytest.raises(ValueError, match="ONES_KNOWLEDGE_MCP_BIND"):
        create_app(None, ready=lambda: None)


def test_lan_only_accepts_configured_host_and_loopback(snapshots, monkeypatch):
    from fastapi.testclient import TestClient
    from services.knowledge_mcp_server.external import create_app

    monkeypatch.setenv("ONES_KNOWLEDGE_MCP_BIND", "192.168.1.50")
    app = create_app(snapshots, ready=lambda: None)
    with TestClient(app, base_url="http://192.168.1.50:19108") as client:
        assert client.get("/health").status_code == 200
        assert client.get("http://127.0.0.1:19108/health").status_code == 200
        for host in ("192.168.1.51:19108", "192.168.1.50:9108", "vm.local:19108"):
            assert client.post("/mcp", json={}, headers={"host": host}).status_code == 421
        response = client.post("/mcp", json={}, headers={"origin": "http://untrusted.invalid"})
        assert response.status_code == 403
    assert not snapshots.qdrant.search_limits


@pytest.fixture
def local_client(snapshots, monkeypatch):
    from fastapi.testclient import TestClient
    from services.knowledge_mcp_server.external import create_app

    monkeypatch.delenv("ONES_KNOWLEDGE_MCP_BIND", raising=False)
    app = create_app(snapshots, ready=lambda: None)
    with TestClient(app, base_url="http://127.0.0.1:19108") as client:
        client.headers["accept"] = "application/json, text/event-stream"
        yield client


def invoke(client, name, arguments):
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()["result"]


def test_external_rejects_other_operations_and_inputs(local_client, snapshots):
    for name, arguments in [
        ("knowledge_list_bases", {"source_kind": "code"}),
        ("knowledge_save_code_answer", {}),
        ("knowledge_svn_update", {}),
        ("ones_get_work_item_detail", {}),
        ("knowledge_search", {"query": "测试"}),
        ("knowledge_search", {**QUERY, "knowledge_base_id": "other"}),
        *(
            ("knowledge_search", {**QUERY, key: value})
            for key, value in (
                ("environment", "demo"),
                ("svn_revision", 1),
                ("top_k", 21),
                ("top_k", True),
                ("query", " "),
                ("query", "x" * 2001),
                ("access_mode", "online"),
                ("filter", {}),
                ("url", "http://invalid"),
                ("collection", "other"),
                ("actor_id", "actor"),
            )
        ),
    ]:
        result = invoke(local_client, name, arguments)
        assert result["isError"]
        assert set(result["structuredContent"]) == {"error_code", "error"}
    assert not snapshots.qdrant.search_limits
    assert local_client.get("/health").json() == {
        "status": "ok",
        "server_code": "ones-knowledge-mcp",
    }
    assert local_client.get("/mcp").status_code == 405
    assert local_client.post("/internal/knowledge/work-item-readability").status_code == 404


def test_external_rejects_bad_transport_before_search(local_client, snapshots):
    for headers, status in [
        ({"origin": "http://untrusted.invalid"}, 403),
        ({"host": "192.168.1.50:19108"}, 421),
        ({"host": "knowledge-mcp:9108"}, 421),
        ({"content-encoding": "gzip"}, 415),
        ({"content-type": "text/plain"}, 415),
    ]:
        assert local_client.post("/mcp", json={}, headers=headers).status_code == status
    for content, status in [
        (b'{"id":1,"id":2,"jsonrpc":"2.0","method":"ping"}', 400),
        (b"x" * 32769, 413),
    ]:
        assert (
            local_client.post(
                "/mcp", content=content, headers={"content-type": "application/json"}
            ).status_code
            == status
        )
    assert local_client.post("/mcp?q=1", json={}).status_code == 403
    assert not snapshots.qdrant.search_limits


def test_external_safe_failure_no_echo(local_client, snapshots, monkeypatch, caplog):
    def fail(*args):
        raise RuntimeError("合成依赖异常原文")

    monkeypatch.setattr(snapshots.reranker, "rank", fail)
    result = invoke(local_client, "knowledge_search", QUERY)
    assert result["isError"]
    assert result["structuredContent"]["error_code"] == "knowledge_mcp_unavailable"
    for private in ("合成依赖异常原文", QUERY["query"]):
        assert private not in caplog.text and private not in str(result)


def test_external_refuses_writable_platform_session(monkeypatch):
    from services.knowledge_mcp_server import external

    closed = []

    class Writable:
        engine = "postgres"

        def execute_one(self, sql):
            assert "transaction_read_only" in sql
            return {"ro": "off"}

        def close(self):
            closed.append(True)

    monkeypatch.setenv("DATABASE_DSN", "synthetic")
    monkeypatch.setattr(external, "Database", lambda *args, **kwargs: Writable())
    monkeypatch.setattr(external, "load_master_key_file", lambda *args, **kwargs: pytest.fail())
    with pytest.raises(ValueError, match="只读连接"):
        external.build_app()
    assert closed == [True]
