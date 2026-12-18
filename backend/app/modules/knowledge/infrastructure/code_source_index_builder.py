"""Build a disposable, immutable search database while the checkout writer is held."""

from collections.abc import Callable
from contextlib import closing
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from threading import BoundedSemaphore
import time
from typing import Any, NamedTuple

from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure import (
    code_source_index as index,
    code_source_tags as tags,
)
from app.modules.knowledge.infrastructure.code_checkout_reader import CodeCheckoutReader
from app.modules.knowledge.infrastructure.code_source import file_stamp

LOG = logging.getLogger(__name__)
_SLOT = BoundedSemaphore(1)
_SKIP = {"CODE_SOURCE_BINARY", "CODE_SOURCE_ENCODING_UNSUPPORTED", "code_source_file_size_or_type"}
_SCHEMA = """
CREATE TABLE index_metadata(identity TEXT,revision INTEGER,generation INTEGER,metadata_stamp TEXT,
                            files INTEGER,covered INTEGER,parsed INTEGER);
CREATE TABLE source_files(id INTEGER PRIMARY KEY AUTOINCREMENT,path TEXT NOT NULL UNIQUE,
    checksum TEXT,props BLOB,stamps TEXT,hash TEXT,encoding TEXT,nbytes INTEGER,skip TEXT,symbols INTEGER DEFAULT 0,han_pairs BLOB CHECK(han_pairs IS NULL OR length(han_pairs)=256));
CREATE VIRTUAL TABLE source_fts USING fts5(x,content='',contentless_delete=1,
    detail=none,tokenize='trigram case_sensitive 1');
CREATE TABLE source_symbols(file_id INTEGER,name TEXT,kind TEXT,scope TEXT,role TEXT,start INTEGER,end INTEGER);
CREATE INDEX by_symbol ON source_symbols(name,file_id);
CREATE INDEX by_file ON source_symbols(file_id);
"""


def _prepare(
    db: sqlite3.Connection, root: Path, grant: dict[str, Any], check: Callable[[], object]
) -> None:
    if grant.get("source_index_sha256"):
        try:
            with index.open_snapshot(root, grant, check, previous=True) as old:
                old.backup(db, pages=512, progress=lambda *_: check())
            db.execute("DELETE FROM index_metadata")
            return
        except CodeKnowledgeError:
            raise
        except (OSError, sqlite3.Error, ValueError):
            check()
            # Reset even a partially copied database before rebuilding.
            with closing(sqlite3.connect(":memory:")) as blank:
                blank.backup(db)
    db.executescript(_SCHEMA)


def _remove(db: sqlite3.Connection, key: int) -> None:
    db.execute("DELETE FROM source_fts WHERE rowid=?", (key,))
    db.execute("DELETE FROM source_symbols WHERE file_id=?", (key,))
    db.execute("DELETE FROM source_files WHERE id=?", (key,))


class _IndexedFile(NamedTuple):
    key: int
    checksum: str
    props: bytes
    digest: str
    skip: str
    parsed: int
    stamps: str


def _index_file(
    db: sqlite3.Connection,
    reader: CodeCheckoutReader,
    path: str,
    row: dict[str, Any],
    prior: _IndexedFile | None,
) -> tuple[int, str, bytes] | None:
    props = sha256(row["properties"] or b"").digest()
    suffix = Path(path).suffix.lower()
    if (
        prior
        and (prior.checksum, prior.props) == (row["checksum"], props)
        and not prior.skip
        and (prior.parsed or suffix not in tags.SUFFIXES)
        and index.unchanged(reader.root, path, prior.checksum, prior.stamps)
    ):
        return None
    skip = ""
    raw = b""
    encoding = ""
    stamps = ""
    try:
        pristine, working, _, base, live = reader._verified_pair(path, row)
        text, encoding = reader._normalize(pristine, working, row["properties"])
        raw = text.encode()
        stamps = json.dumps([base, live], separators=(",", ":"))
    except CodeKnowledgeError as exc:
        if exc.code not in _SKIP:
            raise
        skip = exc.code
    checksum = row["checksum"]
    digest = sha256(raw).hexdigest()
    if prior and (prior.checksum, prior.props, prior.digest, prior.skip) == (
        checksum,
        props,
        digest,
        skip,
    ):
        key = prior.key
        db.execute("UPDATE source_files SET stamps=? WHERE id=?", (stamps, key))
        if prior.parsed or skip or suffix not in tags.SUFFIXES:
            return None
    else:
        if prior:
            _remove(db, prior.key)
        inserted = db.execute(
            """INSERT INTO source_files
                (path,checksum,props,stamps,hash,encoding,nbytes,skip,han_pairs) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                path,
                checksum,
                props,
                stamps,
                digest,
                encoding,
                len(raw),
                skip,
                None if skip else index.han_bitmap(raw.decode()),
            ),
        ).lastrowid
        assert inserted
        key = inserted
        if skip:
            return None
        db.execute("INSERT INTO source_fts(rowid,x) VALUES(?,?)", (key, raw.decode()))
    if suffix in tags.SUFFIXES:
        return key, suffix, raw
    return None


def _populate(
    db: sqlite3.Connection, reader: CodeCheckoutReader, check: Callable[[], object]
) -> None:
    old = {
        path: _IndexedFile(*values)
        for path, *values in db.execute(
            "SELECT path,id,checksum,props,hash,skip,symbols,stamps FROM source_files"
        )
    }
    batch: list[tuple[int, str, bytes]] = []
    size = 0
    with reader._metadata() as wc:
        meta = file_stamp((reader.root / ".svn/wc.db").stat())
        for path in reader.search_candidates("", "*"):
            check()
            if not path:
                continue
            row = reader.tracked(path, metadata=wc)
            pending = _index_file(db, reader, path, row, old.pop(path, None))
            if pending:
                key, suffix, raw = pending
                if len(batch) >= 64 or size + len(raw) > 8 * 1024**2:
                    tags.extract(db, batch, check)
                    batch = []
                    size = 0
                batch.append((key, suffix, raw))
                size += len(raw)
        tags.extract(db, batch, check)
        for key, *_ in old.values():
            check()
            _remove(db, key)
        if file_stamp((reader.root / ".svn/wc.db").stat()) != meta:
            raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")
    g = reader.grant
    db.execute(
        """INSERT INTO index_metadata SELECT ?,?,?,?,count(*),
        count(*) FILTER(WHERE skip=''),count(*) FILTER(WHERE symbols=1) FROM source_files""",
        (index.identity(g), g["revision"], g["generation"], json.dumps(meta)),
    )
    db.execute("INSERT INTO source_fts(source_fts) VALUES('integrity-check')")
    if (
        db.execute("SELECT count(*) FROM source_fts").fetchone()
        != db.execute("SELECT covered FROM index_metadata").fetchone()
    ):
        raise ValueError("incomplete postings")
    if (
        db.execute("PRAGMA quick_check").fetchone() != ("ok",)
        or db.execute(
            "SELECT 1 FROM source_symbols s LEFT JOIN source_files f ON f.id=s.file_id WHERE f.id IS NULL LIMIT 1"
        ).fetchone()
    ):
        raise ValueError("invalid index")


def build(root: Path, grant: dict[str, Any], check: Callable[[], object]) -> str:
    check()
    folder = index.directory(root, grant["checkout_id"], create=True)
    if shutil.disk_usage(folder).free < index.MAX_INDEX + 512 * 1024**2:
        raise OSError("index disk reserve")
    reader = CodeCheckoutReader(root, dict(grant, allowed_paths=grant["selected_paths"]))
    with tempfile.TemporaryDirectory(prefix=".build-", dir=folder) as tmp:
        path = Path(tmp) / "new.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute(f"PRAGMA max_page_count={index.MAX_INDEX // 4096}")

            def progress() -> int:
                check()
                return 0

            db.set_progress_handler(progress, 20000)
            _prepare(db, root, grant, check)
            _populate(db, reader, check)
            db.commit()
        check()
        path.chmod(0o440)
        with path.open("rb") as f:
            os.fsync(f.fileno())
            sha = index.file_digest(f.fileno(), check)
        reader.identity.check()
        check()
        os.replace(path, folder / (sha + ".db"))
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return sha


def refresh(
    root: Path,
    checkout: dict[str, Any],
    verified: dict[str, Any],
    check: Callable[[], object],
    seconds: float,
) -> str | None:
    if not index.enabled() or seconds <= 0 or not _SLOT.acquire(blocking=False):
        return None
    started = time.monotonic()

    def active() -> None:
        check()
        if time.monotonic() - started >= seconds:
            raise TimeoutError

    try:
        grant = dict(
            checkout_id=checkout["id"],
            directory=checkout["relative_dir"],
            source_id=checkout["source_id"],
            physical_key=checkout["physical_key"],
            revision=verified["operative_revision"],
            generation=checkout["generation"],
            selected_paths=verified["selected_paths"],
            branch_path=verified["branch_path"].strip("/"),
            repository_uuid=str(verified["repository_uuid"]),
            source_index_sha256=checkout.get("source_index_sha256"),
        )
        keep = checkout.get("source_index_sha256")
        active()
        cleanup(root, checkout["id"], keep=keep, retire=False, check=active)
        return build(root, grant, active)
    except CodeKnowledgeError:
        raise
    except (OSError, sqlite3.Error, ValueError, KeyError):
        check()
        LOG.warning(
            "source_index_unavailable elapsed_ms=%d", round((time.monotonic() - started) * 1000)
        )
        return None
    finally:
        _SLOT.release()


def cleanup(
    root: Path,
    checkout_id: str,
    *,
    keep: str | None = None,
    retire: bool = True,
    check: Callable[[], object] = lambda: None,
) -> None:
    """Only under the checkout writer. Do not follow or remove foreign entries."""
    try:
        folder = index.directory(root, checkout_id)
    except FileNotFoundError:
        return
    for child in folder.iterdir():
        check()
        if child.name == index.MARKER:
            continue
        if child.is_symlink():
            raise ValueError("index link")
        if (
            re.fullmatch(r"[a-f0-9]{64}\.db", child.name)
            and child.is_file()
            and child.stat().st_nlink == 1
        ):
            if child.name != f"{keep}.db":
                child.unlink()
        elif re.fullmatch(r"\.build-[a-z0-9_]{8}", child.name) and child.is_dir():
            shutil.rmtree(child)
        else:
            raise ValueError("foreign index file")
    if retire:
        (folder / index.MARKER).unlink()
        folder.rmdir()
