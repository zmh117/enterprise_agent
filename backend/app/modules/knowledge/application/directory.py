"""当前授权知识库目录；游标不持久化业务数据，不给予后续调用任何授权。"""

from app.modules.knowledge.application.principal import PrincipalToken

from dataclasses import asdict
import json
import time
from collections.abc import Callable
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.modules.audit.application.audit_service import AuditService
from app.modules.knowledge.application.retrieval_timing import stage
from app.modules.knowledge.domain.governance import (
    KnowledgeGovernanceError,
    UNAVAILABLE_RESOURCE_CODES,
    checked_identifier,
    strict_object,
)
from app.modules.knowledge.domain.models import KnowledgeJobAccess
from app.modules.knowledge.application.ports import PrincipalAccess, CodeHistoryPort
from app.modules.knowledge.domain.code_environment import environment_code
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.application.resource_service import KnowledgeResourceReader
from app.modules.knowledge.domain.vector_contract import fingerprint
from app.modules.knowledge.application.retrieval_budget import knowledge_entry


PAGE_SIZE = 50
MAX_CURSOR_CHARS = 4096
CURSOR_TTL_SECONDS = 300


class KnowledgeDirectory:
    def __init__(
        self,
        access: PrincipalAccess,
        resources: KnowledgeResourceReader,
        audit: AuditService,
        *,
        clock: Callable[[], int] | None = None,
        history: CodeHistoryPort | None = None,
    ) -> None:
        self.access = access
        self.resources = resources
        self.audit = audit
        self.history = history
        self._clock = clock or (lambda: int(time.time()))
        # 独立进程内临时密钥；重启后旧游标失效，从首页恢复，不新增共享 Secret 或游标表。
        self._cursors = Fernet(Fernet.generate_key())

    @staticmethod
    def _binding(access: KnowledgeJobAccess) -> str:
        return fingerprint(
            {
                name: getattr(access, name)
                for name in (
                    "job_id",
                    "actor_id",
                    "application_id",
                    "application_publication_id",
                    "snapshot_hash",
                    "authorization_hash",
                )
            }
        )

    def _catalog(self, access: KnowledgeJobAccess) -> tuple[list[dict[str, Any]], str]:
        items, facts = [], []
        ids = tuple(checked_identifier(i) for i in access.knowledge_base_ids)
        bindings = self.resources.store.published_bindings(ids)
        codes = self.resources.store.code_bindings(
            tuple(v["id"] for _, v in bindings.values() if v["configuration_version"] == 5)
        )
        for base_id, (resource, revision) in bindings.items():
            try:
                config, enabled = codes.get(revision["id"], (None, []))
                pin, source_system = self.resources.verify_binding(resource, revision, config)
            except KnowledgeGovernanceError as exc:
                if exc.error_code not in UNAVAILABLE_RESOURCE_CODES:
                    raise
                continue
            item = {
                "knowledge_base_id": base_id,
                "code": resource["code"],
                "name": resource["name"],
                "status": "AVAILABLE",
                "source_kind": "code" if source_system == "svn" else "ones",
                "component_roles": [],
            }
            if source_system == "svn":
                item["environments"] = [{k: row[k] for k in ("code", "name")} for row in enabled]
            items.append(item)
            facts.append({"resource": asdict(pin), "view": item})
        items.sort(key=lambda item: item["knowledge_base_id"])
        facts.sort(key=lambda item: item["resource"]["knowledge_base_id"])
        return items, fingerprint(
            {
                "resources": facts,
                "authorization": access.current_authorization_hash,
            }
        )

    def _position(self, cursor: str, binding: str, state: str) -> str:
        try:
            raw = self._cursors.decrypt_at_time(
                cursor.encode("ascii"),
                ttl=CURSOR_TTL_SECONDS,
                current_time=self._clock(),
            )
            value = json.loads(raw, object_pairs_hook=strict_object)
            if (
                not isinstance(value, dict)
                or set(value) != {"v", "binding", "state", "after"}
                or value["v"] != 1
                or value["binding"] != binding
            ):
                raise ValueError
            after = checked_identifier(value["after"])
            if value["state"] != state:
                raise KnowledgeGovernanceError("knowledge_cursor_stale")
            return after
        except (InvalidToken, ValueError, UnicodeError, TypeError, KeyError, RecursionError):
            raise KnowledgeGovernanceError("knowledge_cursor_invalid") from None

    @knowledge_entry
    def list_bases(self, *, token: PrincipalToken, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, dict) or not set(arguments) <= {
            "cursor",
            "source_kind",
            "environment",
        }:
            raise KnowledgeGovernanceError("knowledge_input_invalid")
        kind = arguments.get("source_kind", "ones")
        if (
            not isinstance(kind, str)
            or kind not in {"ones", "code"}
            or (kind == "ones" and "environment" in arguments)
        ):
            raise KnowledgeGovernanceError("knowledge_input_invalid")
        environment = None
        if kind == "code":
            environment = environment_code(arguments.get("environment"))
            if self.history is None:
                raise CodeKnowledgeError("CODE_SOURCE_UNAVAILABLE")
            with stage("code_history"):
                self.history.code_history(
                    token=token, request={"action": "directory_context", "environment": environment}
                )
        cursor = arguments.get("cursor")
        if "cursor" in arguments and (
            not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_CURSOR_CHARS
        ):
            raise KnowledgeGovernanceError("knowledge_cursor_invalid")
        with stage("access_check"):
            access = self.access.authenticate(token, "knowledge_list_bases")
        with stage("resource"):
            items, state = self._catalog(access)
        items = [
            item
            for item in items
            if item["source_kind"] == kind
            and (kind != "code" or any(e["code"] == environment for e in item["environments"]))
        ]
        binding = fingerprint([self._binding(access), kind, environment])
        after = self._position(cursor, binding, state) if cursor else ""
        if after and not any(item["knowledge_base_id"] == after for item in items):
            raise KnowledgeGovernanceError("knowledge_cursor_invalid")
        remaining = [item for item in items if item["knowledge_base_id"] > after]
        page, more = remaining[:PAGE_SIZE], len(remaining) > PAGE_SIZE
        next_cursor = None
        if more:
            next_cursor = self._cursors.encrypt_at_time(
                json.dumps(
                    {
                        "v": 1,
                        "binding": binding,
                        "state": state,
                        "after": page[-1]["knowledge_base_id"],
                    },
                    separators=(",", ":"),
                ).encode(),
                self._clock(),
            ).decode("ascii")
        # 包括页外新增/停用的资源，避免以第一页的允许状态代替后续页面授权。
        with stage("access_check"):
            current = self.access.authenticate(token, "knowledge_list_bases")
        with stage("resource_recheck"):
            if current != access or self._catalog(current)[1] != state:
                raise KnowledgeGovernanceError("knowledge_cursor_stale")
        self.audit.record(
            "knowledge.directory.listed",
            status="success",
            summary="已返回当前授权知识库目录",
            actor_id=access.actor_id,
            job_id=access.job_id,
            payload={"returned": len(page), "has_more": more},
        )
        return {"items": page, "has_more": more, "next_cursor": next_cursor}
