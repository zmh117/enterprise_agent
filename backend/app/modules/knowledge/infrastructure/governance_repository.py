"""知识治理 SQL 仓储；不执行外部请求。"""

from dataclasses import asdict
from contextlib import AbstractContextManager, contextmanager
from collections.abc import Iterator
from typing import Any
import sqlite3
from psycopg import IntegrityError as PostgresIntegrityError
from app.modules.knowledge.domain.governance import (
    KnowledgeGovernanceError,
    SourceItem,
    checked_identifier,
    checked_hash,
)
from app.modules.knowledge.domain.vector_contract import fingerprint
from app.modules.knowledge.infrastructure.storage import table, insert, source_lock
from app.modules.knowledge.domain.identity import now
from app.shared.database import Database


class GovernanceStore:  # noqa: PLR0904
    def __init__(self, database: Database) -> None:
        self.database = database

    def t(self, name: str) -> str:
        return table(self.database, name)

    @contextmanager
    def unit_of_work(self) -> Iterator[None]:
        try:
            with self.database.unit_of_work():
                yield
        except (sqlite3.IntegrityError, PostgresIntegrityError):
            raise KnowledgeGovernanceError("knowledge_resource_conflict") from None

    def source_lock(self, source_id: str) -> AbstractContextManager[None]:
        return source_lock(self.database, source_id)

    def add(self, name: str, values: dict[str, Any]) -> None:
        insert(self.database, name, values)

    def latest_source_revision(self, source_id: str) -> int:
        row = self.database.execute_one(
            f"select max(revision) as revision from {self.t('source_binding')} where source_id=?",
            (source_id,),
        )
        return int((row or {}).get("revision") or 0)

    def revoke_source_bindings(self, source_id: str, actor_id: str, timestamp: str) -> None:
        self.database.execute(
            f"update {self.t('source_binding')} set state='REVOKED',revoked_by=?,revoked_at=? "
            "where source_id=? and state<>'REVOKED'",
            (actor_id, timestamp, source_id),
        )

    def verify_binding(
        self, binding_id: str, digest: str, count: int, actor_id: str, job_id: str
    ) -> None:
        self.database.execute(
            f"update {self.t('source_binding')} set state='VERIFIED',verification_hash=?,"
            "checked_count=?,verified_by=?,verified_at=?,verified_job_id=? where id=?",
            (digest, count, actor_id, now(), job_id, binding_id),
        )

    def revoke_binding(self, binding_id: str, actor_id: str) -> None:
        self.database.execute(
            f"update {self.t('source_binding')} set state='REVOKED',revoked_by=?,revoked_at=? where id=?",
            (actor_id, now(), binding_id),
        )

    def members(self, base_id: str) -> list[dict[str, Any]]:
        return self.database.execute(
            f"select d.id,d.source_id,d.document_kind from {self.t('knowledge_base_document')} m "
            f"join {self.t('document')} d on d.id=m.document_id "
            "where m.knowledge_base_id=? and m.state='included' and d.lifecycle_state='active'",
            (base_id,),
        )

    def enabled_resources(self, base_id: str, *, excluding: str = "") -> list[dict[str, Any]]:
        return self.database.execute(
            f"select * from {self.t('retrieval_resource')} "
            "where knowledge_base_id=? and status='enabled' and id<>?",
            (base_id, excluding),
        )

    def published_ones_ids(self, *, after: str, limit: int) -> tuple[str, ...]:
        rows = self.database.execute(
            f"select distinct b.id from {self.t('knowledge_base')} b "
            f"join {self.t('retrieval_resource')} r on r.knowledge_base_id=b.id "
            "where b.kind='ones' and r.status='enabled' and r.published_revision_id is not null "
            "and b.id>? order by b.id limit ?",
            (after, limit),
        )
        return tuple(row["id"] for row in rows)

    def published_bindings(
        self, base_ids: tuple[str, ...]
    ) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
        """同一校验阶段只读一次发布关系。未发布和多重启用仍不可用。"""
        found: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        seen = set()
        for start in range(0, len(base_ids), 200):
            batch = base_ids[start : start + 200]
            slots = ",".join("?" for _ in batch)
            rows = self.database.execute(
                f"SELECT v.*,r.id AS rid,r.knowledge_base_id AS base,r.state_revision AS state_rev,"
                f"r.name AS resource_name,r.code AS resource_code FROM {self.t('retrieval_resource')} r "
                f"LEFT JOIN {self.t('retrieval_revision')} v ON v.id=r.published_revision_id AND v.resource_id=r.id "
                f"WHERE r.status='enabled' AND r.knowledge_base_id IN ({slots})",
                batch,
            )
            for row in rows:
                base = row["base"]
                if base in seen:
                    found.pop(base, None)
                    continue
                seen.add(base)
                if row["id"]:
                    found[base] = (
                        dict(
                            id=row["rid"],
                            knowledge_base_id=base,
                            name=row["resource_name"],
                            code=row["resource_code"],
                            state_revision=row["state_rev"],
                        ),
                        row,
                    )
        return found

    def code_bindings(
        self, revision_ids: tuple[str, ...]
    ) -> dict[str, tuple[dict[str, Any], list[dict[str, Any]]]]:
        from app.modules.knowledge.infrastructure.code_checkout_store import json_value

        found: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
        for start in range(0, len(revision_ids), 200):
            batch = revision_ids[start : start + 200]
            slots = ",".join("?" for _ in batch)
            rows = self.database.execute(
                f"SELECT c.*,b.environment_id AS bound_id,e.code AS env_code,e.display_name AS env_name "
                f"FROM {self.t('code_resource_config')} c LEFT JOIN {self.t('code_resource_environment')} b "
                "ON c.revision_id=b.revision_id LEFT JOIN platform_environment e ON e.id=b.environment_id "
                f"AND e.status='enabled' WHERE c.revision_id IN ({slots}) ORDER BY e.code",
                batch,
            )
            for row in rows:
                key = row["revision_id"]
                eid, code, name = row.pop("bound_id"), row.pop("env_code"), row.pop("env_name")
                if key not in found:
                    found[key] = (
                        {
                            **row,
                            "allowed_paths_json": json_value(row["allowed_paths_json"]),
                            "environment_ids": [],
                        },
                        [],
                    )
                config, enabled = found[key]
                if eid is not None:
                    config["environment_ids"].append(eid)
                if code is not None:
                    enabled.append({"id": eid, "code": code, "name": name})
        for config, _ in found.values():
            config["environment_ids"].sort()
        return found

    def resource_by_code(self, code: str) -> dict[str, Any] | None:
        return self.database.execute_one(
            f"select id,knowledge_base_id,status,published_revision_id from {self.t('retrieval_resource')} where code=?",
            (code,),
        )

    def published_resources_for_source(self, source_id: str) -> list[dict[str, Any]]:
        return self.database.execute(
            f"select r.* from {self.t('retrieval_resource')} r where r.published_revision_id is not null and ("
            f"exists(select 1 from {self.t('knowledge_base_document')} m join {self.t('document')} d on d.id=m.document_id "
            "where m.knowledge_base_id=r.knowledge_base_id and d.source_id=?) or "
            f"exists(select 1 from {self.t('retrieval_revision')} v join {self.t('vector_index')} i on i.id=v.index_id "
            "where v.id=r.published_revision_id and i.source_id=?)) order by r.id",
            (source_id, source_id),
        )

    def next_resource_revision(self, resource_id: str) -> int:
        row = self.database.execute_one(
            f"select max(revision) as n from {self.t('retrieval_revision')} where resource_id=?",
            (resource_id,),
        )
        return int((row or {}).get("n") or 0) + 1

    def save_draft(self, resource_id: str, revision_id: str) -> None:
        self.database.execute(
            f"update {self.t('retrieval_resource')} set draft_revision_id=?,revision=revision+1,updated_at=? where id=?",
            (revision_id, now(), resource_id),
        )

    def bump_resource_revision(self, resource_id: str) -> None:
        self.database.execute(
            f"update {self.t('retrieval_resource')} set revision=revision+1,updated_at=? where id=?",
            (now(), resource_id),
        )

    def verification(self, revision_id: str) -> dict[str, Any] | None:
        return self.database.execute_one(
            f"select * from {self.t('retrieval_verification')} where revision_id=? order by resource_revision desc limit 1",
            (revision_id,),
        )

    def publish(self, resource_id: str, revision_id: str, actor_id: str) -> None:
        self.database.execute(
            f"update {self.t('retrieval_revision')} set published_by=?,published_at=? where id=? and published_at is null",
            (actor_id, now(), revision_id),
        )
        self.database.execute(
            f"update {self.t('retrieval_resource')} set published_revision_id=?,draft_revision_id=null,"
            "revision=revision+1,updated_at=? where id=?",
            (revision_id, now(), resource_id),
        )

    def set_resource_status(self, resource_id: str, status: str) -> None:
        self.database.execute(
            f"update {self.t('retrieval_resource')} set status=?,revision=revision+1,"
            "state_revision=state_revision+1,updated_at=? where id=?",
            (status, now(), resource_id),
        )

    def current_documents(self, source_id: str, ids: tuple[str, ...]) -> dict[str, Any]:
        rows = self.database.execute(
            f"select d.id,d.external_id,d.current_revision_id,r.source_project_id "
            f"from {self.t('document')} d join {self.t('document_revision')} r "
            "on r.id=d.current_revision_id and r.document_id=d.id "
            f"where d.source_id=? and d.id in ({','.join('?' for _ in ids)})",
            (source_id, *ids),
        )
        result = {row["id"]: row for row in rows}
        if set(result) != set(ids):
            raise KnowledgeGovernanceError("knowledge_candidate_invalid")
        return result

    def document_snapshots(
        self, base_id: str, source_id: str, ids: tuple[str, ...]
    ) -> dict[str, Any]:
        if not ids:
            return {}
        if len(ids) > 20:
            raise KnowledgeGovernanceError("knowledge_candidate_invalid")
        rows = self.database.execute(
            "select d.id,d.external_id,d.external_number,d.current_revision_id,d.document_kind,"
            "r.title,r.source_project_id,r.source_project_name,r.source_status_name,"
            "r.source_updated_at,r.ingested_at,s.display_name as source_name "
            f"from {self.t('document')} d join {self.t('document_revision')} r "
            "on r.id=d.current_revision_id and r.document_id=d.id "
            f"join {self.t('knowledge_base_document')} m on m.document_id=d.id "
            f"join {self.t('source')} s on s.id=d.source_id "
            "where m.knowledge_base_id=? and m.state='included' "
            "and d.lifecycle_state='active' and d.source_id=? "
            f"and d.id in ({','.join('?' for _ in ids)})",
            (base_id, source_id, *ids),
        )
        result = {row["id"]: row for row in rows}
        if set(result) != set(ids):
            raise KnowledgeGovernanceError("knowledge_candidate_invalid")
        return result

    def source_catalog(self) -> dict[str, Any]:
        return {
            "sources": self.sources(),
            "bindings": self.database.execute(
                f"select * from {self.t('source_binding')} order by source_id,revision"
            ),
        }

    def sources(self) -> list[dict[str, Any]]:
        return self.database.execute(
            f"select id,code,display_name,source_system,origin_state from {self.t('source')} order by id"
        )

    def catalog(self) -> dict[str, Any]:
        bases = self.database.execute(
            f"select id,code,display_name,state,kind,code_indexing_paused from {self.t('knowledge_base')} order by id"
        )
        memberships = self.database.execute(
            f"select distinct m.knowledge_base_id,d.source_id from {self.t('knowledge_base_document')} m "
            f"join {self.t('document')} d on d.id=m.document_id "
            "where m.state='included' and d.lifecycle_state='active'"
        )
        for base in bases:
            base["source_ids"] = sorted(
                row["source_id"] for row in memberships if row["knowledge_base_id"] == base["id"]
            )
        return {
            "sources": self.sources(),
            "bases": bases,
            "indexes": self.database.execute(
                f"select id,code,knowledge_base_id,state,profile_hash,corpus_hash from {self.t('vector_index')} order by id"
            ),
        }

    def resource_ids(self) -> list[str]:
        return [
            row["id"]
            for row in self.database.execute(
                f"select id from {self.t('retrieval_resource')} order by id"
            )
        ]

    def get(self, name: str, identifier: str, *, lock: bool = False) -> dict[str, Any]:
        suffix = " for update" if lock and self.database.engine == "postgres" else ""
        row = self.database.execute_one(
            f"select * from {self.t(name)} where id=?{suffix}", (identifier,)
        )
        if not row:
            raise KnowledgeGovernanceError("knowledge_resource_unavailable")
        return row

    def code_configuration(self, revision_id: str) -> dict[str, Any]:
        from app.modules.knowledge.infrastructure.code_checkout_store import json_value

        row = self.database.execute_one(
            f"SELECT * FROM {self.t('code_resource_config')} WHERE revision_id=?", (revision_id,)
        )
        if not row:
            raise KnowledgeGovernanceError("knowledge_resource_config_unsupported")
        environments = self.database.execute(
            f"SELECT environment_id FROM {self.t('code_resource_environment')} WHERE revision_id=? ORDER BY environment_id",
            (revision_id,),
        )
        return {
            **row,
            "allowed_paths_json": json_value(row["allowed_paths_json"]),
            "environment_ids": [item["environment_id"] for item in environments],
        }

    def code_environments(self, revision_id: str) -> list[dict[str, Any]]:
        return self.database.execute(
            f"SELECT e.id,e.code,e.display_name AS name FROM {self.t('code_resource_environment')} b "
            "JOIN platform_environment e ON e.id=b.environment_id "
            "WHERE b.revision_id=? AND e.status='enabled' ORDER BY e.code",
            (revision_id,),
        )

    def assert_code_idle(self, base_id: str) -> None:
        analysis = self.database.execute_one(
            f"SELECT id FROM {self.t('code_analysis')} WHERE knowledge_base_id=? AND closed_at IS NULL LIMIT 1",
            (base_id,),
        )
        operation = self.database.execute_one(
            f"SELECT o.id FROM {self.t('code_svn_operation')} o JOIN {self.t('retrieval_revision')} v ON v.id=o.config_revision_id "
            f"JOIN {self.t('retrieval_resource')} r ON r.id=v.resource_id WHERE r.knowledge_base_id=? AND o.state IN ('queued','running') LIMIT 1",
            (base_id,),
        )
        if analysis or operation:
            raise KnowledgeGovernanceError("knowledge_resource_busy")

    def source_items(self, source_id: str) -> tuple[SourceItem, ...]:
        source = self.get("source", source_id)
        if source["source_system"] != "ones" or source["origin_state"] != "offline_unverified":
            raise KnowledgeGovernanceError("knowledge_source_unavailable")
        rows = self.database.execute(
            f"select d.id,d.current_revision_id,d.external_id,d.source_object_type,"
            f"r.source_project_id,r.content_hash from {self.t('document')} d "
            f"left join {self.t('document_revision')} r on r.id=d.current_revision_id and r.document_id=d.id "
            "where d.source_id=? and d.lifecycle_state='active' order by d.id limit 200001",
            (source_id,),
        )
        if (
            not rows
            or len(rows) > 200_000
            or any(
                r["source_object_type"] != "ones_work_item" or r["content_hash"] is None
                for r in rows
            )
        ):
            raise KnowledgeGovernanceError("knowledge_source_unavailable")
        return tuple(
            SourceItem(
                str(r["id"]),
                str(r["current_revision_id"]),
                checked_identifier(r["external_id"]),
                checked_identifier(r["source_project_id"]),
                checked_hash(r["content_hash"]),
            )
            for r in rows
        )

    def member_source_items(self, base_id: str, source_id: str) -> tuple[SourceItem, ...]:
        source = self.get("source", source_id)
        if source["source_system"] != "ones" or source["origin_state"] != "offline_unverified":
            raise KnowledgeGovernanceError("knowledge_source_unavailable")
        rows = self.database.execute(
            f"select d.id,d.current_revision_id,d.external_id,d.source_object_type,d.source_id,r.source_project_id,r.content_hash "
            f"from {self.t('knowledge_base_document')} m join {self.t('document')} d on d.id=m.document_id "
            f"left join {self.t('document_revision')} r on r.id=d.current_revision_id and r.document_id=d.id "
            "where m.knowledge_base_id=? and m.state='included' and d.lifecycle_state='active' order by d.id limit 200001",
            (base_id,),
        )
        if len(rows) > 200_000 or any(
            row["source_id"] != source_id
            or row["source_object_type"] != "ones_work_item"
            or row["content_hash"] is None
            for row in rows
        ):
            raise KnowledgeGovernanceError("knowledge_source_unavailable")
        return tuple(
            SourceItem(
                str(row["id"]),
                str(row["current_revision_id"]),
                checked_identifier(row["external_id"]),
                checked_identifier(row["source_project_id"]),
                checked_hash(row["content_hash"]),
            )
            for row in rows
        )

    @staticmethod
    def source_hash(items: tuple[SourceItem, ...]) -> str:
        return fingerprint([asdict(item) for item in items])

    def assert_current_source(
        self,
        binding: dict[str, Any],
        *,
        instance_code: str,
        target_hash: str,
        verified: bool = True,
    ) -> tuple[SourceItem, ...]:
        if binding["instance_code"] != checked_identifier(instance_code) or binding[
            "target_hash"
        ] != checked_hash(target_hash):
            raise KnowledgeGovernanceError("knowledge_source_changed")
        allowed = {"CONFIRMED", "VERIFIED"} if verified else {"PENDING"}
        if binding["state"] not in allowed:
            raise KnowledgeGovernanceError("knowledge_source_unavailable")
        items = self.source_items(binding["source_id"])
        if (
            len(items) != binding["document_count"]
            or self.source_hash(items) != binding["corpus_hash"]
        ):
            raise KnowledgeGovernanceError("knowledge_source_changed")
        return items
