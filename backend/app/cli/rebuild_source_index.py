"""Exclusively recheck a registered, idle checkout and rebuild its two indexes."""

import argparse
import os
from pathlib import Path
import time
from app.modules.knowledge.domain.code_answers import code_path
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure.code_checkout_store import CodeCheckoutStore, json_value
from app.modules.knowledge.infrastructure.code_source_index_builder import refresh
from app.modules.knowledge.infrastructure.code_source_index import enabled
from app.modules.knowledge.infrastructure.code_svn_access import CodeSvnAccess
from app.modules.knowledge.infrastructure.code_working_copy import SvnWorkingCopy
from app.shared.config import load_settings
from app.shared.database import Database, default_migrations_dir
from app.shared.migrations import SchemaHeadValidator


def rebuild(
    store: CodeCheckoutStore,
    checkout_id: str,
    resource_id: str,
    root: Path,
    access: CodeSvnAccess,
    auth: Path,
) -> None:
    deadline = time.monotonic() + 180

    def check() -> bool:
        if time.monotonic() >= deadline:
            raise CodeKnowledgeError("CODE_OPERATION_EXPIRED")
        return False

    if not enabled():
        raise CodeKnowledgeError("CODE_SOURCE_INDEX_DISABLED")
    # The same row lock used by register_existing excludes every admission and removal.
    with store.db.unit_of_work():
        row = store.row("code_checkout", checkout_id, lock=True)
        if row["state"] != "ready" or row["verified_revision"] is None:
            raise CodeKnowledgeError("CODE_CHECKOUT_NOT_READY")
        store.require_idle(row)
        ref = access.checkout_connection(checkout_id, resource_id)["id"]
        entry = access.entry(ref, resource_id)
        with access.client(entry, auth, check) as client:
            wc = SvnWorkingCopy(
                client.source,
                root / code_path(row["relative_dir"]),
                json_value(row["selected_paths_json"]),
                physical_key=row["physical_key"],
            )
            verified = wc.inspect(row["verified_revision"])
            sha = refresh(root, row, verified, check, deadline - time.monotonic())
            if not sha:
                raise CodeKnowledgeError("CODE_SOURCE_INDEX_UNAVAILABLE")
            check()
            store.db.execute(
                f"UPDATE {store.t('code_checkout')} SET source_index_sha256=? WHERE id=?",
                (sha, checkout_id),
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout-id", required=True)
    parser.add_argument("--resource-id", required=True)
    args = parser.parse_args()
    db = None
    try:
        db = Database(load_settings().database_dsn)
        SchemaHeadValidator(db, default_migrations_dir()).require_current()
        rebuild(
            CodeCheckoutStore(db),
            args.checkout_id,
            args.resource_id,
            Path(os.environ["CODE_CHECKOUT_ROOT"]),
            CodeSvnAccess(db, Path(os.environ["CODE_CHECKOUT_REGISTRY_FILE"])),
            Path(os.environ["CODE_SVN_AUTH_ROOT"]),
        )
        print("source_index_ready")
        return 0
    except Exception as exc:
        print(exc.code if isinstance(exc, CodeKnowledgeError) else "CODE_SOURCE_INDEX_FAILED")
        return 1
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    raise SystemExit(main())
