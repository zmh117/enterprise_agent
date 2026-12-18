"""匿名 ONES 快照查询。只接受当前发布的 ONES 资源，不装配平台任务或回源能力。"""

from dataclasses import dataclass
from typing import Any

from app.modules.knowledge.application.directory import PAGE_SIZE
from app.modules.knowledge.application.ports import EmbeddingPort, QdrantPort, RerankPort
from app.modules.knowledge.application.resource_service import KnowledgeResourceReader
from app.modules.knowledge.application.retrieval_budget import knowledge_entry
from app.modules.knowledge.application.retrieval_timing import stage
from app.modules.knowledge.application.search import (
    SearchRequest,
    retrieval_error,
    retrieve_ones_snapshot,
)
from app.modules.knowledge.domain.governance import (
    UNAVAILABLE_RESOURCE_CODES,
    KnowledgeGovernanceError,
    checked_identifier,
)
from app.modules.knowledge.domain.models import KnowledgeAccessMode, PinnedKnowledgeResource
from app.modules.knowledge.domain.vector_contract import VectorError


@dataclass
class ExternalOnesKnowledge:
    resources: KnowledgeResourceReader
    embedding: EmbeddingPort
    qdrant: QdrantPort
    reranker: RerankPort

    def _resolve(
        self, base_id: str, code: str | None = None
    ) -> tuple[PinnedKnowledgeResource, dict[str, Any]]:
        store = self.resources.store
        binding = store.published_bindings((base_id,)).get(base_id)
        if not binding or store.get("knowledge_base", base_id)["kind"] != "ones":
            raise KnowledgeGovernanceError("knowledge_resource_unavailable")
        resource, revision = binding
        if revision["configuration_version"] == 5 or (code and code != resource["code"]):
            raise KnowledgeGovernanceError("knowledge_resource_unavailable")
        pin, source = self.resources.verify_binding(resource, revision, None)
        if source != "ones":
            raise KnowledgeGovernanceError("knowledge_resource_unavailable")
        return pin, resource

    def _page(
        self, after: str
    ) -> tuple[list[dict[str, Any]], list[PinnedKnowledgeResource], str | None]:
        ids = self.resources.store.published_ones_ids(after=after, limit=PAGE_SIZE + 1)
        pins, items = [], []
        for base_id in ids[:PAGE_SIZE]:
            try:
                pin, resource = self._resolve(base_id)
            except KnowledgeGovernanceError as exc:
                if exc.error_code not in UNAVAILABLE_RESOURCE_CODES:
                    raise
                continue
            pins.append(pin)
            items.append(
                {
                    "knowledge_base_id": base_id,
                    "code": resource["code"],
                    "name": resource["name"],
                    "source_kind": "ones",
                    "status": "AVAILABLE",
                }
            )
        return items, pins, ids[PAGE_SIZE - 1] if len(ids) > PAGE_SIZE else None

    @knowledge_entry
    def list_bases(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(arguments, dict) or set(arguments) - {"cursor"}:
            raise KnowledgeGovernanceError("knowledge_input_invalid")
        after = checked_identifier(arguments["cursor"]) if "cursor" in arguments else ""
        with stage("resource"):
            items, pins, cursor = self._page(after)
        with stage("resource_recheck"):
            if self._page(after) != (items, pins, cursor):
                raise KnowledgeGovernanceError("knowledge_resource_changed")
        return {"items": items, "has_more": cursor is not None, "next_cursor": cursor}

    @knowledge_entry
    def search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(arguments, dict) or set(arguments) - {
            "query",
            "top_k",
            "knowledge_base_id",
            "resource_code",
        }:
            raise KnowledgeGovernanceError("knowledge_input_invalid")
        request = SearchRequest.parse(arguments)
        with stage("resource"):
            base_id = request.knowledge_base_id
            expected_id = None
            if request.resource_code is not None:
                row = self.resources.store.resource_by_code(request.resource_code)
                if not row:
                    raise KnowledgeGovernanceError("knowledge_resource_unavailable")
                base_id = row["knowledge_base_id"]
                expected_id = row["id"]
            pin, resource = self._resolve(base_id, request.resource_code)
            if expected_id is not None and pin.resource_id != expected_id:
                raise KnowledgeGovernanceError("knowledge_resource_changed")

        def recheck() -> None:
            with stage("resource_recheck"):
                if self._resolve(base_id, request.resource_code) != (pin, resource):
                    raise KnowledgeGovernanceError("knowledge_resource_changed")

        try:
            with self.resources.content_for(pin) as content:
                if (
                    content.records.get("knowledge_base", base_id)["kind"] != "ones"
                    or content.records.get("source", pin.source_id)["source_system"] != "ones"
                ):
                    raise KnowledgeGovernanceError("knowledge_resource_unavailable")
                result, _ = retrieve_ones_snapshot(
                    request,
                    pin,
                    content,
                    embedding=self.embedding,
                    qdrant=self.qdrant,
                    reranker=self.reranker,
                    access_mode=KnowledgeAccessMode.OFFLINE,
                    recheck=recheck,
                    select=lambda documents: (documents[: request.top_k], False),
                )
                return result
        except VectorError as exc:
            raise retrieval_error(exc) from None
