"""有界入库快照检索；默认执行 ONES 当前可读性检查，显式离线模式仅校验 KB 授权。"""

from app.modules.knowledge.application.principal import PrincipalToken

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
import threading
from typing import Any, cast
from app.modules.knowledge.application.code_answer_search import (
    CodeAnswerQdrant,
    CodeAnswerReranker,
    CodeSearchReceiptPort,
    search_code_answers,
)
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.domain.code_environment import selected_environment
from app.modules.knowledge.domain.code_answers import (
    svn_revision,
    normalized_question,
    code_authorization_hash,
)
from app.modules.knowledge.domain.normalization import digest

from app.modules.audit.application.audit_service import AuditService
from app.modules.knowledge.application.candidates import (
    candidate_pool,
    retrieval_mode,
    retrieve_points,
    route_limit,
)
from app.modules.knowledge.application.ranking import rerank
from app.modules.knowledge.application.content_access import KnowledgeContent
from app.modules.knowledge.domain.governance import KnowledgeGovernanceError, checked_identifier
from app.modules.knowledge.application.ports import (
    PrincipalAccess,
    EmbeddingPort,
    QdrantPort,
    RerankPort,
    ReadabilityPort,
    CodeHistoryPort,
)
from app.modules.knowledge.domain.models import (
    KnowledgeJobAccess,
    KnowledgeAccessMode,
    PinnedKnowledgeResource,
)
from app.modules.knowledge.application.readability import (
    ReadabilityCandidates,
    ReadabilityRequest,
    project_readability,
)
from app.modules.knowledge.application.resource_service import KnowledgeResourceReader
from app.modules.knowledge.application.retrieval_budget import RetrievalBudget, knowledge_entry
from app.modules.knowledge.application.retrieval_timing import stage
from app.shared.exceptions import AppError
from app.modules.knowledge.domain.rerank_contract import MAX_CANDIDATE_POINTS, MAX_DOCUMENTS
from app.modules.knowledge.domain.vector_contract import VectorError


MAX_POINTS = MAX_CANDIDATE_POINTS


@dataclass(frozen=True, repr=False)
class SearchRequest:
    knowledge_base_id: str
    query: str
    top_k: int
    svn_revision: int | None = None
    version_mode: str = "exact"
    exact_search_id: str | None = None
    reason: str | None = None
    environment: str | None = None
    resource_code: str | None = None
    resource_id: str | None = None

    @classmethod
    def parse(cls, value: Any) -> "SearchRequest":
        if (
            not isinstance(value, dict)
            or "query" not in value
            or len({"knowledge_base_id", "resource_code"} & set(value)) != 1
            or not set(value)
            <= {
                "knowledge_base_id",
                "resource_code",
                "query",
                "top_k",
                "svn_revision",
                "version_mode",
                "exact_search_id",
                "reason",
                "environment",
            }
        ):
            raise KnowledgeGovernanceError("knowledge_input_invalid")
        query, top_k = value["query"], value.get("top_k", 10)
        if (
            not isinstance(query, str)
            or not query.strip()
            or not 1 <= len(query) <= 2000
            or type(top_k) is not int
            or not 1 <= top_k <= 20
        ):
            raise KnowledgeGovernanceError("knowledge_input_invalid")
        try:
            query.encode("utf-8", errors="strict")
        except UnicodeError:
            raise KnowledgeGovernanceError("knowledge_input_invalid") from None
        if "svn_revision" in value:
            svn_revision(value["svn_revision"])
        mode = value.get("version_mode", "exact")
        if mode not in {"exact", "next_higher_hint"}:
            raise KnowledgeGovernanceError("knowledge_input_invalid")
        if mode == "next_higher_hint":
            checked_identifier(value.get("exact_search_id"))
            if (
                not isinstance(value.get("reason"), str)
                or not 1 <= len(value["reason"].strip()) <= 2000
            ):
                raise KnowledgeGovernanceError("knowledge_input_invalid")
        elif "exact_search_id" in value or "reason" in value:
            raise KnowledgeGovernanceError("knowledge_input_invalid")
        return cls(
            checked_identifier(value["knowledge_base_id"]) if "knowledge_base_id" in value else "",
            query,
            top_k,
            value.get("svn_revision"),
            mode,
            value.get("exact_search_id"),
            value.get("reason"),
            value.get("environment"),
            checked_identifier(value["resource_code"]) if "resource_code" in value else None,
        )

    def resolve_code(
        self, resources: KnowledgeResourceReader, access: KnowledgeJobAccess
    ) -> "SearchRequest":
        if self.resource_code is None:
            return self
        resource = resources.store.resource_by_code(self.resource_code)
        if resource is None or resource["knowledge_base_id"] not in access.knowledge_base_ids:
            raise KnowledgeGovernanceError("knowledge_resource_code_unavailable")
        if resource["status"] != "enabled" or not resource["published_revision_id"]:
            raise KnowledgeGovernanceError("knowledge_resource_unavailable")
        return replace(
            self, knowledge_base_id=resource["knowledge_base_id"], resource_id=resource["id"]
        )


class KnowledgeSearch:
    def __init__(
        self,
        access: PrincipalAccess,
        resources: KnowledgeResourceReader,
        embedding: EmbeddingPort,
        qdrant: QdrantPort,
        audit: AuditService,
        *,
        reranker: RerankPort,
        access_mode: KnowledgeAccessMode = KnowledgeAccessMode.ONLINE,
        readability: ReadabilityPort | None = None,
        code_history: CodeHistoryPort | None = None,
        code_receipts: CodeSearchReceiptPort | None = None,
    ) -> None:
        self.access_mode = KnowledgeAccessMode(access_mode)
        if self.access_mode is KnowledgeAccessMode.ONLINE and readability is None:
            raise ValueError("在线知识检索必须装配 ONES 可读性检查")
        self.readability = readability
        self.code_history = code_history
        self.code_receipts = code_receipts
        self.access, self.resources = access, resources
        self.embedding, self.qdrant = embedding, qdrant
        self.audit = audit
        self.reranker = reranker
        self._slots = threading.BoundedSemaphore(4)

    @knowledge_entry
    def search(
        self, *, token: PrincipalToken, arguments: Any, search_id: str = ""
    ) -> dict[str, Any]:
        access, acquired = None, False
        try:
            request = SearchRequest.parse(arguments)
            with stage("access_check"):
                access = self.access.authenticate(token, "knowledge_search")
                request = request.resolve_code(self.resources, access)
            if request.knowledge_base_id not in access.knowledge_base_ids:
                raise KnowledgeGovernanceError("knowledge_job_denied")
            acquired = self._slots.acquire(blocking=False)
            if not acquired:
                raise KnowledgeGovernanceError("knowledge_search_busy")
            budget = self.access.budget(access.job_id)
            with budget.activate():
                return self._search(token, request, access, budget, search_id=search_id)
        except KnowledgeGovernanceError as exc:
            failure = exc
        except CodeKnowledgeError as exc:
            failure = KnowledgeGovernanceError(exc.code)
        except VectorError as exc:
            failure = retrieval_error(exc)
        except AppError:
            failure = KnowledgeGovernanceError("knowledge_job_denied")
        except Exception:
            # 客户端/数据库异常可能含请求内容；不记录异常字符串、参数或原响应。
            failure = KnowledgeGovernanceError("knowledge_search_dependency_failed")
        finally:
            if acquired:
                self._slots.release()
        try:
            self.audit.record(
                "knowledge.search.denied",
                status="denied",
                summary="知识检索未完成",
                actor_id=access.actor_id if access else None,
                job_id=access.job_id if access else None,
                payload={"error_code": failure.error_code},
            )
        except Exception:
            raise KnowledgeGovernanceError("knowledge_search_dependency_failed") from None
        raise failure from None

    def _search(
        self,
        token: PrincipalToken,
        request: SearchRequest,
        access: KnowledgeJobAccess,
        budget: RetrievalBudget,
        *,
        search_id: str = "",
    ) -> dict[str, Any]:
        with ExitStack() as stack:
            with stage("resource"):
                pin = self.resources.resolve(request.knowledge_base_id)
                if request.resource_id is not None and request.resource_id != pin.resource_id:
                    raise KnowledgeGovernanceError("knowledge_resource_changed")
                content = stack.enter_context(self.resources.content_for(pin))
            kind = content.records.get("source", pin.source_id)["source_system"]
            if kind == "svn":
                return self._search_code(token, request, access, budget, pin, content, search_id)
            if kind == "code":
                raise CodeKnowledgeError("CODE_SOURCE_RETIRED")
            if (
                request.svn_revision is not None
                or request.version_mode != "exact"
                or request.environment is not None
            ):
                raise KnowledgeGovernanceError("knowledge_input_invalid")
            return self._search_content(token, request, access, budget, pin, content)

    def _search_code(
        self,
        token: PrincipalToken,
        request: SearchRequest,
        access: KnowledgeJobAccess,
        budget: RetrievalBudget,
        pin: PinnedKnowledgeResource,
        content: KnowledgeContent,
        search_id: str,
    ) -> dict[str, Any]:
        revision = svn_revision(request.svn_revision)
        checked_identifier(search_id)
        index, store = content.vectors.get(pin.index_code), content.answers
        if (
            store is None
            or index is None
            or self.code_history is None
            or self.code_receipts is None
        ):
            raise CodeKnowledgeError("CODE_SOURCE_UNAVAILABLE")
        config = self.resources.store.code_configuration(pin.revision_id)
        environment = selected_environment(
            request.environment, self.resources.store.code_environments(pin.revision_id)
        )
        question_hash = digest(normalized_question(request.query))
        chain_deadline = budget.deadline_ms
        if request.version_mode == "next_higher_hint":
            previous = self.code_receipts.read(
                request.exact_search_id or "",
                access=access,
                pin=pin,
                environment_id=environment["id"],
            )
            if (
                previous["version_mode"] != "exact"
                or previous["requested_revision"] != revision
                or previous["question_hash"] != question_hash
            ):
                raise CodeKnowledgeError("CODE_SUCCESSFUL_SEARCH_REQUIRED")
            chain_deadline = min(chain_deadline, previous["deadline_ms"])

        def check() -> None:
            budget.check()
            with stage("access_check"):
                if self.access.authenticate(token, "knowledge_search") != access:
                    raise KnowledgeGovernanceError("knowledge_authorization_changed")
            with stage("resource_recheck"):
                current = selected_environment(request.environment, self.resources.recheck(pin))
                if current["id"] != environment["id"]:
                    raise CodeKnowledgeError("CODE_ENVIRONMENT_MISMATCH")

        chain = self.access.budget(access.job_id, deadline_ms=chain_deadline)
        with chain.activate():
            # Only the control plane may inspect the private user request to confirm
            # that this numeric version was explicitly supplied. Never infer HEAD/BASE.
            with stage("code_history"):
                declared = self.code_history.code_history(
                    token=token,
                    request={
                        "action": "search_context",
                        "environment": environment["code"],
                        "knowledge_base_id": pin.knowledge_base_id,
                        "resource_revision_id": pin.revision_id,
                        "requested_revision": revision,
                    },
                )
            if (
                declared.get("environment_id") != environment["id"]
                or declared.get("requested_revision") != revision
                or declared.get("source_id") != pin.source_id
                or declared.get("checkout_id") != config["checkout_id"]
            ):
                raise CodeKnowledgeError("CODE_SEARCH_CONTEXT_CHANGED")
            check()
            result = search_code_answers(
                store=store,
                environment_id=environment["id"],
                index=index,
                revision=revision,
                mode=request.version_mode,
                allowed_paths=config["allowed_paths_json"],
                query=request.query,
                top_k=request.top_k,
                resource_revision_id=pin.revision_id,
                embedding=self.embedding,
                qdrant=cast(CodeAnswerQdrant, content.qdrant or self.qdrant),
                reranker=cast(CodeAnswerReranker, self.reranker),
                check=check,
            )
            result.update(
                search_id=search_id,
                source_id=pin.source_id,
                checkout_id=config["checkout_id"],
                environment=environment["code"],
                environment_id=environment["id"],
            )
            # The MCP adapter persists this metadata only when the complete tool call
            # succeeds. No query or source text is written to the operation audit.
            result["_code_receipt"] = {
                "contract": "code-search-receipt/v2-environment",
                "environment_id": environment["id"],
                "search_id": search_id,
                "knowledge_base_id": pin.knowledge_base_id,
                "resource_revision_id": pin.revision_id,
                "resource_fingerprint": pin.fingerprint,
                "source_id": pin.source_id,
                "index_id": pin.index_id,
                "checkout_id": config["checkout_id"],
                "question_hash": question_hash,
                "authorization_hash": code_authorization_hash(access),
                "deadline_ms": chain.deadline_ms,
                "requested_revision": revision,
                "version_mode": request.version_mode,
                "exact_search_id": request.exact_search_id,
                "matched_revision": result["matched_revision"],
                "matches": [
                    {k: item[k] for k in ("document_id", "revision_id", "svn_revision")}
                    for item in result["documents"]
                ],
            }
            check()
            return result

    def _search_content(
        self,
        token: PrincipalToken,
        request: SearchRequest,
        access: KnowledgeJobAccess,
        budget: RetrievalBudget,
        pin: PinnedKnowledgeResource,
        content: KnowledgeContent,
    ) -> dict[str, Any]:
        identity = (
            self.access.identity(access.actor_id)
            if self.access_mode is KnowledgeAccessMode.ONLINE
            else None
        )

        def recheck() -> None:
            budget.check()
            if self.access.authenticate(token, "knowledge_search") != access:
                raise KnowledgeGovernanceError("knowledge_authorization_changed")
            if identity is not None and self.access.identity(access.actor_id) != identity:
                raise KnowledgeGovernanceError("knowledge_authorization_changed")
            self.resources.recheck(pin)
            budget.check()

        def select(documents: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
            return self._select_documents(
                documents,
                token=token,
                request=request,
                access=access,
                pin=pin,
                budget=budget,
                recheck=recheck,
            )

        result, summary = retrieve_ones_snapshot(
            request,
            pin,
            content,
            embedding=self.embedding,
            qdrant=self.qdrant,
            reranker=self.reranker,
            access_mode=self.access_mode,
            recheck=recheck,
            select=select,
        )
        self.audit.record(
            "knowledge.search.completed",
            status="success",
            summary="知识检索完成",
            actor_id=access.actor_id,
            job_id=access.job_id,
            payload=summary,
        )
        return result

    def _select_documents(
        self,
        documents: list[dict[str, Any]],
        *,
        token: PrincipalToken,
        request: SearchRequest,
        access: KnowledgeJobAccess,
        pin: PinnedKnowledgeResource,
        budget: RetrievalBudget,
        recheck: Callable[[], None],
    ) -> tuple[list[dict[str, Any]], bool]:
        if self.access_mode is KnowledgeAccessMode.OFFLINE:
            return documents[: request.top_k], False
        assert self.readability is not None
        selected: list[dict[str, Any]] = []
        checked = 0
        while checked < min(len(documents), MAX_DOCUMENTS) and len(selected) < request.top_k:
            recheck()
            if budget.remaining() <= 1:
                return selected, True
            batch = documents[
                checked : checked + min(10, request.top_k - len(selected), MAX_DOCUMENTS - checked)
            ]
            bridge_request = ReadabilityRequest(
                pin.knowledge_base_id,
                pin.revision_id,
                pin.index_id,
                tuple(doc["evidence"][0]["chunk_id"] for doc in batch),
            )
            with stage("readability"):
                facts = ReadabilityCandidates.load(self.resources, bridge_request)
                raw = self.readability.check(token=token, request=bridge_request)
                verified = project_readability(raw, bridge_request, access, facts)
                facts.recheck(self.resources)
                recheck()
            selected.extend(
                document
                for document, reference in zip(batch, verified["items"], strict=True)
                if reference["readable"]
            )
            checked += len(batch)
        return selected, False


def retrieval_error(exc: VectorError) -> KnowledgeGovernanceError:
    code = "knowledge_search_dependency_failed"
    if exc.code.startswith("knowledge_embedding_"):
        code = (
            exc.code
            if exc.code in {"knowledge_embedding_busy", "knowledge_embedding_read_timeout"}
            else "knowledge_embedding_unavailable"
        )
    elif exc.code.startswith("knowledge_rerank_"):
        code = (
            exc.code
            if exc.code
            in {
                "knowledge_rerank_busy",
                "knowledge_rerank_read_timeout",
                "knowledge_rerank_input_limit",
            }
            else "knowledge_rerank_unavailable"
        )
    return KnowledgeGovernanceError(code)


def retrieve_ones_snapshot(
    request: SearchRequest,
    pin: PinnedKnowledgeResource,
    content: KnowledgeContent,
    *,
    embedding: EmbeddingPort,
    qdrant: QdrantPort,
    reranker: RerankPort,
    access_mode: KnowledgeAccessMode,
    recheck: Callable[[], None],
    select: Callable[[list[dict[str, Any]]], tuple[list[dict[str, Any]], bool]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """共用文档召回、重排和片段投影。调用方负责绑定资源、复核和选择可返回的文档。"""
    index = content.vectors.get(pin.index_code)
    qdrant = content.qdrant or qdrant
    if index is None:
        raise KnowledgeGovernanceError("knowledge_index_unavailable")

    recheck()
    with stage("embedding"):
        embedding.check()
        recheck()
    with stage("vector_search"):
        qdrant.check(index)
        recheck()
    with stage("embedding"):
        vector = embedding.call([request.query], encode=True)["vectors"][0]
        recheck()
    selected_mode = retrieval_mode(index)
    with stage("vector_search"):
        candidates = retrieve_points(qdrant, index, vector, request.query, selected_mode)
        pool = candidate_pool(content.vectors, index, candidates)
        recheck()
    with stage("rerank"):
        ranked = rerank(pool, request.query, reranker)
        recheck()
    documents, timed_out = select(ranked.documents)
    with stage("response"):
        ids = tuple(document["document_id"] for document in documents)
        snapshots = content.records.document_snapshots(pin.knowledge_base_id, pin.source_id, ids)
        results: list[dict[str, Any]] = []
        for document in documents:
            snapshot = snapshots[document["document_id"]]
            if snapshot["current_revision_id"] != document["revision_id"]:
                raise KnowledgeGovernanceError("knowledge_candidate_invalid")
            results.append(
                {
                    **{
                        key: document[key]
                        for key in ("document_id", "revision_id", "retrieval_score")
                    },
                    "rank": len(results) + 1,
                    "index_id": pin.index_id,
                    "source_id": pin.source_id,
                    "work_item_uuid": snapshot["external_id"],
                    "number": snapshot["external_number"],
                    **{
                        key: snapshot[key]
                        for key in (
                            "title",
                            "document_kind",
                            "source_name",
                            "source_project_id",
                            "source_project_name",
                            "source_status_name",
                        )
                    },
                    **{
                        key: value.isoformat() if isinstance(value, datetime) else value
                        for key in ("source_updated_at", "ingested_at")
                        for value in (snapshot[key],)
                    },
                    "evidence": [
                        {**evidence, "text": pool.rows[evidence["chunk_id"]]["evidence_text"]}
                        for evidence in document["evidence"]
                    ],
                }
            )
        recheck()
        pool.recheck(content.vectors, index)
        if (
            content.records.document_snapshots(pin.knowledge_base_id, pin.source_id, ids)
            != snapshots
        ):
            raise KnowledgeGovernanceError("knowledge_candidate_invalid")
        recheck()
        partial = len(results) < request.top_k and (
            timed_out
            or len(candidates) >= route_limit(selected_mode)
            or len(pool.documents) > MAX_DOCUMENTS
        )
    result = {
        "knowledge_base_id": pin.knowledge_base_id,
        "resource_revision_id": pin.revision_id,
        "index_id": pin.index_id,
        "documents": results,
        "content_mode": "ingested_snapshot",
        "access_mode": access_mode.value,
        "content_scope": "matched_chunks",
        "retrieval_mode": selected_mode,
        "ranking_method": "cross_encoder",
        "ranking_profile_hash": ranked.profile_hash,
        "partial": partial,
        "partial_reason": "bounded_search" if partial else None,
    }
    summary = {
        "knowledge_base_id": pin.knowledge_base_id,
        "resource_revision_id": pin.revision_id,
        "index_id": pin.index_id,
        "returned": len(results),
        "access_mode": access_mode.value,
        "partial": partial,
        "retrieval_mode": selected_mode,
        "ranking_profile_hash": ranked.profile_hash,
        "rerank_executed": bool(pool.selected),
        "rerank_duration_ms": round(ranked.duration_ms, 3),
    }
    return result, summary
